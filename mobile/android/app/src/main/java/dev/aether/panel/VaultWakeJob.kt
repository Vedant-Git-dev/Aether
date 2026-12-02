package dev.aether.panel

/** Fresh signals replace deferred work and request one more pass from a running worker. */
internal class VaultWakeJob(private val enqueue: () -> Unit) {
    private val monitor = Object()
    private var running = false
    private var signalled = false

    fun signal() = synchronized(monitor) {
        if (running) {
            signalled = true
            monitor.notifyAll()
        } else {
            enqueue()
        }
    }

    fun pause(millis: Long) = synchronized(monitor) {
        if (!signalled) monitor.wait(millis)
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
                    } else {
                        if (signalled) enqueue()
                        signalled = false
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
                        signalled = false
                        enqueue()
                    }
                }
            }
        }
    }
}
