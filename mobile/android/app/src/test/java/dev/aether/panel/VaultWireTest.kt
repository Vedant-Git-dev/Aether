package dev.aether.panel

import java.io.File
import java.math.BigInteger
import java.security.AlgorithmParameters
import java.security.KeyFactory
import java.security.spec.ECGenParameterSpec
import java.security.spec.ECParameterSpec
import java.security.spec.ECPrivateKeySpec
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

internal fun vaultVector(name: String) =
    JSONObject(File(System.getProperty("aether.vectors.dir"), name).readText())

internal fun sharedPolicy() =
    VaultPolicy.parse(File(System.getProperty("aether.vault.dir"), "policy.v1.json").readText())

class VaultWireTest {
    @Test
    fun verifiesPythonSignatureAndRejectsBoundFieldTampering() {
        val fixture = vaultVector("es256_python.json")
        val envelope = fixture.getJSONObject("envelope")
        val public = VaultCrypto.unb64u(fixture.getString("public"))
        val kid = fixture.getString("kid")
        assertEquals(fixture.getString("digest"), VaultWire.digest(VaultWire.verify(envelope, public, kid)))
        for (field in fixture.getJSONObject("body").keys()) {
            val changed = JSONObject(envelope.toString())
            changed.getJSONObject("body").put(field, "tampered")
            assertThrows(Exception::class.java) { VaultWire.verify(changed, public, kid) }
        }
        assertThrows(Exception::class.java) { VaultWire.verify(envelope, public, "wrong signer") }
    }

    @Test
    fun strictJsonRejectsAmbiguousNetworkInput() {
        for (raw in listOf(
            """{"x":{"a":1,"\u0061":2}}""",
            """{"x":1.0}""", """{"x":1e0}""", """{"x":9007199254740992}""",
            """{"x":01}""", """{"x":-0}""", """{"x":'quoted'}""", """{"x":1,}""",
            """{"x":"\uD800"}""", """{"x":1} {}""",
        )) {
            assertThrows(raw, Exception::class.java) { VaultWire.parse(raw) }
        }
        assertEquals(1, VaultWire.parse("""{"x":1}""").getInt("x"))
    }

    @Test
    fun grantPlaintextMatchesPythonWithoutStringifyingKeys() {
        val fixture = vaultVector("hpke_python.json")
        val keys = (0..1).map { index -> ByteArray(32) { ((if (index == 0) 192 else 224) + it).toByte() } }
        val refs = listOf(VaultKeyRef("memory", 1), VaultKeyRef("operations", 1))
        val plaintext = VaultWire.grantPlaintext(refs, keys)
        assertArrayEquals(VaultCrypto.unb64u(fixture.getString("plaintext")), plaintext)
    }

    @Test
    fun pythonLeaseRequestMatchesPinsPolicyAndExactWindow() {
        val fixture = vaultVector("lease_exchange.json")
        val raw = fixture.getJSONObject("envelope")
        val body = VaultWire.verify(raw, VaultCrypto.unb64u(fixture.getString("server_public")), fixture.getString("server_kid"))
        val request = VaultWire.request(body)
        val registry = VaultUseCases(File(System.getProperty("aether.vault.dir"), "use_cases.v1.json").readText())
        assertEquals(fixture.getString("digest"), request.marker.digest)
        assertTrue(request.matches(body.getString("vault"), body.getString("device"), request.epoch))
        assertFalse(request.matches(body.getString("vault"), "other phone", request.epoch))
        assertFalse(request.matches("other vault", body.getString("device"), request.epoch))
        assertFalse(request.matches(body.getString("vault"), body.getString("device"), request.epoch + 1))
        assertTrue(registry.permits(request.operation, request.useCase, request.refs))
        assertFalse(registry.permits(request.operation, request.useCase, request.refs + VaultKeyRef("credentials", 1)))
        assertFalse(registry.permits("panel_write", request.useCase, request.refs))
        assertFalse(registry.permits(request.operation, "unregistered", request.refs))

        val policy = sharedPolicy()
        assertTrue(request.fresh(request.iat - 15, policy))
        assertFalse(request.fresh(request.iat - 16, policy))
        assertTrue(request.fresh(request.acceptUntil - 1, policy))
        assertFalse(request.fresh(request.acceptUntil, policy))
        assertFalse(request.fresh(request.acceptUntil + 1, policy))
        assertFalse(request.copy(acceptUntil = request.acceptUntil + 1).fresh(request.iat, policy))
        assertEquals(request.iat - 1 + request.ttl, request.expires(request.iat - 1))
        assertEquals(request.iat + request.ttl, request.expires(request.iat + 1))

        val refs = body.getJSONArray("refs")
        val negatives = mapOf(
            "epk" to (body.getString("epk") + "="), "nonce" to "badLength", "epoch" to "3",
            "vault" to 1, "iat" to 1.5, "type" to "lease_grant", "v" to 2, "ttl" to true,
            "refs" to org.json.JSONArray().put(refs[1]).put(refs[0]),
        )
        negatives.forEach { (key, value) ->
            val invalid = JSONObject(body.toString()).put(key, value)
            assertThrows(key, Exception::class.java) { VaultWire.request(invalid) }
        }
        for (invalid in listOf(
            JSONObject(body.toString()).put("callback", "https://other.test"),
            JSONObject(body.toString()).put("refs", org.json.JSONArray().put(refs[0]).put(refs[0])),
        )) {
            assertThrows(Exception::class.java) { VaultWire.request(invalid) }
        }
    }

