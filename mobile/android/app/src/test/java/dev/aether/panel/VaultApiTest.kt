package dev.aether.panel

import java.io.ByteArrayOutputStream
import java.io.OutputStream
import java.net.URL
import java.security.cert.Certificate
import javax.net.ssl.HttpsURLConnection
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class VaultApiTest {
    @Test
    fun retiredExecutionPathsCannotConnect() {
        val origin = "https://vault.example.test"
        for (path in listOf("pending", "grant", "deny", "lease-callbacks", "migration-request", "migration-grant")) {
            assertThrows(Exception::class.java) { VaultApi.url(origin, "/api/v1/vault/$path") }
        }
    }

    @Test
    fun pairedUrlKeepsTheFullHttpsOriginAndRejectsCallerDestinations() {
        val pinned = "https://vault.example.test:8443"
        assertEquals("$pinned/api/v1/vault/delegate/status", VaultApi.url(pinned, "/api/v1/vault/delegate/status").toString())
        for (path in listOf(
            "https://other.test", "//other.test/api/v1/vault/delegate/status",
            "/api/v1/vault/delegate/status?secret=1", "/api/v1/vault/delegate/status#x",
            "/api/v1/vault/../vault/pending",
        )) {
            assertThrows(Exception::class.java) { VaultApi.url(pinned, path) }
        }
        for (origin in listOf("http://vault.example.test", "https://vault.example.test@other.test", "$pinned/")) {
            assertThrows(Exception::class.java) { VaultApi.url(origin, "/api/v1/vault/delegate/status") }
        }
    }

    @Test
    fun redirectDoesNotStartAnotherConnectionOrForwardCredentials() {
        val origin = "https://vault.example.test:8443"
        var connections = 0
        val first = FakeHttps(URL(origin), 307)
        val api = VaultApi({ origin }, { "device-token" }) {
            assertEquals("$origin/api/v1/vault/delegate/status", it.toString())
            connections++
            first
        }
        assertThrows(Exception::class.java) { api.get("/api/v1/vault/delegate/status", bearer = true) }
        assertEquals(1, connections)
        assertFalse(first.instanceFollowRedirects)
        assertFalse(first.useCaches)
        assertEquals("Bearer device-token", first.getRequestProperty("Authorization"))
        assertEquals(origin, first.getRequestProperty("Origin"))
        assertTrue(first.disconnected)
    }

    @Test
    fun revokedCallCannotWriteAResponseBodyAfterConnecting() {
        val origin = "https://vault.example.test"
        val call = VaultApi.Call()
        val connection = FakeHttps(URL(origin), 204) { call.cancel() }
        val api = VaultApi({ origin }, { "device-token" }) { connection }
        assertThrows(Exception::class.java) {
            api.provision(origin, VaultCrypto.b64u(ByteArray(16)), "encrypted".toByteArray(), call) { true }
        }
        assertEquals(0, connection.output.size())
        assertTrue(connection.disconnected)
    }


    @Test
    fun signedConsentCannotBeWrittenAfterItsEpochIsLocked() {
        val origin = "https://vault.example.test"
        var epoch = 7L
        val connection = FakeHttps(URL(origin), 204) { epoch++ }
        val api = VaultApi({ origin }, { null }) { connection }
        assertThrows(Exception::class.java) {
            api.consent("signed-consent".toByteArray(), VaultApi.Call()) { epoch == 7L }
        }
        assertEquals(0, connection.output.size())
    }

    @Test
    fun interruptedPairingCannotSendAnEnrollmentBody() {
        val origin = "https://vault.example.test"
        val call = VaultApi.Call()
        val connection = FakeHttps(URL(origin), 204) { call.cancel() }
        val api = VaultApi({ null }, { null }) { connection }
        assertThrows(Exception::class.java) {
            api.postAt(origin, "/api/v1/vault/pair", JSONObject().put("manifest", "synthetic"), call)
        }
        assertEquals(0, connection.output.size())
    }

    @Test
    fun cancelledCallCannotFinishDeviceSessionRenewal() {
        val origin = "https://vault.example.test"
        val call = VaultApi.Call()
        val connection = FakeHttps(URL(origin), 204) { call.cancel() }
        val api = VaultApi({ origin }, { null }) { connection }
        assertThrows(Exception::class.java) {
            api.post("/api/v1/vault/device-session", JSONObject(), call = call)
        }
        assertEquals(0, connection.output.size())
        assertTrue(connection.disconnected)
    }

    private class FakeHttps(url: URL, private val code: Int, private val onOutput: () -> Unit = {}) :
        HttpsURLConnection(url) {
        val output = ByteArrayOutputStream()
        var disconnected = false
        override fun getCipherSuite() = "synthetic"
        override fun getLocalCertificates(): Array<Certificate>? = null
        override fun getServerCertificates(): Array<Certificate>? = null
        override fun usingProxy() = false
        override fun connect() = Unit
        override fun disconnect() { disconnected = true }
        override fun getResponseCode() = code
        override fun getOutputStream(): OutputStream = output.also { onOutput() }
    }
}
