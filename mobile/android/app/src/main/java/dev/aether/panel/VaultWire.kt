package dev.aether.panel

import com.nimbusds.jose.JWSHeader
import com.nimbusds.jose.JWSObject
import com.nimbusds.jose.Payload
import com.nimbusds.jose.crypto.ECDSASigner
import com.nimbusds.jose.crypto.ECDSAVerifier
import com.nimbusds.jose.jwk.Curve
import com.nimbusds.jose.jwk.ECKey
import com.nimbusds.jose.util.Base64URL
import java.security.PrivateKey
import java.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener

internal object VaultWire {
    const val MAX_BYTES = 128 * 1024
    const val MAX_INTEGER = 9_007_199_254_740_991L
    private val common = setOf("v", "type", "vault", "device", "epoch")
    private val requestFields = common + setOf(
        "boot", "task", "operation", "use_case", "request", "nonce", "iat", "accept_until",
        "refs", "ttl", "epk", "manifest_digest",
    )
    private val b64 = Base64.getUrlEncoder().withoutPadding()

    fun parse(text: String): JSONObject = StrictJson(text).read()

    fun bytes(value: String, size: Int): ByteArray = VaultCrypto.unb64u(value).also {
        require(it.size == size && VaultCrypto.b64u(it) == value)
    }

    fun exact(body: JSONObject, fields: Set<String>) {
        require(body.keys().asSequence().toSet() == fields)
    }

    fun number(body: JSONObject, field: String, min: Long = 0): Long {
        val value = when (val raw = body.get(field)) {
            is Long -> raw
            is Int -> raw.toLong()
            else -> throw IllegalArgumentException("Invalid vault counter.")
        }
        require(value in min..MAX_INTEGER)
        return value
    }

    fun digest(body: Any): String = VaultCrypto.b64u(VaultCrypto.sha256(Jcs.encode(body)))

    private fun protectedHeader(kid: String): Base64URL =
        Base64URL.encode(Jcs.encode(mapOf("alg" to "ES256", "kid" to kid)))

    fun sign(body: Map<String, Any?>, public: ByteArray, key: PrivateKey): ByteArray {
        val kid = VaultCrypto.b64u(VaultCrypto.sha256(public))
        val protected = protectedHeader(kid)
        val jws = JWSObject(JWSHeader.parse(protected), Payload(Jcs.encode(body)))
        jws.sign(ECDSASigner(key, Curve.P_256))
        return Jcs.encode(mapOf("body" to body, "protected" to protected.toString(), "signature" to jws.signature.toString()))
    }

    fun publicKey(public: ByteArray): ECKey {
        require(public.size == 65 && public[0] == 4.toByte())
        return ECKey.Builder(
            Curve.P_256,
            Base64URL.encode(public.copyOfRange(1, 33)),
            Base64URL.encode(public.copyOfRange(33, 65)),
        ).build()
    }

    fun verify(envelope: JSONObject, public: ByteArray, kid: String): JSONObject {
        require(VaultCrypto.b64u(VaultCrypto.sha256(public)) == kid)
        exact(envelope, setOf("body", "protected", "signature"))
        val body = envelope.getJSONObject("body")
        val protected = protectedHeader(kid)
        require(envelope.getString("protected") == protected.toString())
        val signature = envelope.getString("signature")
        bytes(signature, 64)
        val jws = JWSObject(protected, Base64URL.encode(Jcs.encode(body)), Base64URL(signature))
        require(jws.verify(ECDSAVerifier(publicKey(public))))
        return body
    }

    fun request(body: JSONObject): LeaseRequest {
        exact(body, requestFields)
        require(number(body, "v", 1) == 1L && body.getString("type") == "lease_request")
        for (field in listOf("vault", "device", "boot", "task", "request")) bytes(body.getString(field), 16)
        for (field in listOf("nonce", "manifest_digest")) bytes(body.getString(field), 32)
        val array = body.getJSONArray("refs")
        val refs = (0 until array.length()).map {
            val ref = array.getJSONObject(it)
            exact(ref, setOf("cat", "ver"))
            val category = ref.getString("cat")
            require(category in VaultCrypto.CATEGORIES)
            VaultKeyRef(category, number(ref, "ver", 1))
        }
        require(refs.isNotEmpty() && refs == refs.distinct().sortedWith(compareBy(VaultKeyRef::category, VaultKeyRef::version)))
        val ttl = number(body, "ttl")
        require(ttl <= Int.MAX_VALUE)
        return LeaseRequest(
            identity = mapOf(
                "v" to 1, "vault" to body.getString("vault"), "device" to body.getString("device"),
                "epoch" to number(body, "epoch", 1), "boot" to body.getString("boot"),
                "task" to body.getString("task"), "request" to body.getString("request"),
                "nonce" to body.getString("nonce"), "request_digest" to digest(body),
            ),
            operation = body.getString("operation"), useCase = body.getString("use_case"),
            iat = number(body, "iat"), acceptUntil = number(body, "accept_until"),
            ttl = ttl.toInt(), recipient = bytes(body.getString("epk"), 32),
            manifest = body.getString("manifest_digest"), refs = refs,
        )
    }

