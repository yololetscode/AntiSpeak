package com.antispeak.app.network

import com.antispeak.app.security.PairedConfig
import com.antispeak.app.security.PinnedTlsFactory
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject

/** One selectable Antigravity model family or tier returned by the desktop server. */
data class AntigravityModelOption(
    val id: String,
    val label: String,
    val description: String,
    val efforts: List<String>,
    val defaultEffort: String,
)

/** Active Antigravity talk/coding model choices and full option catalogs. */
data class AntigravityModelSettings(
    val talkModel: String,
    val talkEffort: String,
    val talkLabel: String,
    val codingModel: String,
    val codingEffort: String,
    val codingLabel: String,
    val effortLabels: Map<String, String>,
    val talkCatalog: List<AntigravityModelOption>,
    val codingCatalog: List<AntigravityModelOption>,
)

/** Valid numeric bounds reported by the server for voice auto-compaction controls. */
data class CompactionBounds(
    val minTurns: Int = DEFAULT_MIN_TURNS,
    val maxTurns: Int = DEFAULT_MAX_TURNS,
    val minIdleMinutes: Double = DEFAULT_MIN_IDLE_MINUTES,
    val maxIdleMinutes: Double = DEFAULT_MAX_IDLE_MINUTES,
    val minTargetRatio: Double = DEFAULT_MIN_TARGET_RATIO,
    val maxTargetRatio: Double = DEFAULT_MAX_TARGET_RATIO,
) {
    companion object {
        const val DEFAULT_MIN_TURNS: Int = 6
        const val DEFAULT_MAX_TURNS: Int = 200
        const val DEFAULT_MIN_IDLE_MINUTES: Double = 1.0
        const val DEFAULT_MAX_IDLE_MINUTES: Double = 120.0
        const val DEFAULT_MIN_TARGET_RATIO: Double = 0.25
        const val DEFAULT_MAX_TARGET_RATIO: Double = 0.80
    }
}

/** Server-reported voice auto-compaction settings and live telemetry. */
data class CompactionState(
    val enabled: Boolean,
    val turnThreshold: Int,
    val idleMinutes: Double,
    val targetRatio: Double,
    val recentTurnsToKeep: Int,
    val sessionTurns: Int,
    val bufferedTurns: Int,
    val turnsSinceCompaction: Int,
    val contextFullnessPercent: Int,
    val activeContextChars: Int,
    val activeContextTokensEst: Int,
    val charsSavedTotal: Int,
    val tokensSavedEst: Int,
    val compactionCount: Int,
    val rolloverPending: Boolean,
    val hasSummary: Boolean,
    val summaryChars: Int,
    val lastCompactionReason: String?,
    val lastCompressionRatio: Double?,
    val projectBusy: Boolean,
    val projectBusyReason: String,
    val bounds: CompactionBounds = CompactionBounds(),
)

/** One official Antigravity CLI quota pool entry when `agy usage --json` is available. */
data class QuotaBucket(
    val id: String,
    val label: String,
    val remainingPercent: Int,
    val resetTime: String?,
)

/** Official Antigravity quota probe summary returned by the desktop server. */
data class AntigravityQuotaState(
    val available: Boolean,
    val source: String,
    val reason: String?,
    val summary: String?,
    val lowestRemainingPercent: Int?,
    val buckets: List<QuotaBucket>,
)

/** Live voice session token/character metrics combined with optional Antigravity quota. */
data class SessionUsageState(
    val sessionTurns: Int,
    val userTurns: Int,
    val assistantTurns: Int,
    val bufferedTurns: Int,
    val turnsSinceCompaction: Int,
    val turnThreshold: Int,
    val contextFullnessPercent: Int,
    val activeContextChars: Int,
    val activeContextTokensEst: Int,
    val sessionCharsTotal: Int,
    val sessionTokensEst: Int,
    val charsSavedByCompaction: Int,
    val tokensSavedByCompactionEst: Int,
    val compactionCount: Int,
    val rolloverCount: Int,
    val quota: AntigravityQuotaState? = null,
)

