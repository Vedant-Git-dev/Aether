package dev.aether.panel

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.os.UserManager
import android.os.SystemClock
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
import java.util.concurrent.Future
import java.util.concurrent.atomic.AtomicReference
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

internal class VaultPollLoop {
    private val executor = Executors.newSingleThreadExecutor()
    private val activeCall = AtomicReference<VaultApi.Call?>()
    private var loop: Future<*>? = null

    fun start(
        background: VaultBackground,
        keepRunning: () -> Boolean,
        canPoll: () -> Boolean,
        onExit: () -> Unit = {},
    ) {
        if (loop?.isDone == false) return
        loop = executor.submit {
            var failures = 0
            try {
                while (!Thread.currentThread().isInterrupted && keepRunning()) {
                    if (!canPoll() || !background.eligible() || background.store.locked) {
                        failures = 0
                        Thread.sleep(1_000)
                        continue
                    }
                    val started = SystemClock.elapsedRealtime()
                    val call = VaultApi.Call(longPoll = true)
                    activeCall.set(call)
                    if (Thread.currentThread().isInterrupted) break
                    val result = if (background.online()) background.poll(call) else LeaseExchange.Poll.RETRY
                    activeCall.compareAndSet(call, null)
                    val delay = when (result) {
                        LeaseExchange.Poll.RETRY -> VaultBackground.retryDelay(failures).also {
                            failures = (failures + 1).coerceAtMost(5)
                        }
                        LeaseExchange.Poll.IDLE, LeaseExchange.Poll.FOLLOW_UP ->
                            (1_000 - (SystemClock.elapsedRealtime() - started)).coerceAtLeast(0)
                        LeaseExchange.Poll.BUSY -> 1_000L
                        LeaseExchange.Poll.MORE -> 0L
                    }
                    if (result != LeaseExchange.Poll.RETRY) failures = 0
                    Thread.sleep(delay)
                }
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            } finally {
                activeCall.getAndSet(null)?.cancel()
                onExit()
            }
        }
    }

    fun stop() {
        loop?.cancel(true)
        activeCall.getAndSet(null)?.cancel()
    }

    fun close() {
        stop()
        executor.shutdownNow()
    }
}

internal class VaultBackground(context: Context) {
    private val app = context.applicationContext
    val store = ShellStore(app)
    val vault = DeviceVault(store)

    fun eligible(): Boolean = unlocked(app) && store.paired && (!store.locked || store.remoteLockPending)

    val grantJob = VaultWakeJob { enqueue("vault-wake", VaultWakeWorker::class.java) }
    val lockJob = VaultWakeJob { enqueue("vault-lock", VaultLockWorker::class.java) }
    private val listeners = CopyOnWriteArraySet<() -> Unit>()

    fun observeStatus(listener: () -> Unit): () -> Unit {
        listeners.add(listener)
        return { listeners.remove(listener) }
    }

    private fun statusChanged() = listeners.forEach { it() }

    @Volatile var connectionRunning = false
        private set

    fun connectionChanged(running: Boolean) {
        connectionRunning = running
        statusChanged()
    }

    private val connectivity = app.getSystemService(ConnectivityManager::class.java)
    private val networkStatus = DefaultNetworkStatus<Network>()
    @Volatile var serverDelayed = false
        private set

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

    fun poll(call: VaultApi.Call): LeaseExchange.Poll {
        val result = vault.processPending(call)
        if (call.live() && result != LeaseExchange.Poll.BUSY) {
            val delayed = result == LeaseExchange.Poll.RETRY
            if (serverDelayed != delayed) {
                serverDelayed = delayed
                statusChanged()
            }
        }
        return result
    }

    fun schedule() {
        if (!eligible()) return
        wake(app)
        WorkManager.getInstance(app).enqueueUniquePeriodicWork(
            "vault-reconnect", ExistingPeriodicWorkPolicy.UPDATE,
            PeriodicWorkRequestBuilder<VaultReconnectWorker>(15, TimeUnit.MINUTES)
                .setConstraints(network).build(),
        )
    }

    fun register(force: Boolean = false) {
        if (!eligible() || store.locked || FirebaseApp.getApps(app).isEmpty()) return
        val age = System.currentTimeMillis() - store.wakeRegisteredAt
        if (!force && age in 0 until TimeUnit.DAYS.toMillis(1)) return
        val job = OneTimeWorkRequestBuilder<VaultRegistrationWorker>()
            .setConstraints(network)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
            .build()
        WorkManager.getInstance(app).enqueueUniqueWork(
            "vault-register", if (force) ExistingWorkPolicy.APPEND_OR_REPLACE else ExistingWorkPolicy.KEEP, job,
        )
    }

    fun startConnection() {
        if (!eligible() || store.locked || !store.foregroundConnection) return
        runCatching { app.startForegroundService(Intent(app, VaultConnectionService::class.java)) }
    }

    fun stopConnection() {
        app.stopService(Intent(app, VaultConnectionService::class.java))
    }

    private fun enqueue(name: String, worker: Class<out Worker>) {
        val request = OneTimeWorkRequest.Builder(worker)
            .setConstraints(network)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
            .build()
        WorkManager.getInstance(app).enqueueUniqueWork(name, ExistingWorkPolicy.REPLACE, request)
    }

    companion object {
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
                background.grantJob.signal()
            }
        }

        fun retryDelay(attempt: Int): Long {
            val bound = 1_000L shl attempt.coerceIn(0, 5)
            return Random.nextLong(bound / 2, bound)
        }
    }
}

class VaultWakeWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    private val call = VaultApi.Call()

    override fun doWork(): Result {
        if (!VaultBackground.unlocked(applicationContext)) return Result.success()
        val background = VaultBackground.get(applicationContext)
        val retry = background.grantJob.run(live = { !isStopped && call.live() }) {
            poll(background)
        }
        return if (retry) Result.retry() else Result.success()
    }

    private fun poll(background: VaultBackground): Boolean {
        if (!background.eligible() || background.store.locked) return false
        background.register()
        var completed = 0
        while (completed < 6 && !isStopped && call.live()) {
            when (background.poll(call)) {
                LeaseExchange.Poll.IDLE -> return false
                LeaseExchange.Poll.BUSY -> return true
                LeaseExchange.Poll.FOLLOW_UP -> Thread.sleep(1_000)
                LeaseExchange.Poll.RETRY -> {
                    background.grantJob.pause(VaultBackground.retryDelay(runAttemptCount))
                    return true
                }
                LeaseExchange.Poll.MORE -> completed++
            }
        }
        return !isStopped && call.live()
    }

    override fun onStopped() { call.cancel() }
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
        if (!background.eligible() || store.locked || FirebaseApp.getApps(applicationContext).isEmpty()) {
            return Result.success()
        }
        val epoch = store.issuanceEpoch()
        return try {
            val messaging = FirebaseMessaging.getInstance()
            messaging.isAutoInitEnabled = true
            val registration = WakeRegistration(
                load = store::wakeTopic,
                save = store::storeWakeTopic,
                generate = { VaultCrypto.b64u(store.crypto.randomBytes(32)) },
                subscribe = { topic ->
                    Tasks.await(messaging.subscribeToTopic(topic), 15, TimeUnit.SECONDS)
                    true
                },
                publish = { topic -> background.vault.registerPush(epoch, topic, call) },
            )
            if (!registration.refresh()) return Result.retry()
            store.confirmWakeRegistration(epoch)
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
        VaultBackground.wake(applicationContext)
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
