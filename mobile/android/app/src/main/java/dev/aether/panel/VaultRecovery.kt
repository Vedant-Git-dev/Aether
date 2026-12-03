package dev.aether.panel

import java.io.InputStream
import java.security.MessageDigest
import java.security.SecureRandom
import org.bitcoinj.crypto.MnemonicCode
import org.json.JSONArray
import org.json.JSONObject

/** Recovery kits contain public metadata and authenticated, encrypted key wraps. */
internal object VaultRecovery {
    const val WORD_COUNT = 24
    private const val VERSION = 1
    private val manifestFields = setOf("v", "type", "vault", "device", "epoch", "revision", "previous_digest",
        "recovery_public", "recovery_verify", "entries", "ingress_public")
    private val lookupDomains = setOf("conclusion.key", "event.dedup", "focus.chat", "inbound.chat",
        "inbound.key", "inbound.message")

    fun words(entropy: ByteArray): List<String> {
        require(entropy.size == 32)
        return MnemonicCode.INSTANCE.toMnemonic(entropy)
    }

    fun entropy(words: List<String>): ByteArray {
        require(words.size == WORD_COUNT)
        return MnemonicCode.INSTANCE.toEntropy(words)
    }

    class Confirmation(private val original: ByteArray = ByteArray(32).also(SecureRandom()::nextBytes)) {
        private var shown = false
        private var closed = false

        fun reveal(): List<String> {
            check(!shown && !closed)
            shown = true
            return words(original)
        }

        fun confirm(entered: List<String>): ByteArray? {
            if (!shown || closed) return null
            val decoded = runCatching { entropy(entered) }.getOrNull() ?: return null
            if (!MessageDigest.isEqual(original, decoded)) {
                decoded.fill(0)
                return null
            }
            close()
            return decoded
        }

        fun close() {
            closed = true
            original.fill(0)
        }
    }

    fun suggestions(prefix: String): List<String> = if (prefix.length < 2) emptyList() else
        MnemonicCode.INSTANCE.wordList.asSequence().filter { it.startsWith(prefix) }.take(8).toList()

    fun exported(draft: JSONObject, digest: String): Boolean =
        draft.optString("kit_digest") == digest && draft.optString("receipt_digest") == digest

    fun verifyExport(expected: ByteArray, saved: InputStream) {
        val buffer = ByteArray(4096)
        var offset = 0
        while (offset < expected.size) {
            val count = saved.read(buffer, 0, minOf(buffer.size, expected.size - offset))
            require(count > 0) { "The saved recovery file is incomplete." }
            for (index in 0 until count) require(buffer[index] == expected[offset + index])
            offset += count
        }
        require(saved.read() == -1) { "The saved recovery file has unexpected data." }
    }

    fun categoryHeader(vault: String, category: String, version: Long): Map<String, Any> =
        mapOf("v" to VERSION, "vault" to vault, "cat" to category, "ver" to version)

    fun lookupHeader(vault: String, domain: String, id: String): Map<String, Any> =
        mapOf("v" to VERSION, "vault" to vault, "type" to "historical_lookup", "domain" to domain, "id" to id)

    data class Receipt(
        val vault: String, val origin: String, val serverKid: String, val phonePublic: String,
        val revision: Long, val digest: String,
    ) {
        fun fields() = mapOf("v" to VERSION, "vault" to vault, "origin" to origin, "server_kid" to serverKid,
            "phone_pub" to phonePublic, "revision" to revision, "digest" to digest)
    }

    class RecoveredKey(val header: Map<String, Any>, val key: ByteArray)
    internal data class Entry(val header: Map<String, Any>, val wrap: JSONObject, val backup: JSONObject)