/** Outcome payload returned by POST /api/v1/compaction/run over pinned LAN TLS. */
data class CompactionRunOutcome(
    val compacted: Boolean,
    val reason: String,
    val compressionRatio: Double,
    val charsBefore: Int,
    val charsAfter: Int,
    val turnsSummarized: Int,
    val recentTurnsKept: Int,
    val compaction: CompactionState? = null,
    val usage: SessionUsageState? = null,
)

/** Server-reported GPU, Antigravity models, auto-compaction, and session usage state. */
data class ServerRuntimeSettings(
    val gpuEnabled: Boolean,
    val gpuAvailable: Boolean,
    val whisperDevice: String,
    val antigravity: AntigravityModelSettings? = null,
    val compaction: CompactionState? = null,
    val usage: SessionUsageState? = null,
)

/** Result returned by GET/POST /api/v1/settings calls over pinned TLS. */
sealed class SettingsResult {
    data class Success(val settings: ServerRuntimeSettings) : SettingsResult()
    data class Failure(val reason: String) : SettingsResult()
}

/** Result returned by POST /api/v1/compaction/run over pinned TLS. */
sealed class CompactionRunResult {
    data class Success(val outcome: CompactionRunOutcome) : CompactionRunResult()
    data class Failure(val reason: String) : CompactionRunResult()
}

/** Result returned by GET /api/v1/usage over pinned TLS. */
sealed class UsageResult {
    data class Success(val usage: SessionUsageState) : UsageResult()
    data class Failure(val reason: String) : UsageResult()
}

/** Reads and updates runtime settings, compaction, and usage over pinned LAN TLS. */
object SettingsClient {
    private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()
    private const val DEFAULT_TURN_THRESHOLD = 25
    private const val DEFAULT_IDLE_MINUTES = 12.0
    private const val DEFAULT_TARGET_RATIO = 0.50
    private const val DEFAULT_RECENT_TURNS = 8

    /** Fetch current runtime settings, compaction, and usage from GET /api/v1/settings. */
    suspend fun fetch(config: PairedConfig): SettingsResult = withContext(Dispatchers.IO) {
        val request = buildAuthedRequest(config, "/api/v1/settings").get().build()
        executeSettings(config, request)
    }

    /** Toggle GPU acceleration on or off via POST /api/v1/settings. */
    suspend fun setGpuAcceleration(
        config: PairedConfig,
        enabled: Boolean,
    ): SettingsResult = withContext(Dispatchers.IO) {
        val body = JSONObject().put("gpuAcceleration", enabled).toString()
        val request = buildAuthedRequest(config, "/api/v1/settings")
            .post(body.toRequestBody(JSON_MEDIA_TYPE))
            .build()
        executeSettings(config, request)
    }

    /** Save Antigravity talk model/effort and coding delegation model via POST /api/v1/settings. */
    suspend fun setAntigravityModels(
        config: PairedConfig,
        talkModel: String,
        talkEffort: String,
        codingModel: String,
        codingEffort: String,
    ): SettingsResult = withContext(Dispatchers.IO) {
        val body = JSONObject()
            .put("talkModel", talkModel)
            .put("talkEffort", talkEffort)
            .put("codingModel", codingModel)
            .put("codingEffort", codingEffort)
            .toString()
        val request = buildAuthedRequest(config, "/api/v1/settings")
            .post(body.toRequestBody(JSON_MEDIA_TYPE))
            .build()
        executeSettings(config, request)
    }

    /** Save voice auto-compaction settings via POST /api/v1/settings. */
    suspend fun setCompactionSettings(
        config: PairedConfig,
        enabled: Boolean,
        turnThreshold: Int,
        idleMinutes: Double,
        targetRatio: Double,
    ): SettingsResult = withContext(Dispatchers.IO) {
        val body = JSONObject()
            .put("autoCompactEnabled", enabled)
            .put("autoCompactTurnThreshold", turnThreshold)
            .put("autoCompactIdleMinutes", idleMinutes)
            .put("autoCompactTargetRatio", targetRatio)
            .toString()
        val request = buildAuthedRequest(config, "/api/v1/settings")
            .post(body.toRequestBody(JSON_MEDIA_TYPE))
            .build()
        executeSettings(config, request)
    }

