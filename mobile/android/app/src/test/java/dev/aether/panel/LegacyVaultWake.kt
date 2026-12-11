package dev.aether.panel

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
