package dev.aether.panel

import org.json.JSONArray
import org.json.JSONObject

/**
 * RFC 8785 canonical JSON for the small closed shapes the protocol signs:
 * objects with string keys, strings, integers, booleans, null and arrays.
 * Keys sort by UTF-16 code unit; strings use the minimal JSON escapes.
 */
object Jcs {
    fun encode(value: Any?): ByteArray = encodeTo(value, StringBuilder()).toString().toByteArray(Charsets.UTF_8)

    private fun encodeTo(value: Any?, out: StringBuilder): StringBuilder =
        when (value) {
            null -> out.append("null")
            is Boolean -> out.append(if (value) "true" else "false")
            is Int -> out.append(value)
            is Long -> out.append(value)
            is String -> string(value, out)
            JSONObject.NULL -> out.append("null")
            is JSONObject -> objectValue(value.keys().asSequence().associateWith(value::get), out)
            is JSONArray -> listValue(List(value.length(), value::get), out)
            is Map<*, *> -> objectValue(value, out)
            is List<*> -> listValue(value, out)
            else -> throw IllegalArgumentException("unsupported canonical value")
        }

    private fun objectValue(value: Map<*, *>, out: StringBuilder): StringBuilder {
        val keys = value.keys.map { it as? String ?: throw IllegalArgumentException("key is not a string") }.sorted()
        out.append('{')
        keys.forEachIndexed { index, key ->
            if (index > 0) out.append(',')
            string(key, out)
            out.append(':')
            encodeTo(value[key], out)
        }
        return out.append('}')
    }

    private fun listValue(value: List<*>, out: StringBuilder): StringBuilder {
        out.append('[')
        value.forEachIndexed { index, item ->
            if (index > 0) out.append(',')
            encodeTo(item, out)
        }
        return out.append(']')
    }

    private fun string(value: String, out: StringBuilder): StringBuilder {
        out.append('"')
        for (char in value) {
            when (char) {
                '"' -> out.append("\\\"")
                '\\' -> out.append("\\\\")
                '\b' -> out.append("\\b")
                '\u000C' -> out.append("\\f")
                '\n' -> out.append("\\n")
                '\r' -> out.append("\\r")
                '\t' -> out.append("\\t")
                else ->
                    if (char.code < 0x20) {
                        out.append("\\u").append(String.format(java.util.Locale.ROOT, "%04x", char.code))
                    } else {
                        out.append(char)
                    }
            }
        }
        return out.append('"')
    }
}