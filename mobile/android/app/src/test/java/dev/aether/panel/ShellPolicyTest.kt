package dev.aether.panel

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ShellPolicyTest {
    private val code: String =
        ShellPolicy.encodeBase64Url(ByteArray(32) { it.toByte() })

    @Test
    fun the_policy_denies_everything_unless_named() {
        val policy = ShellPolicy.csp("https://vault.example.test")
        assertTrue(policy.contains("default-src 'none'"))
        assertTrue(policy.contains("script-src 'self'"))
        assertTrue(policy.contains("object-src 'none'"))
        assertTrue(policy.contains("frame-ancestors 'none'"))
        assertTrue(policy.contains("connect-src 'self' https://vault.example.test wss://vault.example.test"))
        assertFalse(policy.contains("unsafe-eval"))
        assertFalse(policy.contains("connect-src *"))
    }

    @Test
    fun the_policy_is_attached_before_any_app_script() {
        val html = "<html><head><script src=\"/assets/x.js\"></script></head></html>"
        val out = ShellPolicy.indexWithPolicy(html, null)
        assertTrue(out.indexOf("Content-Security-Policy") < out.indexOf("<script"))
    }

    @Test
    fun only_the_packaged_document_loads() {
        assertTrue(ShellPolicy.isPanelDocument(ShellPolicy.INDEX))
        assertTrue(ShellPolicy.isPanelDocument(ShellPolicy.INDEX + "#/apps"))
        assertFalse(ShellPolicy.isPanelDocument("https://appassets.androidplatform.net/assets/index-abc.js"))
        assertFalse(ShellPolicy.isPanelDocument("https://appassets.androidplatform.net/assets/../../etc"))
        assertFalse(ShellPolicy.isPanelDocument("https://evil.example/assets/index.html"))
        assertFalse(ShellPolicy.isPanelDocument("http://appassets.androidplatform.net/assets/index.html"))
        assertFalse(ShellPolicy.isPanelDocument(null))
    }

    @Test
    fun only_the_pinned_api_destinations_are_reachable() {
        val origin = "https://vault.example.test:8443"
        assertTrue(ShellPolicy.isApiUrl("https://vault.example.test:8443/api/events", origin))
        assertTrue(ShellPolicy.isApiUrl("https://vault.example.test:8443/v1/models", origin))
        assertTrue(ShellPolicy.isApiUrl("https://vault.example.test:8443/ws", origin))
        assertFalse(ShellPolicy.isApiUrl("https://vault.example.test/api/events", origin))
        assertFalse(ShellPolicy.isApiUrl("https://evil.example:8443/api/events", origin))
        assertFalse(ShellPolicy.isApiUrl("https://vault.example.test:8443/steal", origin))
        assertFalse(ShellPolicy.isApiUrl("http://vault.example.test:8443/api/events", origin))
        assertFalse(ShellPolicy.isApiUrl("https://vault.example.test:8443/api/events", null))
    }

    @Test
    fun the_origin_accepts_only_a_bare_https_authority() {
        assertEquals("https://vault.example.test", ShellPolicy.normalizedOrigin("https://vault.example.test"))
        assertEquals("https://vault.example.test:8443", ShellPolicy.normalizedOrigin("https://vault.example.test:8443"))
        assertNull(ShellPolicy.normalizedOrigin("http://vault.example.test"))
        assertNull(ShellPolicy.normalizedOrigin("https://vault.example.test/path"))
        assertNull(ShellPolicy.normalizedOrigin("https://user@vault.example.test"))
        assertNull(ShellPolicy.normalizedOrigin("https://vault.example.test?x=1"))
    }

    @Test
    fun a_sign_in_code_is_32_canonical_bytes() {
        assertTrue(ShellPolicy.validIntentCode(code))
        assertFalse(ShellPolicy.validIntentCode(code + "A"))
        assertFalse(ShellPolicy.validIntentCode(code.dropLast(1) + "="))
        assertFalse(ShellPolicy.validIntentCode(""))
        assertEquals(
            ShellPolicy.encodeBase64Url(ShellPolicy.decodeBase64Url(code).copyOfRange(0, 16)),
            ShellPolicy.intentFromCode(code),
        )
    }
}