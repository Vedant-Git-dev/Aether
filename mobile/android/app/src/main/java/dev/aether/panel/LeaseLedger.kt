package dev.aether.panel

import org.json.JSONArray
import org.json.JSONObject

internal class LeaseLedger(
    private val policy: VaultPolicy,
    private val read: () -> String?,
    private val write: (String) -> Unit,
) {
    data class Stamp(val boot: Int, val elapsed: Long)
    data class Marker(val epoch: Long, val request: String, val nonce: String, val digest: String)
    enum class Result { ACCEPTED, REPLAY, RATE, FULL }

    private val capacity = policy.burst * TOKEN

    fun consume(marker: Marker, stamp: Stamp): Result {
        require(stamp.boot >= 0 && stamp.elapsed >= 0)
        val saved = read()?.let(::JSONObject)
        val entries = JSONArray()
        var credit = capacity
        if (saved != null) {
            val oldBoot = saved.getInt("boot")
            val oldElapsed = saved.getLong("elapsed")
            require(oldBoot <= stamp.boot && oldElapsed >= 0)
            val elapsed = if (oldBoot == stamp.boot) stamp.elapsed - oldElapsed else stamp.elapsed
            require(elapsed >= 0)
            // Only count time measured in an observed boot. A wall clock jump cannot refill the bucket.
            val delta = elapsed.coerceAtMost(policy.ledgerSeconds * 1000 + capacity)
            credit = minOf(capacity, saved.getLong("credit") + delta * policy.ratePerMinute)
            val oldEntries = saved.getJSONArray("entries")
            for (index in 0 until oldEntries.length()) {
                val entry = oldEntries.getJSONObject(index)
                val remaining = entry.getLong("remaining") - delta
                if (remaining <= 0) continue
                if (marker.request == entry.getString("request") || marker.nonce == entry.getString("nonce")) {
                    return Result.REPLAY
                }
                entries.put(entry.put("remaining", remaining))
            }
        }
        if (entries.length() >= MAX_MARKERS) return Result.FULL
        val limited = credit < TOKEN
        entries.put(
            JSONObject().put("epoch", marker.epoch).put("request", marker.request)
                .put("nonce", marker.nonce).put("digest", marker.digest)
                .put("remaining", policy.ledgerSeconds * 1000),
        )
        write(
            JSONObject().put("boot", stamp.boot).put("elapsed", stamp.elapsed)
                .put("credit", if (limited) credit else credit - TOKEN).put("entries", entries).toString(),
        )
        return if (limited) Result.RATE else Result.ACCEPTED
    }

    private companion object {
        const val MAX_MARKERS = 128
        const val TOKEN = 60_000L
    }
}
