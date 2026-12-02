package dev.aether.panel

internal class LeaseExchange(
    private val policy: VaultPolicy,
    private val consume: (LeaseLedger.Marker, LeaseLedger.Stamp) -> LeaseLedger.Result?,
    private val clock: () -> Time,
    private val active: (Long) -> Boolean,
    private val fetch: (Long) -> org.json.JSONObject?,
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

    internal class Denied(val reason: String) : Exception()

    private data class Response(
        val marker: LeaseLedger.Marker,
        val body: ByteArray,
        val path: String,
        val started: Time,
        val deadline: Long,
    )

    private val polling = Any()
    @Volatile private var retry: Response? = null

    fun cancel() {
        retry = null
    }

    fun poll(epoch: Long) = synchronized(polling) {
        try {
            exchange(epoch)
        } catch (_: Exception) {
            // Transport and storage failures stay local. Never quote input, URLs, or key material.
        }
    }

    private fun exchange(epoch: Long) {
        if (!active(epoch)) return cancel()
        val started = clock()
        val envelope = fetch(epoch) ?: return cancel()
        if (!active(epoch)) return cancel()
        val request = verify(envelope)
        val received = clock()
        if (request.epoch != epoch || !received.continuesFrom(started) || !request.fresh(received.wall, policy)) {
            return cancel()
        }
        val cached = retry
        if (cached != null && cached.marker == request.marker) {
            send(epoch, cached)
            return
        }
        cancel()
        policy.checkTtl(request.ttl)
        val now = received.wall
        val exp = request.expires(now)
        if (exp <= now) return
        val result = consume(request.marker, received.stamp) ?: return
        if (result in setOf(LeaseLedger.Result.REPLAY, LeaseLedger.Result.FULL) || !active(epoch)) return
        val response = try {
            if (result == LeaseLedger.Result.RATE) throw Denied("rate")
            val body = prepare(request, now) ?: return
            Response(request.marker, body, "/api/v1/vault/grant", received, minOf(exp, request.acceptUntil))
        } catch (rejected: Denied) {
            Response(
                request.marker, deny(request, rejected.reason, now),
                "/api/v1/vault/deny", received, request.acceptUntil,
            )
        }
        record(request, if (response.path == "/api/v1/vault/grant") "granted" else "denied")
        retry = response
        send(epoch, response)
    }

    private fun send(epoch: Long, response: Response) {
        val live = {
            val current = clock()
            active(epoch) && current.continuesFrom(response.started) &&
                current.wall < response.deadline &&
                current.stamp.elapsed - response.started.stamp.elapsed <
                (response.deadline - response.started.wall) * 1000
        }
        if (!live() || post(epoch, response.path, response.body, live) || !live()) cancel()
    }
}
