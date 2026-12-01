package dev.aether.panel

import java.net.URI
import java.util.Base64

/**
 * The packaged shell's fixed rules: the one loadable document, the exact API
 * destinations, the policy served before any app script, and the stored
 * credential shape. Pure Kotlin so the JVM tests pin it without a device.
 */
object ShellPolicy {
    const val HOST = "appassets.androidplatform.net"
    const val INDEX = "https://appassets.androidplatform.net/assets/index.html"
    private const val CODE_CHARS = 43
    private val CODE = Regex("^[A-Za-z0-9_-]{$CODE_CHARS}$")

    fun csp(apiOrigin: String?): String {
        val connect = buildList {
            add("'self'")
            if (!apiOrigin.isNullOrBlank()) {
                add(apiOrigin)
                // The chat socket is the same authority over WSS.
                add(apiOrigin.replaceFirst("https://", "wss://"))
            }
        }.joinToString(" ")
        return listOf(
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:",
            "font-src 'self'",
            "media-src 'self' blob:",
            "connect-src $connect",
            "form-action 'none'",
            "base-uri 'none'",
            "object-src 'none'",
            "frame-src 'none'",
            "frame-ancestors 'none'",
        ).joinToString("; ")
    }

    /** The index document with the policy attached before any app script. */
    fun indexWithPolicy(html: String, apiOrigin: String?): String {
        val meta = "<meta http-equiv=\"Content-Security-Policy\" content=\"${csp(apiOrigin)}\">"
        val head = html.indexOf("<head>")
        return if (head >= 0) {
            html.substring(0, head + 6) + meta + html.substring(head + 6)
        } else {
            meta + html
        }
    }

    /** The packaged document and its hash routes — nothing else loads. */
    fun isPanelDocument(url: String?): Boolean =
        url != null && (url == INDEX || url.startsWith("$INDEX#"))

    fun isHttps(url: String?): Boolean = url != null && url.startsWith("https://")

    /**
     * The exact pinned API destination: same scheme, host and port, and one
     * of the three paths the panel actually calls.
     */
    fun isApiUrl(url: String, origin: String?): Boolean {
        if (origin.isNullOrBlank()) return false
        val base = runCatching { URI(origin) }.getOrNull() ?: return false
        val target = runCatching { URI(url) }.getOrNull() ?: return false
        if (target.scheme != "https" || target.host != base.host || target.port != base.port) {
            return false
        }
        val path = target.rawPath ?: return false
        return path.startsWith("/api/") || path == "/v1/models" || path == "/ws"
    }

    fun normalizedOrigin(value: String?): String? {
        if (value.isNullOrBlank()) return null
        return try {
            val uri = URI(value.trim())
            val host = uri.host ?: return null
            if (uri.scheme != "https" || uri.rawPath?.isNotEmpty() == true || uri.rawQuery != null ||
                uri.rawFragment != null || uri.userInfo != null || uri.port == 0
            ) {
                return null
            }
            if (uri.port == -1 || uri.port == 443) "https://$host" else "https://$host:${uri.port}"
        } catch (_: Exception) {
            null
        }
    }

    /** 32 bytes in canonical unpadded base64url, as shown by the panel. */
    fun validIntentCode(code: String?): Boolean {
        if (code == null || !CODE.matches(code)) return false
        return try {
            val raw = decodeBase64Url(code)
            raw.size == 32 && encodeBase64Url(raw) == code
        } catch (_: Exception) {
            false
        }
    }

    fun intentFromCode(code: String): String = encodeBase64Url(decodeBase64Url(code).copyOfRange(0, 16))

    fun isSignerFingerprint(value: String?): Boolean {
        if (value == null) return false
        return try {
            decodeBase64Url(value.trim()).size == 32
        } catch (_: Exception) {
            false
        }
    }

    fun decodeBase64Url(value: String): ByteArray = Base64.getUrlDecoder().decode(value)

    fun encodeBase64Url(raw: ByteArray): String =
        Base64.getUrlEncoder().withoutPadding().encodeToString(raw)
}