    fun grantPlaintext(refs: List<VaultKeyRef>, keys: List<ByteArray>): ByteArray {
        require(refs.size == keys.size && keys.all { it.size == 32 })
        val start = "{\"keys\":[".toByteArray(Charsets.US_ASCII)
        val end = "]}".toByteArray(Charsets.US_ASCII)
        val prefixes = refs.mapIndexed { index, ref ->
            require(ref.category in VaultCrypto.CATEGORIES && ref.version in 1..MAX_INTEGER)
            val separator = if (index == 0) "" else ","
            "$separator{\"cat\":\"${ref.category}\",\"key\":\"".toByteArray(Charsets.US_ASCII)
        }
        val suffixes = refs.map { "\",\"ver\":${it.version}}".toByteArray(Charsets.US_ASCII) }
        val result = ByteArray(start.size + end.size + refs.indices.sumOf { prefixes[it].size + 43 + suffixes[it].size })
        start.copyInto(result)
        var offset = start.size
        try {
            for (index in refs.indices) {
                val encoded = b64.encode(keys[index])
                try {
                    prefixes[index].copyInto(result, offset)
                    offset += prefixes[index].size
                    encoded.copyInto(result, offset)
                    offset += encoded.size
                    suffixes[index].copyInto(result, offset)
                    offset += suffixes[index].size
                } finally {
                    encoded.fill(0)
                }
            }
            end.copyInto(result, offset)
            return result
        } catch (error: Exception) {
            result.fill(0)
            throw error
        }
    }

    fun control(vault: String, device: String, epoch: Long, op: String, challenge: String, now: Long): Map<String, Any> {
        require(op in setOf("lock", "enable", "retire") && epoch in 1 until MAX_INTEGER)
        bytes(challenge, 32)
        return mapOf(
            "v" to 1, "type" to "control", "vault" to vault, "device" to device,
            "epoch" to epoch, "op" to op, "next_epoch" to epoch + 1, "challenge" to challenge, "iat" to now,
        )
    }
}

internal data class LeaseRequest(
    val identity: Map<String, Any>,
    val operation: String,
    val useCase: String,
    val iat: Long,
    val acceptUntil: Long,
    val ttl: Int,
    val recipient: ByteArray,
    val manifest: String,
    val refs: List<VaultKeyRef>,
) {
    val epoch = identity.getValue("epoch") as Long
    val marker = LeaseLedger.Marker(
        epoch, identity.getValue("request") as String, identity.getValue("nonce") as String,
        identity.getValue("request_digest") as String,
    )

    fun matches(vault: String?, device: String?, expectedEpoch: Long): Boolean =
        identity["vault"] == vault && identity["device"] == device && epoch == expectedEpoch

    fun expires(now: Long): Long = minOf(iat, now) + ttl

    fun fresh(now: Long, policy: VaultPolicy): Boolean =
        iat <= now + policy.clockSkew && acceptUntil == iat + policy.acceptWindow && now < acceptUntil

    fun grantHeader(lease: String, now: Long): Map<String, Any> = identity + mapOf(
        "type" to "lease_grant", "lease" to lease, "iat" to now, "exp" to expires(now),
        "refs" to refs.map { mapOf("cat" to it.category, "ver" to it.version) }, "manifest_digest" to manifest,
    )

    fun denial(now: Long, reason: String): Map<String, Any> {
        require(reason in setOf("locked", "stale", "bad_scope", "rate", "user_required", "manifest", "unavailable"))
        return identity + mapOf("type" to "lease_denied", "iat" to now, "reason" to reason)
    }
}

/** JSONTokener is permissive on Android. Check grammar and duplicate names before constructing objects. */
private class StrictJson(private val text: String) {
    private var at = 0

    fun read(): JSONObject {
        require(text.length <= VaultWire.MAX_BYTES)
        val result = value(0) as JSONObject
        require(peek() == null)
        return result
    }

    private fun peek(): Char? {
        while (at < text.length && text[at] in " \t\n\r") at++
        return text.getOrNull(at)
    }

    private fun take(char: Char): Boolean {
        if (peek() != char) return false
        at++
        return true
    }

    private fun value(depth: Int): Any {
        require(depth <= 32)
        return when (peek()) {
            '{' -> JSONObject().also { result ->
                at++
                if (!take('}')) {
                    do {
                        require(peek() == '"')
                        val key = string()
                        require(!result.has(key) && take(':'))
                        result.put(key, value(depth + 1))
                    } while (take(','))
                    require(take('}'))
                }
            }
            '[' -> JSONArray().also { result ->
                at++
                if (!take(']')) {
                    do { result.put(value(depth + 1)) } while (take(','))
                    require(take(']'))
                }
            }
            '"' -> string()
            't' -> literal("true", true)
            'f' -> literal("false", false)
            'n' -> literal("null", JSONObject.NULL)
            else -> integer()
        }
    }

    private fun string(): String {
        val start = at++
        while (at < text.length) {
            val char = text[at++]
            require(char >= ' ')
            if (char == '"') {
                val value = JSONTokener(text.substring(start, at)).nextValue() as String
                require(Charsets.UTF_8.newEncoder().canEncode(value))
                return value
            }
            if (char == '\\') {
                val escape = text.getOrNull(at++)
                require(escape != null && escape in "\"\\/bfnrtu")
                if (escape == 'u') {
                    repeat(4) {
                        val hex = text.getOrNull(at++)
                        require(hex != null && hex in "0123456789abcdefABCDEF")
                    }
                }
            }
        }
        throw IllegalArgumentException("Unterminated vault JSON string.")
    }

    private fun literal(word: String, value: Any): Any {
        require(text.startsWith(word, at))
        at += word.length
        return value
    }

    private fun integer(): Long {
        val start = at
        if (text.getOrNull(at) == '-') at++
        while (text.getOrNull(at)?.let { it in '0'..'9' } == true) at++
        val raw = text.substring(start, at)
        val result = raw.toLong()
        require(result in -VaultWire.MAX_INTEGER..VaultWire.MAX_INTEGER && result.toString() == raw)
        return result
    }
}