    @Test
    fun kotlinSignsGrantDenialAndControlForPython() {
        val fixture = vaultVector("lease_exchange.json")
        val request = VaultWire.request(fixture.getJSONObject("envelope").getJSONObject("body"))
        val phone = vaultVector("kotlin/es256_kotlin.json")
        val public = VaultCrypto.unb64u(phone.getString("public"))
        val private = BigInteger(1, VaultCrypto.unb64u(phone.getString("private")))
        val params = AlgorithmParameters.getInstance("EC").apply { init(ECGenParameterSpec("secp256r1")) }
        val key = KeyFactory.getInstance("EC").generatePrivate(
            ECPrivateKeySpec(private, params.getParameterSpec(ECParameterSpec::class.java)),
        )
        fun signed(body: Map<String, Any?>): JSONObject {
            val output = VaultWire.sign(body, public, key)
            return VaultWire.parse(output.toString(Charsets.UTF_8))
        }
        val header = request.grantHeader(VaultCrypto.b64u(ByteArray(16) { 11 }), request.iat + 1)
        val keys = request.refs.indices.map { index -> ByteArray(32) { (index + 1).toByte() } }
        val box = VaultCrypto.grantBox(VaultCrypto.grantContext(request.recipient), header, request.refs, keys)
        val grant = signed(header + ("box" to box))
        val denial = signed(request.denial(request.iat + 1, "bad_scope"))
        val control = signed(VaultWire.control(
            request.identity.getValue("vault") as String, request.identity.getValue("device") as String,
            request.epoch, "lock", VaultCrypto.b64u(ByteArray(32) { 4 }), request.iat,
        ))
        val emitted = mapOf("grant" to grant, "deny" to denial, "control" to control)
        val golden = vaultVector("kotlin/lease_exchange.json")
        for ((name, envelope) in emitted) {
            val actual = VaultWire.verify(envelope, public, phone.getString("kid"))
            val expected = VaultWire.verify(golden.getJSONObject(name), public, phone.getString("kid"))
            if (name == "grant") {
                actual.remove("box")
                expected.remove("box")
            }
            assertArrayEquals(Jcs.encode(expected), Jcs.encode(actual))
        }
        val hpke = VaultCrypto.hpkeSuite()
        val recipient = hpke.deserializePrivateKey(VaultCrypto.unb64u(fixture.getString("recipient_private")), request.recipient)
        val plaintext = hpke.setupBaseR(
            VaultCrypto.unb64u(box.getValue("enc")), recipient, "aether/v1/grant".toByteArray(),
        ).open(Jcs.encode(header), VaultCrypto.unb64u(box.getValue("ct")))
        assertArrayEquals(VaultWire.grantPlaintext(request.refs, keys), plaintext)
        assertThrows(Exception::class.java) {
            VaultCrypto.grantContext(ByteArray(32))
        }
    }
}