    class Kit internal constructor(
        val receipt: Receipt,
        private val manifest: JSONObject,
        private val entries: List<Entry>,
        private val ingress: Map<Long, String>,
    ) {
        fun bytes(): ByteArray = Jcs.encode(receipt.fields() + ("manifest" to manifest))
        fun receiptBytes(): ByteArray = Jcs.encode(receipt.fields())

        fun <T> recover(expected: Receipt, entropy: ByteArray, use: (List<RecoveredKey>) -> T): T =
            withVerifiedKeys(expected, entropy, null, use)

        fun replacement(
            expected: Receipt, entropy: ByteArray, device: String, epoch: Long,
            wrap: (Map<String, Any>, ByteArray) -> Map<String, String>,
        ): Map<String, Any?> {
            val body = JSONObject(manifest.getJSONObject("body").toString())
            require(VaultWire.number(body, "epoch", 1) < epoch && epoch <= VaultWire.MAX_INTEGER)
            require(receipt.revision < VaultWire.MAX_INTEGER && body.getString("device") != device)
            VaultWire.bytes(device, 16)
            return recover(expected, entropy) { keys ->
                val items = objects(body, "entries") +
                    if (body.has("historical_lookups")) objects(body, "historical_lookups") else emptyList()
                for ((index, item) in items.withIndex()) {
                    item.put("wrap", JSONObject(wrap(keys[index].header, keys[index].key)))
                }
                body.put("device", device).put("epoch", epoch)
                    .put("revision", receipt.revision + 1).put("previous_digest", receipt.digest)
                body.keys().asSequence().associateWith(body::get)
            }
        }

        fun replaceAuthority(epoch: Long, entropy: ByteArray, crypto: VaultCrypto): Map<String, Any?> {
            val body = JSONObject(manifest.getJSONObject("body").toString())
            require(epoch in body.getLong("epoch")..VaultWire.MAX_INTEGER && receipt.revision < VaultWire.MAX_INTEGER)
            val pins = VaultCrypto.recovery(VaultWire.bytes(receipt.vault, 16), entropy)
            require(VaultCrypto.b64u(pins.hpkePublic) != body.getString("recovery_public") &&
                VaultCrypto.b64u(pins.signPublic) != body.getString("recovery_verify"))
            val items = objects(body, "entries") +
                if (body.has("historical_lookups")) objects(body, "historical_lookups") else emptyList()
            for ((index, entry) in entries.withIndex()) {
                val key = crypto.openWrap(entry.header, entry.wrap)
                try {
                    items[index].put("backup", JSONObject(VaultCrypto.backupWrap(pins.hpkePublic, entry.header, key)))
                } finally {
                    key.fill(0)
                }
            }
            body.put("epoch", epoch).put("revision", receipt.revision + 1).put("previous_digest", receipt.digest)
                .put("recovery_public", VaultCrypto.b64u(pins.hpkePublic))
                .put("recovery_verify", VaultCrypto.b64u(pins.signPublic))
            return body.keys().asSequence().associateWith(body::get)
        }

        fun rotate(
            category: String, epoch: Long, key: ByteArray,
            wrap: (Map<String, Any>, ByteArray) -> Map<String, String>,
        ): Map<String, Any?> {
            require(category in VaultCrypto.CATEGORIES && key.size == VaultCrypto.KEY_BYTES)
            val body = JSONObject(manifest.getJSONObject("body").toString())
            require(epoch >= body.getLong("epoch") && epoch <= VaultWire.MAX_INTEGER)
            require(receipt.revision < VaultWire.MAX_INTEGER)
            val items = objects(body, "entries")
            val categoryEntries = items.filter { it.getString("cat") == category }
            val version = categoryEntries.maxOf { it.getLong("ver") } + 1
            require(version <= VaultWire.MAX_INTEGER)
            categoryEntries.single { it.getString("status") == "active" }.put("status", "read_only")
            val header = categoryHeader(receipt.vault, category, version)
            val recoveryPublic = VaultWire.bytes(body.getString("recovery_public"), 32)
            val newEntry = JSONObject().put("cat", category).put("ver", version).put("status", "active")
                .put("wrap", JSONObject(wrap(header, key)))
                .put("backup", JSONObject(VaultCrypto.backupWrap(recoveryPublic, header, key)))
            body.put("entries", JSONArray((items + newEntry).sortedWith(
                compareBy({ it.getString("cat") }, { it.getLong("ver") }),
            )))
            if (category == "ingress") {
                body.getJSONArray("ingress_public").put(JSONObject().put("ver", version)
                    .put("public", VaultCrypto.b64u(VaultCrypto.ingressPublic(key))))
            }
            body.put("epoch", epoch).put("revision", receipt.revision + 1).put("previous_digest", receipt.digest)
            return body.keys().asSequence().associateWith(body::get)
        }

        fun verifyDeviceWraps(entropy: ByteArray, crypto: VaultCrypto) {
            withVerifiedKeys(receipt, entropy, crypto) { }
        }

        private fun <T> withVerifiedKeys(
            expected: Receipt, entropy: ByteArray, crypto: VaultCrypto?, use: (List<RecoveredKey>) -> T,
        ): T {
            require(expected == receipt) { "The recovery kit and receipt do not match." }
            val body = manifest.getJSONObject("body")
            val keys = mutableListOf<RecoveredKey>()
            try {
                VaultCrypto.recoveryAccess(VaultWire.bytes(receipt.vault, 16), entropy) { authority ->
                    require(VaultCrypto.b64u(authority.pins.hpkePublic) == body.getString("recovery_public") &&
                        VaultCrypto.b64u(authority.pins.signPublic) == body.getString("recovery_verify"))
                    for ((header, wrap, backup) in entries) {
                        val key = authority.open(header, backup)
                        keys.add(RecoveredKey(header, key))
                        require(key.size == VaultCrypto.KEY_BYTES)
                        if (header["cat"] == "ingress") {
                            require(ingress[header["ver"]] == VaultCrypto.b64u(VaultCrypto.ingressPublic(key)))
                        }
                        if (crypto != null) {
                            val deviceKey = crypto.openWrap(header, wrap)
                            try {
                                require(MessageDigest.isEqual(key, deviceKey))
                            } finally {
                                deviceKey.fill(0)
                            }
                        }
                    }
                }
                return use(keys)
            } finally {
                keys.forEach { it.key.fill(0) }
            }
        }
    }

