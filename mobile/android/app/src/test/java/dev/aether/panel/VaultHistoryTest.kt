package dev.aether.panel

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Test

class VaultHistoryTest {
    @Test
    fun retentionKeepsStableCursorAcrossTrimAndReopen() {
        val history = VaultHistory(null, 2)
        for (label in listOf("one", "two", "three")) history.append(JSONObject().put("label", label))
        val reopened = VaultHistory(history.encode(), 2)
        assertEquals(3L, reopened.cursor)
        assertEquals("two", reopened.page(0).getJSONObject(0).getString("label"))
        assertEquals("three", reopened.page(2).getJSONObject(0).getString("label"))
        assertEquals(0, reopened.page(3).length())
    }

    @Test
    fun acknowledgesOnlyTheNewestControlAndPreservesPreviousReceipts() {
        val history = VaultHistory(null, 4)
        history.append(JSONObject().put("op", "enable").put("sequence", history.cursor + 1))
        history.latest().put("receipt", JSONObject().put("epoch", 2))
        history.append(JSONObject().put("op", "lock").put("sequence", history.cursor + 1))
        history.latest().put("receipt", JSONObject().put("epoch", 3))
        val reopened = VaultHistory(history.encode(), 4)
        val entries = reopened.page(0)
        assertEquals(1L, entries.getJSONObject(0).getLong("sequence"))
        assertEquals(2L, entries.getJSONObject(0).getJSONObject("receipt").getLong("epoch"))
        assertEquals(2L, entries.getJSONObject(1).getLong("sequence"))
        assertEquals(3L, entries.getJSONObject(1).getJSONObject("receipt").getLong("epoch"))
    }
}
