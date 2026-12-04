package dev.aether.panel

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.Proxy
import java.net.URL
import java.nio.ByteBuffer
import javax.net.ssl.HttpsURLConnection
import org.json.JSONObject

/** Native calls use fixed paths on the paired HTTPS origin. */
internal class VaultApi(
    private val pairedOrigin: () -> String?,
    private val token: () -> String?,
    private val connect: (URL) -> HttpsURLConnection = {
        it.openConnection(Proxy.NO_PROXY) as HttpsURLConnection
    },
) {
    data class Reply(val code: Int, val body: JSONObject?) {
        fun leaseCallbackSettled(): Boolean = when (code) {
            204 -> true
            409 -> body?.optString("code") in setOf("conflict", "stale_generation")
            410 -> body?.optString("code") == "expired_request"
            else -> false
        }
    }

    internal class Call(val longPoll: Boolean = false, val backgroundWake: Boolean = false) {
        private val lock = Any()
        @Volatile private var cancelled = false
        private var connection: HttpsURLConnection? = null
        var followUpPoll = false

        fun attach(connection: HttpsURLConnection) = synchronized(lock) {
            check(!cancelled && this.connection == null)
            this.connection = connection
        }

        fun detach() = synchronized(lock) { connection = null }

        fun cancel() {
            val open = synchronized(lock) {
                cancelled = true
                connection
            }
            open?.disconnect()
        }

        fun live(): Boolean = !cancelled

        fun <T> whileLive(action: () -> T): T? = synchronized(lock) {
            if (cancelled) null else action()
        }
    }

    fun post(path: String, body: JSONObject, bearer: Boolean = false, call: Call? = null): Reply =
        send("POST", path, Jcs.encode(body), bearer, null, call)

    fun get(path: String, bearer: Boolean = false): Reply = send("GET", path, null, bearer, null)

    fun getAt(origin: String, path: String, call: Call? = null): Reply {
        require(path == "$PREFIX/status")
        return send("GET", path, null, false, origin, call)
    }

    fun postAt(origin: String, path: String, body: JSONObject, call: Call? = null): Reply {
        require(path in PRE_PAIR_POSTS)
        return send("POST", path, Jcs.encode(body), false, origin, call)
    }

    internal fun migrationRequest(origin: String, task: String, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/migration-request", Jcs.encode(mapOf("task" to task)), false, origin, call, live)

    internal fun migrationGrant(origin: String, bytes: ByteArray, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/migration-grant", bytes, false, origin, call, live)

    internal fun pending(call: Call, skip: String? = null, warm: Boolean = false, live: () -> Boolean): Reply =
        send("GET", "$PREFIX/pending", null, true, null, call, live, skipPending = skip,
            warmPending = warm)

    internal fun callback(path: String, body: ByteArray, call: Call, live: () -> Boolean): Reply {
        require(path == "$PREFIX/grant" || path == "$PREFIX/deny")
        return send("POST", path, body, true, null, call, live)
    }

    internal fun callbacks(bodies: List<ByteArray>, call: Call, live: () -> Boolean): Reply {
        val body = bodies.joinToString(",", "{\"callbacks\":[", "]}") { it.decodeToString() }
        return send("POST", "$PREFIX/lease-callbacks", body.encodeToByteArray(), true, null, call, live)
    }

    internal fun registerPush(body: ByteArray, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/push-registration", body, true, null, call, live)

    internal fun consent(body: ByteArray, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/panel-consent", body, false, null, call, live)

    internal fun control(body: ByteArray, session: String?, call: Call?, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/control", body, session != null, null, call, live, session)

    internal fun rotate(body: JSONObject, session: String, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/rotation", Jcs.encode(body), true, null, call, live, session)

    internal fun replaceRecoveryAuthority(body: JSONObject, session: String, call: Call, live: () -> Boolean): Reply =
        send("POST", "$PREFIX/recovery-authority", Jcs.encode(body), true, null, call, live, session)

    internal fun manifest(session: String, call: Call): Reply =
        send("GET", "$PREFIX/manifest", null, true, null, call, requestToken = session)

    private fun send(
        method: String,
        path: String,
        body: ByteArray?,
        bearer: Boolean,
        originOverride: String?,
        call: Call? = null,
        live: () -> Boolean = { true },
        requestToken: String? = null,
        skipPending: String? = null,
        warmPending: Boolean = false,
    ): Reply {
        fun requireLive() {
            if (call?.live() == false || !live()) throw IOException("The vault request ended.")
        }
        requireLive()
        val origin = originOverride ?: pairedOrigin() ?: throw IOException("This phone is not paired.")
        val connection = connect(url(origin, path))
        try {
            call?.attach(connection)
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = if (call?.backgroundWake == true) 5_000 else 10_000
            connection.readTimeout = when {
                call?.backgroundWake == true -> 5_000
                path == "$PREFIX/grant" || path == "$PREFIX/deny" || path == "$PREFIX/lease-callbacks" -> 5_000
                path == "$PREFIX/pending" && call?.longPoll == false -> 5_000
                else -> 35_000
            }
            connection.useCaches = false
            connection.setRequestProperty("Cache-Control", "no-store")
            connection.setRequestProperty("Accept", "application/json")
            if (path == "$PREFIX/pending") {
                connection.setRequestProperty("X-Aether-Lease-Batch", "1")
                if (call?.longPoll == false) {
                    connection.setRequestProperty("Prefer", if (warmPending) "wait=3" else "wait=0")
                }
            }
            if (skipPending != null) connection.setRequestProperty("X-Aether-Skip-Request", skipPending)
            if (bearer) {
                val value = requestToken ?: token() ?: throw IOException("The device session ended.")
                connection.setRequestProperty("Authorization", "Bearer $value")
                connection.setRequestProperty("Origin", origin)
            }
            requireLive()
            if (body != null) {
                connection.doOutput = true
                connection.setFixedLengthStreamingMode(body.size)
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use {
                    requireLive()
                    it.write(body)
                }
            }
            requireLive()
            val code = connection.responseCode
            require(code !in 300..399) { "The vault server redirected the request." }
            requireLive()
            if (code == 204) return Reply(code, null)
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            if (stream == null) return Reply(code, null)
            val parsed = stream.use {
                require(connection.contentType?.substringBefore(';')?.trim()?.equals("application/json", ignoreCase = true) == true)
                val output = ByteArrayOutputStream()
                val buffer = ByteArray(8192)
                while (true) {
                    val count = it.read(buffer)
                    if (count < 0) break
                    requireLive()
                    require(output.size() + count <= VaultWire.MAX_BYTES)
                    output.write(buffer, 0, count)
                }
                try {
                    val text = Charsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(output.toByteArray())).toString()
                    VaultWire.parse(text)
                } catch (_: Exception) {
                    throw IOException("The vault server returned invalid data.")
                }
            }
            requireLive()
            return Reply(code, parsed)
        } finally {
            call?.detach()
            connection.disconnect()
        }
    }

    internal companion object {
        private const val PREFIX = "/api/v1/vault"
        private val PRE_PAIR_POSTS = setOf("$PREFIX/pair", "$PREFIX/challenge", "$PREFIX/device-session", "$PREFIX/restore")
        private val PATHS = PRE_PAIR_POSTS + listOf(
            "$PREFIX/status", "$PREFIX/manifest", "$PREFIX/pending", "$PREFIX/grant", "$PREFIX/deny",
            "$PREFIX/lease-callbacks",
            "$PREFIX/migration-request", "$PREFIX/migration-grant",
            "$PREFIX/control", "$PREFIX/panel-consent", "$PREFIX/push-registration", "$PREFIX/rotation", "$PREFIX/recovery-authority",
        )

        fun url(origin: String, path: String): URL {
            require(ShellPolicy.normalizedOrigin(origin) == origin && path in PATHS)
            return URL(origin + path)
        }
    }
}
