package dev.aether.panel

import org.junit.Assert.assertEquals
import org.junit.Test

class VaultBackgroundTest {
    @Test
    fun backgroundGrantRecoversWithoutWorkManagerBackoff() {
        val results = listOf(
            LeaseExchange.Poll.BUSY, LeaseExchange.Poll.RETRY,
            LeaseExchange.Poll.MORE, LeaseExchange.Poll.IDLE,
        ).iterator()
        val waits = mutableListOf<Long>()
        val retry = drainVaultWake(live = { true }, poll = results::next, pause = { waits.add(it) })
        assertEquals(false, retry)
        assertEquals(listOf(250L, 500L), waits)
    }

    @Test
    fun defaultNetworkLossAndReturnAreVisibleWhenObserversRefresh() {
        val status = DefaultNetworkStatus<String>()
        val observed = mutableListOf<Boolean>()

        assertEquals(false, status.online)
        status.available("wifi") { observed.add(status.online) }
        status.lost("wifi") { observed.add(status.online) }
        status.available("mobile") { observed.add(status.online) }

        assertEquals(listOf(true, false, true), observed)
    }

    @Test
    fun lossOfAnOldNetworkDoesNotMarkItsReplacementOffline() {
        val status = DefaultNetworkStatus<String>()

        status.available("wifi") {}
        status.available("mobile") {}
        status.lost("wifi") { error("The default network did not change") }

        assertEquals(true, status.online)
    }

    @Test
    fun freshSignalsAdvanceDeferredWorkAndCoalesceDuringAnActiveAttempt() {
        var enqueued = 0
        val job = VaultWakeJob { enqueued++ }
        job.signal()
        job.signal()
        assertEquals(2, enqueued) // Both signals target the same unique WorkManager slot.
        var attempts = 0
        assertEquals(false, job.run(live = { true }) {
            if (++attempts == 1) {
                repeat(5) { job.signal() }
                true
            } else false
        })
        assertEquals(2, attempts)
        assertEquals(2, enqueued)
    }

    @Test
    fun registrationRetriesTheSameTopicUntilTheServerAcknowledges() {
        var stored: String? = null
        var generated = 0
        val attempts = mutableListOf<String>()
        val registration = WakeRegistration(
            load = { stored },
            save = { stored = it },
            generate = { "topic-${++generated}" },
            subscribe = { attempts.add("subscribe:$it"); true },
            publish = { attempts.add("publish:$it"); attempts.size == 4 },
        )
        assertEquals(false, registration.refresh())
        assertEquals(true, registration.refresh())
        assertEquals(1, generated)
        assertEquals(listOf("subscribe:topic-1", "publish:topic-1", "subscribe:topic-1", "publish:topic-1"), attempts)
    }

    @Test
    fun failedSubscriptionDoesNotPublishAnUnreachableRoute() {
        val registration = WakeRegistration(
            load = { "topic" }, save = { error("already stored") }, generate = { error("already stored") },
            subscribe = { false }, publish = { error("not subscribed") },
        )
        assertEquals(false, registration.refresh())
    }
}
