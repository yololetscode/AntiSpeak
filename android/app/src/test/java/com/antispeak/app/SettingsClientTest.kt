package com.antispeak.app

import com.antispeak.app.network.SettingsClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SettingsClientTest {
    @Test
    fun parsesRuntimeSettingsWithAntigravityCatalog() {
        val raw = """
            {
              "gpuEnabled": true,
              "gpuAvailable": true,
              "whisperDevice": "cuda",
              "antigravity": {
                "talkModel": "gemini-helium",
                "talkEffort": "low",
                "talkLabel": "Gemini Helium (Low)",
                "codingModel": "orchestrator-neon",
                "codingEffort": "",
                "codingLabel": "Orchestrator (Neon)",
                "effortLabels": {"low": "Low", "high": "High"},
                "talkCatalog": [
                  {
                    "id": "gemini-helium",
                    "label": "Gemini Helium",
                    "description": "Fast model",
                    "efforts": ["low", "high"],
                    "defaultEffort": "medium"
                  }
                ],
                "codingCatalog": [
                  {
                    "id": "orchestrator-neon",
                    "label": "Orchestrator (Neon)",
                    "description": "Neon planner",
                    "efforts": [],
                    "defaultEffort": ""
                  }
                ]
              }
            }
        """.trimIndent()

        val parsed = SettingsClient.parseRuntimeSettings(raw)
        assertTrue(parsed.gpuEnabled)
        assertEquals("cuda", parsed.whisperDevice)
        val ag = parsed.antigravity
        assertNotNull(ag)
        assertEquals("gemini-helium", ag?.talkModel)
        assertEquals("low", ag?.talkEffort)
        assertEquals("orchestrator-neon", ag?.codingModel)
        assertEquals(listOf("low", "high"), ag?.talkCatalog?.first()?.efforts)
        assertTrue(ag?.codingCatalog?.first()?.efforts?.isEmpty() == true)
    }

    @Test
    fun parsesLegacySettingsPayloadWithoutAntigravityBlock() {
        val raw = """{"gpuEnabled": false, "gpuAvailable": false, "whisperDevice": "cpu"}"""
        val parsed = SettingsClient.parseRuntimeSettings(raw)
        assertEquals("cpu", parsed.whisperDevice)
        assertNull(parsed.antigravity)
    }
}
