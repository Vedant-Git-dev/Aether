package dev.aether.panel

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.SystemClock
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.atomic.AtomicReference

class VaultConnectionService : Service() {
    private val executor = Executors.newSingleThreadExecutor()
    private val activeCall = AtomicReference<VaultApi.Call?>()
    private var loop: Future<*>? = null
    private var stopped = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!VaultBackground.unlocked(this)) {
            stopSelf(startId)
            return START_NOT_STICKY
        }
        val background = VaultBackground.get(this)
        if (!background.eligible() || background.store.locked || !background.store.foregroundConnection) {
            stopSelf(startId)
            return START_NOT_STICKY
        }
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, getString(R.string.vault_connection_channel), NotificationManager.IMPORTANCE_LOW)
        )
        val notice = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_lock_lock)
            .setContentTitle(getString(R.string.vault_connection_title))
            .setContentIntent(PendingIntent.getActivity(
                this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE,
            ))
            .setVisibility(Notification.VISIBILITY_SECRET)
            .setOngoing(true)
            .build()
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(NOTICE, notice, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
            } else {
                startForeground(NOTICE, notice)
            }
        } catch (_: IllegalStateException) {
            stopSelf(startId)
            return START_NOT_STICKY
        }
        background.connectionChanged(true)
        if (loop?.isDone != false) loop = executor.submit { connect(background) }
        return START_NOT_STICKY
    }

    private fun connect(background: VaultBackground) {
        var failures = 0
        try {
            while (!Thread.currentThread().isInterrupted && background.eligible() &&
                !background.store.locked && background.store.foregroundConnection) {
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
                    LeaseExchange.Poll.IDLE, LeaseExchange.Poll.FOLLOW_UP -> (1_000 - (SystemClock.elapsedRealtime() - started)).coerceAtLeast(0)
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
            stopSelf()
        }
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        stopConnection()
        stopSelf(startId)
    }

    private fun stopConnection() {
        if (stopped) return
        stopped = true
        loop?.cancel(true)
        activeCall.getAndSet(null)?.cancel()
        stopForeground(STOP_FOREGROUND_REMOVE)
        if (VaultBackground.unlocked(this)) {
            VaultBackground.get(this).connectionChanged(false)
            VaultBackground.wake(applicationContext)
        }
    }

    override fun onDestroy() {
        stopConnection()
        executor.shutdownNow()
        super.onDestroy()
    }

    private companion object {
        const val CHANNEL = "vault_connection"
        const val NOTICE = 1
    }
}
