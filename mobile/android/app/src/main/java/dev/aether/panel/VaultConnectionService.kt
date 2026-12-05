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

class VaultConnectionService : Service() {
    private val pollLoop = VaultPollLoop()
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
            .setSmallIcon(R.drawable.ic_vault_notice)
            .setColor(getColor(R.color.aether_notification_accent))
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
        pollLoop.start(
            background,
            keepRunning = { background.eligible() && !background.store.locked && background.store.foregroundConnection },
            canPoll = { true },
            onExit = { stopSelf() },
        )
        return START_NOT_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        stopConnection()
        stopSelf(startId)
    }

    private fun stopConnection() {
        if (stopped) return
        stopped = true
        pollLoop.stop()
        stopForeground(STOP_FOREGROUND_REMOVE)
        if (VaultBackground.unlocked(this)) {
            VaultBackground.get(this).connectionChanged(false)
            VaultBackground.wake(applicationContext)
        }
    }

    override fun onDestroy() {
        stopConnection()
        pollLoop.close()
        super.onDestroy()
    }

    private companion object {
        const val CHANNEL = "vault_connection"
        const val NOTICE = 1
    }
}
