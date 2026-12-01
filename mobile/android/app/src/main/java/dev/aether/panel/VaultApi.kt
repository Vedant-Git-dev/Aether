package dev.aether.panel

import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import org.json.JSONObject

/** The one network boundary: a pinned origin, fixed paths, no redirects. */
class VaultApi(private val store: ShellStore, private val token: () -> String?) {
    data class Reply(val code: Int, val body: JSONObject?)

    fun post(path: String, body: JSONObject, bearer: Boolean = false): Reply =
        send("POST", path, body, bearer, null)

    fun get(path: String, bearer: Boolean = false): Reply = send("GET", path, null, bearer, null)

    /** Pre-pairing calls name the origin explicitly; nothing is stored yet. */
    fun getAt(origin: String, path: String): Reply = send("GET", path, null, false, origin)

    fun postAt(origin: String, path: String, body: JSONObject): Reply =
        send("POST", path, body, false, origin)

    private fun send(
        method: String,
        path: String,
        body: JSONObject?,
        bearer: Boolean,
        originOverride: String?,
    ): Reply {
        val origin = originOverride ?: store.origin ?: throw IOException("this phone is not paired")
        val connection = URL("$origin$path").openConnection() as HttpURLConnection
        try {
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 10_000
            connection.readTimeout = 15_000
            connection.useCaches = false
            connection.setRequestProperty("Accept", "application/json")
            if (bearer) {
                val value = token() ?: throw IOException("the device session ended")
                connection.setRequestProperty("Authorization", "Bearer $value")
            }
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            val parsed = if (text.isBlank()) null else runCatching { JSONObject(text) }.getOrNull()
            return Reply(code, parsed)
        } finally {
            connection.disconnect()
        }
    }
}