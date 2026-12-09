package dev.aether.panel

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.os.UserManager
import android.os.Build
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import androidx.work.OneTimeWorkRequest
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import com.google.android.gms.tasks.Tasks
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import java.util.concurrent.TimeUnit
import kotlin.random.Random

internal class DefaultNetworkStatus<N : Any> {
    @Volatile private var current: N? = null

    val online: Boolean get() = current != null

    fun available(network: N, refresh: () -> Unit) {
        current = network
        refresh()
    }

    fun lost(network: N, refresh: () -> Unit) {
        if (current != network) return
        current = null
        refresh()
    }
}

internal class VaultBackground(context: Context) {
    private val app = context.applicationContext
    val store = ShellStore(app)
    val vault = DeviceVault(store)

    fun eligible(): Boolean = unlocked(app) && store.paired && (!store.locked || store.remoteLockPending)

    val lockJob = VaultWakeJob { enqueue("vault-lock", VaultLockWorker::class.java) }
    private val listeners = CopyOnWriteArraySet<() -> Unit>()

    fun observeStatus(listener: () -> Unit): () -> Unit {
        listeners.add(listener)
        return { listeners.remove(listener) }
    }

    private fun statusChanged() = listeners.forEach { it() }

    private val connectivity = app.getSystemService(ConnectivityManager::class.java)
    private val networkStatus = DefaultNetworkStatus<Network>()

    init {
        store.observeStatus(::statusChanged)
        connectivity.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                networkStatus.available(network, ::statusChanged)
                wake(app)
            }

            override fun onLost(network: Network) {
                networkStatus.lost(network, ::statusChanged)
            }
        })
    }

    fun online(): Boolean = networkStatus.online

    fun schedule() {
        WorkManager.getInstance(app).cancelUniqueWork("vault-wake")
        register()
        if (!eligible()) return
        wake(app)
        WorkManager.getInstance(app).enqueueUniquePeriodicWork(
            "vault-reconnect", ExistingPeriodicWorkPolicy.UPDATE,
            PeriodicWorkRequestBuilder<VaultReconnectWorker>(15, TimeUnit.MINUTES)
                .setConstraints(network).build(),
        )
    }

    fun canRegisterWakes(): Boolean = eligible() && !store.locked && FirebaseApp.getApps(app).isNotEmpty()

    fun register(force: Boolean = false) {
        if (!canRegisterWakes()) return
        val age = System.currentTimeMillis() - store.wakeRegisteredAt
        if (!force && age in 0 until TimeUnit.DAYS.toMillis(1) &&
            store.registeredWakeNotices == noticesEnabled()
        ) return
        val job = OneTimeWorkRequestBuilder<VaultRegistrationWorker>()
            .setConstraints(network)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
            .build()
        WorkManager.getInstance(app).enqueueUniqueWork(
            "vault-register", if (force) ExistingWorkPolicy.APPEND_OR_REPLACE else ExistingWorkPolicy.KEEP, job,
        )
    }

    private fun enqueue(name: String, worker: Class<out Worker>) {
        val job = OneTimeWorkRequest.Builder(worker).setConstraints(network)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS).build()
        WorkManager.getInstance(app).enqueueUniqueWork(name, ExistingWorkPolicy.REPLACE, job)
    }

    fun noticesEnabled(): Boolean {
        val manager = app.getSystemService(NotificationManager::class.java)
        return manager.areNotificationsEnabled() &&
            manager.getNotificationChannel(WAKE_CHANNEL)?.importance != NotificationManager.IMPORTANCE_NONE
    }

    fun showAccessNotice(id: String) {
        if (!noticesEnabled()) return
        val manager = app.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(WAKE_CHANNEL, app.getString(R.string.vault_delegate_channel), NotificationManager.IMPORTANCE_LOW)
        )
        val notice = Notification.Builder(app, WAKE_CHANNEL)
            .setSmallIcon(R.drawable.ic_vault_notice)
            .setColor(app.getColor(R.color.aether_notification_accent))
            .setContentTitle(app.getString(R.string.vault_delegate_push))
            .setContentIntent(PendingIntent.getActivity(
                app, 0, Intent(app, MainActivity::class.java).putExtra("vault_access", true), PendingIntent.FLAG_IMMUTABLE,
            ))
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setOnlyAlertOnce(true)
            .setShowWhen(false)
            .build()
        runCatching { manager.notify(id, 2, notice) }
    }

    companion object {
        private const val WAKE_CHANNEL = "vault_access"
        @Volatile private var instance: VaultBackground? = null
        private val network = Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()

        fun unlocked(context: Context): Boolean = context.getSystemService(UserManager::class.java).isUserUnlocked

        fun get(context: Context): VaultBackground = instance ?: synchronized(this) {
            instance ?: VaultBackground(context).also { instance = it }
        }

        fun wake(context: Context) {
            if (!unlocked(context)) return
            val background = get(context)
            if (background.store.remoteLockPending) {
                background.lockJob.signal()
            } else if (background.eligible()) {
                background.register()
            }
        }

        fun retryDelay(attempt: Int): Long {
            val bound = 1_000L shl attempt.coerceIn(0, 5)
            return Random.nextLong(bound / 2, bound)
        }
    }
}

class VaultLockWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        if (!VaultBackground.unlocked(applicationContext)) return Result.success()
        val background = VaultBackground.get(applicationContext)
        val retry = background.lockJob.run(live = { !isStopped }) {
            background.vault.retryPendingLock()
            background.store.remoteLockPending
        }
        return if (retry) Result.retry() else Result.success()
    }
}

class VaultReconnectWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        VaultBackground.wake(applicationContext)
        return Result.success()
    }
}

class VaultRegistrationWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    private val call = VaultApi.Call()

    override fun doWork(): Result {
        if (!VaultBackground.unlocked(applicationContext)) return Result.success()
        val background = VaultBackground.get(applicationContext)
        val store = background.store
        if (!background.canRegisterWakes()) {
            return Result.success()
        }
        val epoch = store.issuanceEpoch()
        return try {
            val notices = background.noticesEnabled()
            val messaging = FirebaseMessaging.getInstance()
            messaging.isAutoInitEnabled = true
            val token = Tasks.await(messaging.token, 15, TimeUnit.SECONDS)
            val direct = background.vault.registerPush(epoch, token, notices, call, direct = true)
            if (direct == 400) {
                val registration = WakeRegistration(
                    load = store::wakeTopic,
                    save = store::storeWakeTopic,
                    generate = { VaultCrypto.b64u(store.crypto.randomBytes(32)) },
                    subscribe = { topic ->
                        Tasks.await(messaging.subscribeToTopic(topic), 15, TimeUnit.SECONDS)
                        true
                    },
                    publish = { topic -> background.vault.registerPush(epoch, topic, notices, call) == 204 },
                )
                if (!registration.refresh()) return Result.retry()
            } else if (direct != 204) return Result.retry()
            store.confirmWakeRegistration(epoch, notices)
            VaultBackground.wake(applicationContext)
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }

    override fun onStopped() { call.cancel() }
}

class VaultMessagingService : FirebaseMessagingService() {
    override fun onMessageReceived(message: RemoteMessage) {
        if (message.data["kind"] != "vault_access_expired" ||
            !VaultBackground.unlocked(applicationContext)
        ) return
        val id = message.data["notice_id"] ?: return
        if (!Regex("[A-Za-z0-9_-]{43}").matches(id)) return
        val background = VaultBackground.get(applicationContext)
        val status = runCatching { background.vault.delegateStatus() }.getOrNull() ?: return
        if (status.optString("state") == "expired" && status.optString("notice_id") == id) {
            background.showAccessNotice(id)
        }
    }

    override fun onNewToken(token: String) {
        if (!VaultBackground.unlocked(applicationContext)) return
        val background = VaultBackground.get(applicationContext)
        if (background.store.paired) {
            background.store.expireWakeRegistration()
            background.register(force = true)
        }
    }
}

class VaultBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED && VaultBackground.unlocked(context)) {
            VaultBackground.get(context).schedule()
        }
    }
}
