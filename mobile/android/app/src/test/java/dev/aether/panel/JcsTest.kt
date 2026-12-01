package dev.aether.panel

import java.nio.file.Files
import java.nio.file.Path
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class JcsTest {
    @Test
    fun matches_the_shared_canonical_fixture() {
        val path: Path =
            Path.of(System.getProperty("aether.vectors.dir") ?: error("vectors dir is not set"))
                .resolve("jcs.json")
        val cases = JSONObject(String(Files.readAllBytes(path), Charsets.UTF_8)).getJSONArray("cases")
        for (index in 0 until cases.length()) {
            val case = cases.getJSONObject(index)
            val canonical = case.getString("canonical")
            val encoded = String(Jcs.encode(convert(case.get("value"))), Charsets.UTF_8)
            assertEquals("case $index", canonical, encoded)
        }
    }

    @Test
    fun sorts_keys_and_escapes_controls() {
        val encoded = String(Jcs.encode(mapOf("b" to 2, "a" to "x\ny")), Charsets.UTF_8)
        assertEquals("{\"a\":\"x\\ny\",\"b\":2}", encoded)
    }

    @Test
    fun refuses_values_it_cannot_canonicalize() {
        try {
            Jcs.encode(mapOf("a" to 1.5))
            throw AssertionError("expected a rejection")
        } catch (_: IllegalArgumentException) {
            assertTrue(true)
        }
    }

    private fun convert(value: Any?): Any? =
        when {
            value === JSONObject.NULL -> null
            else -> when (value) {
                is JSONObject ->
                    value.keys().asSequence().associateWith { convert(value.get(it)) }
                is JSONArray -> (0 until value.length()).map { convert(value.get(it)) }
                is Int, is Long, is Boolean, is String -> value
                else -> throw IllegalArgumentException("unexpected fixture value")
            }
        }
}