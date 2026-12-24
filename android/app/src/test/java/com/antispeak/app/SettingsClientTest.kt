package com.antispeak.app

import com.antispeak.app.network.CompactionBounds
import com.antispeak.app.network.SettingsClient
import com.antispeak.app.ui.SettingsDisplayFormatter
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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
        assertNull(parsed.compaction)
        assertNull(parsed.usage)
    }

    @Test
    fun parsesCompactionAndUsageWithOfficialQuotaAndFormatsDisplay() {
        val raw = """
            {
              "gpuEnabled": true,
              "gpuAvailable": true,
              "whisperDevice": "cuda",
              "compaction": {
                "enabled": true,
                "turnThreshold": 25,
                "idleMinutes": 12.0,
                "targetRatio": 0.5,
                "recentTurnsToKeep": 8,
                "sessionTurns": 15,
                "bufferedTurns": 12,
                "turnsSinceCompaction": 10,
                "contextFullnessPercent": 40,
                "activeContextChars": 1600,
                "activeContextTokensEst": 400,
                "charsSavedTotal": 1200,
                "tokensSavedEst": 300,
                "compactionCount": 1,
                "rolloverPending": true,
                "hasSummary": true,
                "summaryChars": 420,
                "lastCompactionReason": "manual",
                "lastCompressionRatio": 0.48,
                "projectBusy": false,
                "projectBusyReason": "idle",
                "bounds": {
                  "turnThreshold": {"min": 6, "max": 200},
                  "idleMinutes": {"min": 1.0, "max": 120.0},
                  "targetRatio": {"min": 0.25, "max": 0.8}
                }
              },
              "usage": {
                "sessionTurns": 15,
                "userTurns": 8,
                "assistantTurns": 7,
                "bufferedTurns": 12,
                "turnsSinceCompaction": 10,
                "turnThreshold": 25,
                "contextFullnessPercent": 40,
                "activeContextChars": 1600,
                "activeContextTokensEst": 400,
                "sessionCharsTotal": 4800,
                "sessionTokensEst": 1200,
                "charsSavedByCompaction": 1200,
                "tokensSavedByCompactionEst": 300,
                "compactionCount": 1,
                "rolloverCount": 0,
                "quota": {
                  "available": true,
                  "source": "agy_cli",
                  "reason": null,
                  "summary": "5h Window: 82% · Weekly: 64%",
                  "lowestRemainingPercent": 64,
                  "buckets": [
                    {"id": "5h", "label": "5h Window", "remainingPercent": 82, "resetTime": "2026-12-24T08:00:00Z"},
                    {"id": "7d", "label": "Weekly", "remainingPercent": 64, "resetTime": null}
                  ]
                }
              }
            }
        """.trimIndent()

        val parsed = SettingsClient.parseRuntimeSettings(raw)
        val compact = parsed.compaction
        val usage = parsed.usage
        assertNotNull(compact)
        assertNotNull(usage)
        assertEquals(40, compact!!.contextFullnessPercent)
        assertEquals(420, compact.summaryChars)
        assertEquals(6, compact.bounds.minTurns)
        assertTrue(usage!!.quota!!.available)
        assertEquals(64, usage.quota!!.lowestRemainingPercent)
        assertEquals(2, usage.quota!!.buckets.size)

        val summary = SettingsDisplayFormatter.formatCompactionSummary(compact)
        assertTrue(summary.contains("10 / 25"))
        assertTrue(summary.contains("40% full"))
        val detail = SettingsDisplayFormatter.formatCompactionDetail(compact)
        assertTrue(detail.contains("420 chars"))
        assertTrue(detail.contains("48%"))
        assertTrue(detail.contains("Rollover staged"))

        assertTrue(SettingsDisplayFormatter.formatUsageTurnsAndContext(usage).contains("~400 tok"))
        assertTrue(SettingsDisplayFormatter.formatUsageTotalsAndSavings(usage).contains("~300 tok"))
        assertTrue(SettingsDisplayFormatter.formatQuotaSummary(usage.quota).contains("5h Window: 82%"))
    }

    @Test
    fun parsesCompactionRunOutcomesAndClampsUserDrafts() {
        val compactedRaw = """
            {
              "compacted": true,
              "reason": "manual",
              "compressionRatio": 0.49,
              "charsBefore": 2000,
              "charsAfter": 980,
              "turnsSummarized": 6,
              "recentTurnsKept": 8
            }
        """.trimIndent()
        val compacted = SettingsClient.parseCompactionRunOutcome(compactedRaw)
        assertTrue(compacted.compacted)
        assertEquals(6, compacted.turnsSummarized)
        assertTrue(SettingsDisplayFormatter.formatCompactionRunMessage(compacted).contains("49%"))

        val busyRaw = """{"compacted": false, "reason": "suppressed:active_subagent"}"""
        val busy = SettingsClient.parseCompactionRunOutcome(busyRaw)
        assertFalse(busy.compacted)
        assertTrue(SettingsDisplayFormatter.formatCompactionRunMessage(busy).contains("active_subagent"))

        val draft = SettingsDisplayFormatter.parseCompactionDraft(
            turnsText = "500",
            idleText = "0.2",
            targetPctText = "10",
            bounds = CompactionBounds(),
        )
        assertEquals(200, draft.turnThreshold)
        assertEquals(1.0, draft.idleMinutes, 0.001)
        assertEquals(0.25, draft.targetRatio, 0.001)
    }
}
