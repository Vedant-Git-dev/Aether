package dev.aether.panel

import org.json.JSONArray
import org.json.JSONObject

internal class VaultHistory(encoded: String?, private val limit: Int) {
    private val entries = ArrayDeque<JSONObject>()
    var cursor: Long = 0
        private set

    init {
        if (encoded != null) {
            val previous = if (encoded.startsWith("[")) null else JSONObject(encoded)
            val items = previous?.getJSONArray("entries") ?: JSONArray(encoded)
            for (index in maxOf(0, items.length() - limit) until items.length()) {
                entries.addLast(items.getJSONObject(index))
            }
            cursor = previous?.getLong("cursor") ?: items.length().toLong()
            require(cursor >= items.length())
        }
    }

    fun append(entry: JSONObject) {
        if (entries.size == limit) entries.removeFirst()
        entries.addLast(entry)
        cursor++
    }

    fun latest(): JSONObject = entries.last()

    fun page(after: Long): JSONArray {
        val start = (after - (cursor - entries.size)).coerceIn(0, entries.size.toLong()).toInt()
        return JSONArray(entries.drop(start))
    }

    fun encode(): String = JSONObject().put("cursor", cursor).put("entries", page(0)).toString()
}