    /** Trigger a manual guarded compaction run via POST /api/v1/compaction/run. */
    suspend fun runCompactionNow(config: PairedConfig): CompactionRunResult = withContext(Dispatchers.IO) {
        val request = buildAuthedRequest(config, "/api/v1/compaction/run")
            .post("{}".toRequestBody(JSON_MEDIA_TYPE))
            .build()
        val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
        runCatching {
            client.newCall(request).execute().use { response ->
                val raw = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    return@use CompactionRunResult.Failure("HTTP ${response.code}")
                }
                CompactionRunResult.Success(parseCompactionRunOutcome(raw))
            }
        }.getOrElse { exc ->
            CompactionRunResult.Failure(exc.message ?: "Unable to reach server")
        }
    }

    /** Fetch fresh session usage and optional official quota from GET /api/v1/usage. */
    suspend fun fetchUsage(
        config: PairedConfig,
        refresh: Boolean = true,
    ): UsageResult = withContext(Dispatchers.IO) {
        val suffix = if (refresh) "?refresh=true" else ""
        val request = buildAuthedRequest(config, "/api/v1/usage$suffix").get().build()
        val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
        runCatching {
            client.newCall(request).execute().use { response ->
                val raw = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    return@use UsageResult.Failure("HTTP ${response.code}")
                }
                UsageResult.Success(parseSessionUsage(JSONObject(raw)))
            }
        }.getOrElse { exc ->
            UsageResult.Failure(exc.message ?: "Unable to reach server")
        }
    }

    /** Parse GET/POST /api/v1/settings JSON payload into typed ServerRuntimeSettings. */
    fun parseRuntimeSettings(raw: String): ServerRuntimeSettings {
        val json = JSONObject(raw)
        return ServerRuntimeSettings(
            gpuEnabled = json.optBoolean("gpuEnabled", true),
            gpuAvailable = json.optBoolean("gpuAvailable", false),
            whisperDevice = json.optString("whisperDevice", "unloaded"),
            antigravity = json.optJSONObject("antigravity")?.let(::parseAntigravitySettings),
            compaction = json.optJSONObject("compaction")?.let(::parseCompactionState),
            usage = json.optJSONObject("usage")?.let(::parseSessionUsage),
        )
    }

    /** Parse POST /api/v1/compaction/run JSON response into a CompactionRunOutcome. */
    fun parseCompactionRunOutcome(raw: String): CompactionRunOutcome {
        val json = JSONObject(raw)
        return CompactionRunOutcome(
            compacted = json.optBoolean("compacted", false),
            reason = json.optString("reason", "unknown"),
            compressionRatio = json.optDouble("compressionRatio", 1.0),
            charsBefore = json.optInt("charsBefore", 0),
            charsAfter = json.optInt("charsAfter", 0),
            turnsSummarized = json.optInt("turnsSummarized", 0),
            recentTurnsKept = json.optInt("recentTurnsKept", 0),
            compaction = json.optJSONObject("compaction")?.let(::parseCompactionState),
            usage = json.optJSONObject("usage")?.let(::parseSessionUsage),
        )
    }

    /** Parse a compaction telemetry JSON object into a typed CompactionState. */
    fun parseCompactionState(json: JSONObject): CompactionState {
        val turnThreshold = json.optInt("turnThreshold", DEFAULT_TURN_THRESHOLD).coerceAtLeast(1)
        val turnsSince = json.optInt("turnsSinceCompaction", 0).coerceAtLeast(0)
        val computedFullness = ((turnsSince.toDouble() / turnThreshold) * 100.0).toInt().coerceIn(0, 100)
        return CompactionState(
            enabled = json.optBoolean("enabled", true),
            turnThreshold = turnThreshold,
            idleMinutes = json.optDouble("idleMinutes", DEFAULT_IDLE_MINUTES),
            targetRatio = json.optDouble("targetRatio", DEFAULT_TARGET_RATIO),
            recentTurnsToKeep = json.optInt("recentTurnsToKeep", DEFAULT_RECENT_TURNS),
            sessionTurns = json.optInt("sessionTurns", turnsSince),
            bufferedTurns = json.optInt("bufferedTurns", 0),
            turnsSinceCompaction = turnsSince,
            contextFullnessPercent = json.optInt("contextFullnessPercent", computedFullness).coerceIn(0, 100),
            activeContextChars = json.optInt("activeContextChars", 0),
            activeContextTokensEst = json.optInt("activeContextTokensEst", 0),
            charsSavedTotal = json.optInt("charsSavedTotal", 0),
            tokensSavedEst = json.optInt("tokensSavedEst", 0),
            compactionCount = json.optInt("compactionCount", 0),
            rolloverPending = json.optBoolean("rolloverPending", false),
            hasSummary = json.optBoolean("hasSummary", false),
            summaryChars = json.optInt("summaryChars", 0),
            lastCompactionReason = json.optNullableString("lastCompactionReason"),
            lastCompressionRatio = json.optNullableDouble("lastCompressionRatio"),
            projectBusy = json.optBoolean("projectBusy", false),
            projectBusyReason = json.optString("projectBusyReason", "idle"),
            bounds = parseCompactionBounds(json.optJSONObject("bounds")),
        )
    }

    /** Parse a usage telemetry JSON object into a typed SessionUsageState. */
    fun parseSessionUsage(json: JSONObject): SessionUsageState {
        val turnThreshold = json.optInt("turnThreshold", DEFAULT_TURN_THRESHOLD).coerceAtLeast(1)
        val turnsSince = json.optInt("turnsSinceCompaction", 0).coerceAtLeast(0)
        val computedFullness = ((turnsSince.toDouble() / turnThreshold) * 100.0).toInt().coerceIn(0, 100)
        return SessionUsageState(
            sessionTurns = json.optInt("sessionTurns", 0),
            userTurns = json.optInt("userTurns", 0),
            assistantTurns = json.optInt("assistantTurns", 0),
            bufferedTurns = json.optInt("bufferedTurns", 0),
            turnsSinceCompaction = turnsSince,
            turnThreshold = turnThreshold,
            contextFullnessPercent = json.optInt("contextFullnessPercent", computedFullness).coerceIn(0, 100),
            activeContextChars = json.optInt("activeContextChars", 0),
            activeContextTokensEst = json.optInt("activeContextTokensEst", 0),
            sessionCharsTotal = json.optInt("sessionCharsTotal", 0),
            sessionTokensEst = json.optInt("sessionTokensEst", 0),
            charsSavedByCompaction = json.optInt("charsSavedByCompaction", 0),
            tokensSavedByCompactionEst = json.optInt("tokensSavedByCompactionEst", 0),
            compactionCount = json.optInt("compactionCount", 0),
            rolloverCount = json.optInt("rolloverCount", 0),
            quota = json.optJSONObject("quota")?.let(::parseQuotaState),
        )
    }

    private fun parseCompactionBounds(obj: JSONObject?): CompactionBounds {
        if (obj == null) return CompactionBounds()
        val turnsObj = obj.optJSONObject("turnThreshold")
        val idleObj = obj.optJSONObject("idleMinutes")
        val ratioObj = obj.optJSONObject("targetRatio")
        return CompactionBounds(
            minTurns = turnsObj?.optInt("min", CompactionBounds.DEFAULT_MIN_TURNS)
                ?: CompactionBounds.DEFAULT_MIN_TURNS,
            maxTurns = turnsObj?.optInt("max", CompactionBounds.DEFAULT_MAX_TURNS)
                ?: CompactionBounds.DEFAULT_MAX_TURNS,
            minIdleMinutes = idleObj?.optDouble("min", CompactionBounds.DEFAULT_MIN_IDLE_MINUTES)
                ?: CompactionBounds.DEFAULT_MIN_IDLE_MINUTES,
            maxIdleMinutes = idleObj?.optDouble("max", CompactionBounds.DEFAULT_MAX_IDLE_MINUTES)
                ?: CompactionBounds.DEFAULT_MAX_IDLE_MINUTES,
            minTargetRatio = ratioObj?.optDouble("min", CompactionBounds.DEFAULT_MIN_TARGET_RATIO)
                ?: CompactionBounds.DEFAULT_MIN_TARGET_RATIO,
            maxTargetRatio = ratioObj?.optDouble("max", CompactionBounds.DEFAULT_MAX_TARGET_RATIO)
                ?: CompactionBounds.DEFAULT_MAX_TARGET_RATIO,
        )
    }

    private fun parseQuotaState(json: JSONObject): AntigravityQuotaState {
        val buckets = parseQuotaBuckets(json.optJSONArray("buckets"))
        val lowest = if (json.has("lowestRemainingPercent") && !json.isNull("lowestRemainingPercent")) {
            json.optInt("lowestRemainingPercent")
        } else {
            null
        }
        return AntigravityQuotaState(
            available = json.optBoolean("available", false),
            source = json.optString("source", "unavailable"),
            reason = json.optNullableString("reason"),
            summary = json.optNullableString("summary"),
            lowestRemainingPercent = lowest,
            buckets = buckets,
        )
    }

    private fun parseQuotaBuckets(array: JSONArray?): List<QuotaBucket> {
        if (array == null) return emptyList()
        val items = mutableListOf<QuotaBucket>()
        for (i in 0 until array.length()) {
            val obj = array.optJSONObject(i) ?: continue
            val label = obj.optString("label", obj.optString("id", "Pool")).trim()
            if (label.isEmpty()) continue
            items.add(
                QuotaBucket(
                    id = obj.optString("id", label),
                    label = label,
                    remainingPercent = obj.optInt("remainingPercent", 0).coerceIn(0, 100),
                    resetTime = obj.optNullableString("resetTime"),
                ),
            )
        }
        return items
    }

    private fun parseAntigravitySettings(json: JSONObject): AntigravityModelSettings {
        val labelsObj = json.optJSONObject("effortLabels")
        val effortLabels = mutableMapOf<String, String>()
        if (labelsObj != null) {
            val keys = labelsObj.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                effortLabels[key] = labelsObj.optString(key, key)
            }
        }
        return AntigravityModelSettings(
            talkModel = json.optString("talkModel", "default"),
            talkEffort = json.optString("talkEffort", ""),
            talkLabel = json.optString("talkLabel", "Conversation Default"),
            codingModel = json.optString("codingModel", "default"),
            codingEffort = json.optString("codingEffort", ""),
            codingLabel = json.optString("codingLabel", "Auto (Talk Model Decides)"),
            effortLabels = effortLabels,
            talkCatalog = parseCatalog(json.optJSONArray("talkCatalog")),
            codingCatalog = parseCatalog(json.optJSONArray("codingCatalog")),
        )
    }

    private fun parseCatalog(array: JSONArray?): List<AntigravityModelOption> {
        if (array == null) return emptyList()
        val items = mutableListOf<AntigravityModelOption>()
        for (i in 0 until array.length()) {
            val obj = array.optJSONObject(i) ?: continue
            items.add(
                AntigravityModelOption(
                    id = obj.optString("id"),
                    label = obj.optString("label"),
                    description = obj.optString("description"),
                    efforts = parseStringArray(obj.optJSONArray("efforts")),
                    defaultEffort = obj.optString("defaultEffort", ""),
                ),
            )
        }
        return items
    }

    private fun parseStringArray(array: JSONArray?): List<String> {
        if (array == null) return emptyList()
        val values = mutableListOf<String>()
        for (i in 0 until array.length()) {
            val item = array.optString(i).trim()
            if (item.isNotEmpty()) values.add(item)
        }
        return values
    }

    private fun buildAuthedRequest(config: PairedConfig, path: String): Request.Builder {
        return Request.Builder()
            .url("https://${config.host}:${config.port}$path")
            .header("Authorization", "Bearer ${config.token}")
    }

    private fun executeSettings(config: PairedConfig, request: Request): SettingsResult {
        val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
        return runCatching {
            client.newCall(request).execute().use { response ->
                val raw = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    return@use SettingsResult.Failure("HTTP ${response.code}")
                }
                SettingsResult.Success(parseRuntimeSettings(raw))
            }
        }.getOrElse { exc ->
            SettingsResult.Failure(exc.message ?: "Unable to reach server")
        }
    }

    private fun JSONObject.optNullableString(key: String): String? {
        if (!has(key) || isNull(key)) return null
        return optString(key, "").trim().ifEmpty { null }
    }

    private fun JSONObject.optNullableDouble(key: String): Double? {
        if (!has(key) || isNull(key)) return null
        val parsed = optDouble(key, Double.NaN)
        return if (parsed.isNaN()) null else parsed
    }
}
