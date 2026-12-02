package dev.aether.panel

import androidx.test.ext.junit.runners.AndroidJUnit4
import com.nimbusds.jose.jwk.Curve
import com.nimbusds.jose.jwk.ECKey
import java.security.KeyPairGenerator
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class VaultWirePlatformTest {
    @Test
    fun detachedEs256UsesThePlatformProvider() {
        val pair = KeyPairGenerator.getInstance("EC").apply {
            initialize(ECGenParameterSpec("secp256r1"))
        }.generateKeyPair()
        val point = ECKey.Builder(Curve.P_256, pair.public as ECPublicKey).build()
        val public = byteArrayOf(4) + point.x.decode() + point.y.decode()
        val kid = VaultCrypto.b64u(VaultCrypto.sha256(public))
        val payload = mapOf("v" to 1, "type" to "lease_request")
        val signed = VaultWire.sign(payload, public, pair.private)
        val envelope = VaultWire.parse(signed.toString(Charsets.UTF_8))
        assertEquals("lease_request", VaultWire.verify(envelope, public, kid).getString("type"))
        envelope.getJSONObject("body").put("type", "control")
        assertThrows(Exception::class.java) { VaultWire.verify(envelope, public, kid) }
    }
}
