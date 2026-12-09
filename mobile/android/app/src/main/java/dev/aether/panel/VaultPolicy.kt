package dev.aether.panel

import org.json.JSONArray
import org.json.JSONObject

internal data class VaultKeyRef(val category: String, val version: Long)

internal class VaultPolicy private constructor(
    private val grantTtl: IntRange,
    val acceptWindow: Long,
    val clockSkew: Long,
    val ledgerSeconds: Long,
    val ratePerMinute: Int,
    val burst: Int,
    val challengeSeconds: Long,
    val deviceSessionSeconds: Long,
) {
    fun checkTtl(ttl: Int) {
        require(ttl in grantTtl) { "The requested access duration is outside the vault policy." }
    }

    companion object {
        fun parse(text: String): VaultPolicy {
            val policy = JSONObject(text)
            require(policy.get("v") == 1) { "Unsupported vault policy version." }
            fun positive(key: String) = (policy.get(key) as Int).also { require(it > 0) }
            val min = positive("grant_ttl_min_seconds")
            val max = positive("grant_ttl_max_seconds")
            val ceiling = positive("grant_ceiling_seconds")
            require(min <= max && max <= ceiling) { "Invalid vault access duration policy." }
            val window = positive("accept_window_seconds").toLong()
            val skew = positive("clock_skew_seconds").toLong()
            val ledger = positive("nonce_ledger_seconds").toLong()
            require(ledger >= window + skew)
            return VaultPolicy(
                min..max, window, skew, ledger, positive("rate_per_minute"), positive("rate_burst"),
                positive("challenge_seconds").toLong(), positive("device_session_seconds").toLong(),
            )
        }

        fun requireHardware(hardwareBacked: Boolean, encoded: ByteArray?) {
            check(hardwareBacked && encoded == null) {
                "This phone cannot protect the vault keys in secure hardware."
            }
        }
    }
}

internal class VaultUseCases(text: String) {
    private data class UseCase(val operation: String, val categories: Set<String>)

    private val body = JSONObject(text).also { require(it.get("v") == 1) }
    private val operations = body.getJSONObject("operations").let { raw ->
        raw.keys().asSequence().associateWith { categories(raw.getJSONArray(it)) }
    }
    private val useCases = body.getJSONObject("use_cases").let { raw ->
        raw.keys().asSequence().associateWith {
            val entry = raw.getJSONObject(it)
            val operation = entry.getString("operation")
            val categories = categories(entry.getJSONArray("categories"))
            require(operations.getValue(operation).containsAll(categories))
            UseCase(operation, categories)
        }
    }

    fun permits(operation: String, useCase: String, refs: List<VaultKeyRef>): Boolean {
        val entry = useCases[useCase] ?: return false
        // The registry is the whole rule: a request is admitted when its
        // operation is the one the entry declares, when the entry's own
        // categories cover every key it asks for, and never for maintenance.
        // Which use cases may write a credential is data in this file, so it
        // changes with the registry rather than with a literal here.
        return operation == entry.operation && operation != "maintenance" &&
            refs.all { it.category in entry.categories }
    }

    fun delegated(activities: Set<Int>): Pair<List<String>, Set<String>> {
        require(activities.isNotEmpty() && activities.all { it in 0..3 })
        val chosen = useCases.filter { (id, entry) ->
            entry.operation !in setOf("maintenance", "credential_write") && id != "provider.oauth_callback" && (
                (0 in activities && (id.startsWith("panel.") || id.startsWith("provider.panel") ||
                    id == "memory.search_index")) ||
                (1 in activities && (id.startsWith("ingress.") || id.startsWith("chat.") ||
                    id.startsWith("workspace."))) ||
                (2 in activities && id.startsWith("scheduler.")) ||
                (3 in activities && id in setOf("provider.refresh", "provider.poll"))
            )
        }
        return chosen.keys.sorted() to chosen.values.flatMap { it.categories }.toSet()
    }

    private fun categories(array: JSONArray): Set<String> =
        (0 until array.length()).map(array::getString).toSet().also {
            require(it.isNotEmpty() && it.size == array.length() && VaultCrypto.CATEGORIES.containsAll(it))
        }
}