    fun create(origin: String, serverKid: String, phonePublic: ByteArray, manifest: JSONObject): Kit {
        val body = manifest.getJSONObject("body")
        val receipt = Receipt(body.getString("vault"), origin, serverKid, VaultCrypto.b64u(phonePublic),
            body.getLong("revision"), VaultWire.digest(body))
        return read(Jcs.encode(receipt.fields() + ("manifest" to manifest)))
    }

    fun parseReceipt(bytes: ByteArray): Receipt = receipt(parse(bytes), emptySet())

    fun read(bytes: ByteArray): Kit {
        val document = parse(bytes)
        val receipt = receipt(document, setOf("manifest"))
        val manifest = document.getJSONObject("manifest")
        val public = VaultWire.bytes(receipt.phonePublic, 65)
        val body = VaultWire.verify(manifest, public, VaultCrypto.b64u(VaultCrypto.sha256(public)))
        val historical = body.has("historical_lookups")
        VaultWire.exact(body, if (historical) manifestFields + "historical_lookups" else manifestFields)
        require(VaultWire.number(body, "v", 1) == 1L && body.getString("type") == "manifest")
        require(body.getString("vault") == receipt.vault && VaultWire.digest(body) == receipt.digest)
        require(VaultWire.number(body, "revision", 1) == receipt.revision)
        VaultWire.number(body, "epoch", 1)
        VaultWire.bytes(body.getString("device"), 16)
        VaultWire.bytes(body.getString("recovery_public"), 32)
        VaultWire.bytes(body.getString("recovery_verify"), 32)
        if (receipt.revision == 1L) {
            require(body.isNull("previous_digest") && !historical)
        } else {
            VaultWire.bytes(body.getString("previous_digest"), 32)
        }

        val active = mutableSetOf<String>()
        val refs = mutableListOf<Pair<String, Long>>()
        val entries = objects(body, "entries").map { raw ->
            VaultWire.exact(raw, setOf("cat", "ver", "status", "wrap", "backup"))
            val category = raw.getString("cat")
            val version = VaultWire.number(raw, "ver", 1)
            require(category in VaultCrypto.CATEGORIES)
            refs.add(category to version)
            when (raw.getString("status")) {
                "active" -> require(active.add(category))
                "read_only" -> Unit
                else -> error("Invalid key status.")
            }
            entry(categoryHeader(receipt.vault, category, version), raw)
        }
        require(active == VaultCrypto.CATEGORIES.toSet() && refs == refs.distinct().sortedWith(
            compareBy({ it.first }, { it.second }),
        ))

        val ingress = objects(body, "ingress_public").map { raw ->
            VaultWire.exact(raw, setOf("ver", "public"))
            val encoded = raw.getString("public")
            VaultWire.bytes(encoded, 32)
            VaultWire.number(raw, "ver", 1) to encoded
        }
        require(ingress.map { it.first } == refs.filter { it.first == "ingress" }.map { it.second })

        val lookupRefs = mutableListOf<Pair<String, String>>()
        val lookups = if (!historical) emptyList() else objects(body, "historical_lookups").also {
            require(it.size in 1..32)
        }.map { raw ->
            VaultWire.exact(raw, setOf("domain", "id", "wrap", "backup"))
            val domain = raw.getString("domain")
            val id = raw.getString("id")
            require(domain in lookupDomains)
            VaultWire.bytes(id, 16)
            lookupRefs.add(domain to id)
            entry(lookupHeader(receipt.vault, domain, id), raw)
        }
        require(lookupRefs == lookupRefs.distinct().sortedWith(compareBy({ it.first }, { it.second })))
        return Kit(receipt, manifest, entries + lookups, ingress.toMap())
    }

