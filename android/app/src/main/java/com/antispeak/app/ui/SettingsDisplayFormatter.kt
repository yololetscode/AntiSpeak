package com.antispeak.app.ui

import com.antispeak.app.network.AntigravityQuotaState
import com.antispeak.app.network.CompactionBounds
import com.antispeak.app.network.CompactionRunOutcome
import com.antispeak.app.network.CompactionState
import com.antispeak.app.network.SessionUsageState
import java.util.Locale
import kotlin.math.roundToInt

/** Validated and clamped compaction form values ready to submit to the server. */
data class CompactionDraft(
    val turnThreshold: Int,
    val idleMinutes: Double,
    val targetRatio: Double,
)

/** Pure formatting and validation helpers for Compaction, Usage, and Input Mode cards. */
object SettingsDisplayFormatter {
    private const val DEFAULT_TURNS = 25
    private const val DEFAULT_IDLE_MINUTES = 12.0
    private const val DEFAULT_TARGET_PERCENT = 50

    /** Parse and clamp user-entered compaction settings against server-reported bounds. */
    fun parseCompactionDraft(
        turnsText: String,
        idleText: String,
        targetPctText: String,
        bounds: CompactionBounds = CompactionBounds(),
    ): CompactionDraft {
        val rawTurns = turnsText.trim().toIntOrNull() ?: DEFAULT_TURNS
        val clampedTurns = rawTurns.coerceIn(bounds.minTurns, bounds.maxTurns)

        val rawIdle = idleText.trim().toDoubleOrNull() ?: DEFAULT_IDLE_MINUTES
        val clampedIdle = (rawIdle.coerceIn(bounds.minIdleMinutes, bounds.maxIdleMinutes) * 10.0)
            .roundToInt() / 10.0

        val minPct = (bounds.minTargetRatio * 100.0).roundToInt()
        val maxPct = (bounds.maxTargetRatio * 100.0).roundToInt()
        val rawPct = targetPctText.trim().toDoubleOrNull()?.roundToInt() ?: DEFAULT_TARGET_PERCENT
        val clampedPct = rawPct.coerceIn(minPct, maxPct)
        val clampedRatio = clampedPct / 100.0

        return CompactionDraft(
            turnThreshold = clampedTurns,
            idleMinutes = clampedIdle,
            targetRatio = clampedRatio,
        )
    }

    /** Format idle minutes concisely without trailing .0 when whole. */
    fun formatIdleMinutesInput(minutes: Double): String {
        val rounded = (minutes * 10.0).roundToInt() / 10.0
        val whole = rounded.toInt()
        if (rounded == whole.toDouble()) return whole.toString()
        return String.format(Locale.US, "%.1f", rounded)
    }

    /** Format target ratio (0.25..0.80) as an integer percent string (e.g., "50"). */
    fun formatTargetPercentInput(ratio: Double): String = (ratio * 100.0).roundToInt().toString()

    /** Build the primary live turn count and fullness line for the Auto-Compaction card. */
    fun formatCompactionSummary(state: CompactionState): String {
        return "Turns: ${state.turnsSinceCompaction} / ${state.turnThreshold} " +
            "(${state.contextFullnessPercent}% full) · Buffered: ${state.bufferedTurns} · " +
            "Runs: ${state.compactionCount}"
    }

    /** Build the secondary running-summary, compression ratio, and guard status line. */
    fun formatCompactionDetail(state: CompactionState): String {
        val parts = mutableListOf<String>()
        if (state.hasSummary) {
            parts.add("Summary: ${formatCount(state.summaryChars)} chars")
        } else {
            parts.add("No summary yet")
        }
        val ratio = state.lastCompressionRatio
        if (ratio != null && state.compactionCount > 0) {
            val pct = (ratio * 100.0).roundToInt()
            val reasonTag = state.lastCompactionReason ?: "auto"
            parts.add("Last: $pct% ($reasonTag)")
        } else {
            val targetPct = (state.targetRatio * 100.0).roundToInt()
            parts.add("Target: $targetPct%")
        }
        if (state.rolloverPending) parts.add("Rollover staged")
        if (state.projectBusy) parts.add("Guard: busy (${state.projectBusyReason})")
        return parts.joinToString(" · ")
    }

    /** Build human-friendly feedback after tapping the manual "Compact Now" button. */
    fun formatCompactionRunMessage(outcome: CompactionRunOutcome): String {
        if (outcome.compacted) {
            val pct = (outcome.compressionRatio * 100.0).roundToInt()
            return "Compacted ${outcome.turnsSummarized} turns ($pct% size, " +
                "${outcome.recentTurnsKept} kept verbatim)."
        }
        if (outcome.reason == "too_few_turns") {
            return "Not enough buffered turns yet to compact."
        }
        if (outcome.reason.startsWith("suppressed:")) {
            val guard = outcome.reason.removePrefix("suppressed:")
            return "Skipped compaction while active ($guard)."
        }
        return "Compaction skipped (${outcome.reason})."
    }

    /** Build the live voice session turn count and active context footprint readout. */
    fun formatUsageTurnsAndContext(usage: SessionUsageState): String {
        return "Voice turns: ${usage.sessionTurns} (${usage.userTurns} you · ${usage.assistantTurns} AI) · " +
            "Active: ~${formatCount(usage.activeContextTokensEst)} tok (${formatCount(usage.activeContextChars)} chars)"
    }

    /** Build cumulative session token estimate and compaction savings readout. */
    fun formatUsageTotalsAndSavings(usage: SessionUsageState): String {
        val savedNote = if (usage.tokensSavedByCompactionEst > 0) {
            "Saved: ~${formatCount(usage.tokensSavedByCompactionEst)} tok (${formatCount(usage.charsSavedByCompaction)} chars)"
        } else {
            "Saved: 0 tok yet"
        }
        return "Session total: ~${formatCount(usage.sessionTokensEst)} tok " +
            "(${formatCount(usage.sessionCharsTotal)} chars) · $savedNote"
    }

    /** Build the Antigravity quota line from official CLI telemetry or an explicit fallback. */
    fun formatQuotaSummary(quota: AntigravityQuotaState?): String {
        if (quota == null) {
            return "Antigravity quota: waiting for server telemetry."
        }
        if (!quota.available) {
            val reason = quota.reason ?: "Official CLI quota unavailable."
            return "Antigravity quota: $reason"
        }
        val detail = quota.summary ?: quota.buckets
            .take(3)
            .joinToString(" · ") { "${it.label}: ${it.remainingPercent}%" }
        return if (detail.isNotEmpty()) "Antigravity quota: $detail" else "Antigravity quota: available"
    }

    /** Format integer counts cleanly with thousands separators (e.g., 1,240). */
    fun formatCount(value: Int): String = String.format(Locale.US, "%,d", value.coerceAtLeast(0))
}
