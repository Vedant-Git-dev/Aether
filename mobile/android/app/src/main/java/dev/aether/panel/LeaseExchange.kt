package dev.aether.panel

internal class LeaseExchange(
    private val policy: VaultPolicy,
    private val consume: (LeaseLedger.Marker, LeaseLedger.Stamp) -> LeaseLedger.Result?,
    private val clock: () -> Time,
    private val active: (Long) -> Boolean,
    private val fetch: (Long, String?) -> org.json.JSONObject?,
    private val verify: (org.json.JSONObject) -> LeaseRequest,
    private val record: (LeaseRequest, String) -> Unit,
    private val prepare: (LeaseRequest, Long) -> ByteArray?,
    private val deny: (LeaseRequest, String, Long) -> ByteArray,
    private val post: (Long, String, ByteArray, () -> Boolean) -> Boolean,
) {
    data class Time(val wall: Long, val stamp: LeaseLedger.Stamp, val uptime: Long, val millis: Long = wall * 1000) {
        fun continuesFrom(earlier: Time): Boolean {
            val elapsed = stamp.elapsed - earlier.stamp.elapsed
            val awake = uptime - earlier.uptime
            return stamp.boot == earlier.stamp.boot && elapsed >= 0 && awake >= 0 &&
                awake + 250 >= elapsed && kotlin.math.abs(millis - earlier.millis - elapsed) <= 1500
        }
    }

    enum class Poll { IDLE, MORE, FOLLOW_UP, RETRY, BUSY }

    internal class Denied(val reason: String) : Exception()

    private data class Response(
        val marker: LeaseLedger.Marker,
        val body: ByteArray,
        val path: String,
        val started: Time,
        val deadline: Long,
    )

    private data class FollowUp(val marker: LeaseLedger.Marker, val boot: Int, val deadline: Long)

    private val polling = Any()
    @Volatile private var followUp: FollowUp? = null
    @Volatile private var retry: Response? = null

    fun cancel() {
        followUp = null
        retry = null
    }

    fun poll(epoch: Long, live: () -> Boolean = { true }) = synchronized(polling) {
        val canIssue = { live() && active(epoch) }
        try {
            exchange(epoch, canIssue)
        } catch (_: Exception) {
            if (canIssue()) Poll.RETRY else stopped(epoch)
        }
    }

    private fun idle(): Poll {
        cancel()
        return Poll.IDLE
    }

    private fun stopped(epoch: Long): Poll = if (active(epoch)) Poll.IDLE else idle()

    private fun watchReplacement(request: LeaseRequest, received: Time) {
        if (followUp?.marker == request.marker) return
        val deadline = minOf(request.acceptUntil, request.iat + request.ttl)
        // Allow for clock skew and the server's next queue sweep after expiry.
        val remaining = deadline - received.wall + policy.clockSkew + 3
        followUp = FollowUp(request.marker, received.stamp.boot, received.stamp.elapsed + remaining * 1000)
    }

    private fun waitForReplacement(epoch: Long): Poll {
        retry = null
        val watch = followUp ?: return Poll.IDLE
        val stamp = clock().stamp
        return if (watch.marker.epoch == epoch && active(epoch) &&
            watch.boot == stamp.boot && stamp.elapsed < watch.deadline
        ) Poll.FOLLOW_UP else idle()
    }

    private fun exchange(epoch: Long, canIssue: () -> Boolean): Poll {
        if (!canIssue()) return stopped(epoch)
        val started = clock()
        val skip = followUp?.takeIf { retry == null && it.marker.epoch == epoch &&
            it.boot == started.stamp.boot && started.stamp.elapsed < it.deadline
        }?.marker?.request
        val envelope = fetch(epoch, skip)
        if (!canIssue()) return stopped(epoch)
        if (envelope == null) return waitForReplacement(epoch)
        val request = verify(envelope)
        val received = clock()
        if (request.epoch != epoch || !received.continuesFrom(started)) return idle()
        if (!request.fresh(received.wall, policy)) return waitForReplacement(epoch)
        if (!canIssue()) return stopped(epoch)
        val cached = retry
        if (cached != null && cached.marker == request.marker) {
            return send(epoch, cached, canIssue)
        }
        retry = null
        policy.checkTtl(request.ttl)
        val now = received.wall
        val exp = request.expires(now)
        if (exp <= now) {
            watchReplacement(request, received)
            return waitForReplacement(epoch)
        }
        val result = consume(request.marker, received.stamp) ?: return stopped(epoch)
        if (result == LeaseLedger.Result.FULL) return waitForReplacement(epoch)
        watchReplacement(request, received)
        if (!canIssue()) return stopped(epoch)
        if (result == LeaseLedger.Result.REPLAY) return waitForReplacement(epoch)
        val response = try {
            if (result == LeaseLedger.Result.RATE) throw Denied("rate")
            val body = prepare(request, now) ?: return Poll.IDLE
            Response(request.marker, body, "/api/v1/vault/grant", received, minOf(exp, request.acceptUntil))
        } catch (rejected: Denied) {
            Response(
                request.marker, deny(request, rejected.reason, now),
                "/api/v1/vault/deny", received, request.acceptUntil,
            )
        }
        if (!canIssue()) return Poll.IDLE
        record(request, if (response.path == "/api/v1/vault/grant") "granted" else "denied")
        if (!canIssue()) return Poll.IDLE
        retry = response
        return send(epoch, response, canIssue)
    }

    private fun send(epoch: Long, response: Response, canIssue: () -> Boolean): Poll {
        val live = {
            val current = clock()
            canIssue() && current.continuesFrom(response.started) &&
                current.wall < response.deadline &&
                current.stamp.elapsed - response.started.stamp.elapsed <
                (response.deadline - response.started.wall) * 1000
        }
        if (!live()) return if (canIssue()) waitForReplacement(epoch) else stopped(epoch)
        if (post(epoch, response.path, response.body, live)) {
            cancel()
            return Poll.MORE
        }
        return when {
            live() -> Poll.RETRY
            !canIssue() -> stopped(epoch)
            else -> waitForReplacement(epoch)
        }
    }
}