    private fun receipt(raw: JSONObject, extra: Set<String>): Receipt {
        VaultWire.exact(raw, setOf("v", "vault", "origin", "server_kid", "phone_pub", "revision", "digest") + extra)
        require(VaultWire.number(raw, "v", 1) == 1L)
        val origin = raw.getString("origin")
        require(ShellPolicy.normalizedOrigin(origin) == origin)
        val vault = raw.getString("vault").also { VaultWire.bytes(it, 16) }
        val serverKid = raw.getString("server_kid").also { VaultWire.bytes(it, 32) }
        val phone = raw.getString("phone_pub").also { VaultWire.publicKey(VaultWire.bytes(it, 65)) }
        val digest = raw.getString("digest").also { VaultWire.bytes(it, 32) }
        return Receipt(vault, origin, serverKid, phone, VaultWire.number(raw, "revision", 1), digest)
    }

    private fun parse(bytes: ByteArray): JSONObject {
        require(bytes.size <= VaultWire.MAX_BYTES)
        return VaultWire.parse(bytes.decodeToString(throwOnInvalidSequence = true)).also {
            require(Jcs.encode(it).contentEquals(bytes))
        }
    }

    private fun objects(raw: JSONObject, field: String): List<JSONObject> =
        raw.getJSONArray(field).let { array: JSONArray -> List(array.length(), array::getJSONObject) }

    private fun entry(header: Map<String, Any>, raw: JSONObject): Entry {
        val wrap = raw.getJSONObject("wrap")
        VaultWire.exact(wrap, setOf("alg", "blob"))
        val blob = wrap.getString("blob")
        require(blob.length <= 4096)
        val decoded = VaultCrypto.unb64u(blob)
        require(decoded.size > 28 && VaultCrypto.b64u(decoded) == blob)
        require(wrap.getString("alg") in setOf("android-keystore-aes-gcm", "ios-secure-enclave"))
        val backup = raw.getJSONObject("backup")
        VaultWire.exact(backup, setOf("enc", "ct"))
        VaultWire.bytes(backup.getString("enc"), 32)
        VaultWire.bytes(backup.getString("ct"), VaultCrypto.KEY_BYTES + 16)
        return Entry(header, wrap, backup)
    }
}
