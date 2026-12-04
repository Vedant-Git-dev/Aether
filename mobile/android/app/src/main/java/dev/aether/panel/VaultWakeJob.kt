package dev.aether.panel

/** Fresh signals replace deferred work and request one more pass from a running worker. */
internal class VaultWakeJob(private val enqueue: (Boolean) -> Unit) {
    private val monitor = Any()
    private var running = false
    private var signalled = false
    private var expedite = false

    fun signal(urgent: Boolean = false) = synchronized(monitor) {
        if (running) {
            signalled = true
            expedite = expedite || urgent
        } else {
            enqueue(urgent)
        }
    }

    fun run(live: () -> Boolean, attempt: () -> Boolean): Boolean {
        synchronized(monitor) {
            if (!live()) return false
            if (running) return true
            running = true
        }
        var released = false
        try {
            while (live()) {
                val result = attempt()
                synchronized(monitor) {
                    if (signalled && live()) {
                        signalled = false
                        expedite = false
                    } else {
                        if (signalled) enqueue(expedite)
                        signalled = false
                        expedite = false
                        running = false
                        released = true
                        return result
                    }
                }
            }
            return false
        } finally {
            synchronized(monitor) {
                if (!released) {
                    running = false
                    if (signalled) {
                        enqueue(expedite)
                        signalled = false
                        expedite = false
                    }
                }
            }
        }
    }
}

internal fun drainVaultWake(
    live: () -> Boolean,
    poll: () -> LeaseExchange.Poll,
    pause: (Long) -> Unit,
): Boolean {
    var completed = 0
    var busy = 0
    var failures = 0
    while (completed < 6 && live()) {
        when (poll()) {
            LeaseExchange.Poll.IDLE -> return false
            LeaseExchange.Poll.BUSY -> {
                if (++busy == 5) return true
                pause(250)
            }
            LeaseExchange.Poll.FOLLOW_UP -> pause(1_000)
            LeaseExchange.Poll.RETRY -> {
                if (++failures == 2) return true
                pause(500)
            }
            LeaseExchange.Poll.MORE -> {
                completed++
                busy = 0
                failures = 0
            }
        }
    }
    return live()
}
