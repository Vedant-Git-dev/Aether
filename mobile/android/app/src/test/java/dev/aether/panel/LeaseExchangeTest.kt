package dev.aether.panel

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class LeaseExchangeTest {
    private val policy get() = sharedPolicy()
    private fun stamp(seconds: Long, boot: Int = 1) = LeaseLedger.Stamp(boot, seconds * 1000)
    private fun marker(index: Int, nonce: Int = index, epoch: Long = 3) =
        LeaseLedger.Marker(epoch, "request-$index", "nonce-$nonce", "digest-$index")

    @Test
    fun replayStateAndRateSurviveRestartAndReboot() {
        var saved: String? = null
        fun ledger() = LeaseLedger(policy, { saved }, { saved = it })
        repeat(6) { assertEquals(LeaseLedger.Result.ACCEPTED, ledger().consume(marker(it), stamp(100))) }
        assertEquals(LeaseLedger.Result.REPLAY, ledger().consume(marker(0), stamp(0, boot = 2)))
        assertEquals(LeaseLedger.Result.REPLAY, ledger().consume(marker(99, nonce = 0), stamp(0, boot = 2)))
        assertEquals(LeaseLedger.Result.RATE, ledger().consume(marker(6), stamp(0, boot = 2)))
        assertEquals(LeaseLedger.Result.REPLAY, ledger().consume(marker(6), stamp(2, boot = 2)))
        assertEquals(LeaseLedger.Result.REPLAY, ledger().consume(marker(99, nonce = 6), stamp(2, boot = 2)))
        assertEquals(LeaseLedger.Result.ACCEPTED, ledger().consume(marker(7), stamp(2, boot = 2)))
        assertFalse(saved.orEmpty().contains("ciphertext"))
    }

    @Test
    fun denyingRequestsCannotEvictLiveReplayMarkers() {
        var saved: String? = null
        val ledger = LeaseLedger(policy, { saved }, { saved = it })
        repeat(128) { index ->
            val expected = if (index < 6) LeaseLedger.Result.ACCEPTED else LeaseLedger.Result.RATE
            assertEquals(expected, ledger.consume(marker(index), stamp(100)))
        }
        assertEquals(LeaseLedger.Result.FULL, ledger.consume(marker(128), stamp(102)))
        assertEquals(LeaseLedger.Result.REPLAY, ledger.consume(marker(6), stamp(102)))
        assertEquals(LeaseLedger.Result.ACCEPTED, ledger.consume(marker(128), stamp(146)))
    }

    @Test
    fun failedDurableWriteStopsAcceptance() {
        val ledger = LeaseLedger(policy, { null }, { throw IllegalStateException("disk full") })
        assertThrows(IllegalStateException::class.java) { ledger.consume(marker(1), stamp(10)) }
    }

    private class Harness {
        val fixture = vaultVector("lease_exchange.json")
        val envelope = fixture.getJSONObject("envelope")
        val request = VaultWire.request(envelope.getJSONObject("body"))
        val policy = sharedPolicy()
        var saved: String? = null
        var unlocked = true
        var failWrite = false
        var suspendMillis = 0L
        var second = request.iat
        var prepares = 0
        var afterPrepare: () -> Unit = {}
        var afterFetch: () -> Unit = {}
        var afterRecord: () -> Unit = {}
        var atPost: () -> Unit = {}
        var acknowledge = false
        var reason: String? = null
        var denials = 0
        val decisions = mutableListOf<String>()
        val posted = mutableListOf<ByteArray>()

        fun exchange() = LeaseExchange(
            policy = policy,
            consume = LeaseLedger(policy, { saved }, {
                check(!failWrite)
                saved = it
            })::consume,
            clock = {
                val ms = second * 1000
                LeaseExchange.Time(second, LeaseLedger.Stamp(1, ms), ms - suspendMillis)
            },
            active = { unlocked },
            fetch = { envelope.also { afterFetch() } },
            verify = { request },
            record = { _, decision -> decisions.add(decision); afterRecord() },
            prepare = { _, _ ->
                reason?.let { throw LeaseExchange.Denied(it) }
                (++prepares).toString().toByteArray().also { afterPrepare() }
            },
            deny = { _, reason, _ -> "signed denial $reason ${++denials}".toByteArray() },
            post = { _, _, body, live ->
                atPost()
                if (!live()) false else {
                    posted.add(body)
                    acknowledge
                }
            },
        )
    }

    @Test
    fun lostAcknowledgementRetriesIdenticalBytesUntilAcknowledged() {
        val h = Harness()
        val exchange = h.exchange()
        exchange.poll(h.request.epoch)
        h.second++
        h.acknowledge = true
        exchange.poll(h.request.epoch)
        exchange.poll(h.request.epoch)
        assertEquals(1, h.prepares)
        assertEquals(2, h.posted.size)
        assertArrayEquals(h.posted[0], h.posted[1])
        assertFalse(h.saved.orEmpty().contains("box"))
    }

    @Test
    fun restartDoesNotRecreateLostGrantAndExpiryStopsRetry() {
        val h = Harness()
        val exchange = h.exchange()
        exchange.poll(h.request.epoch)
        h.exchange().poll(h.request.epoch)
        h.second = h.request.acceptUntil
        exchange.poll(h.request.epoch)
        assertEquals(1, h.prepares)
        assertEquals(1, h.posted.size)
    }

    @Test
    fun lockAtEveryAsyncBoundaryPreventsPosting() {
        for (step in 0..3) {
            val h = Harness()
            val lock = { h.unlocked = false }
            when (step) {
                0 -> h.afterFetch = lock
                1 -> h.afterPrepare = lock
                2 -> h.afterRecord = lock
                3 -> h.atPost = lock
            }
            h.exchange().poll(h.request.epoch)
            assertTrue(h.posted.isEmpty())
            if (step == 0) assertEquals(0, h.prepares)
        }
    }

    @Test
    fun ledgerFailureAndSuspendPreventPosting() {
        val failed = Harness()
        failed.failWrite = true
        failed.exchange().poll(failed.request.epoch)
        assertTrue(failed.posted.isEmpty())
        assertEquals(0, failed.prepares)
        val suspended = Harness()
        suspended.afterPrepare = {
            suspended.second += 2
            suspended.suspendMillis = 2000
        }
        suspended.exchange().poll(suspended.request.epoch)
        assertTrue(suspended.posted.isEmpty())
    }

    @Test
    fun onlyDurableUncertainEnableAllowsLockAtTheNextEpoch() {
        val tried = mutableListOf<Long>()
        val transition: (Long) -> Boolean = { tried.add(it); it == 4L }
        assertFalse(DeviceVault.transitionLock(3, false, transition))
        assertEquals(listOf(3L), tried)
        tried.clear()
        assertTrue(DeviceVault.transitionLock(3, true, transition))
        assertEquals(listOf(3L, 4L), tried)
    }

    @Test
    fun deniedCallbackRetriesIdenticalBytesAndCannotBecomeAGrantAfterRestart() {
        val h = Harness().apply { reason = "bad_scope" }
        val exchange = h.exchange()
        exchange.poll(h.request.epoch)
        h.second++
        exchange.poll(h.request.epoch)
        h.reason = null
        h.exchange().poll(h.request.epoch)
        assertEquals(2, h.posted.size)
        assertArrayEquals(h.posted[0], h.posted[1])
        assertEquals(1, h.denials)
        assertEquals(listOf("denied"), h.decisions)
        assertEquals(0, h.prepares)
        assertFalse(h.saved.orEmpty().contains("signed denial"))
    }
}
