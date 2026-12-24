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

/** Server-reported Whisper GPU acceleration and Antigravity model configuration. */
data class ServerRuntimeSettings(
    val gpuEnabled: Boolean,
    val gpuAvailable: Boolean,
    val whisperDevice: String,
    val antigravity: AntigravityModelSettings? = null,
)

/** Result returned by GET/POST /api/v1/settings calls over pinned TLS. */
sealed class SettingsResult {
    data class Success(val settings: ServerRuntimeSettings) : SettingsResult()
    data class Failure(val reason: String) : SettingsResult()
}

/** Reads and updates runtime settings (GPU toggle and Antigravity models) on the server. */
object SettingsClient {
    private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

    /** Fetch current runtime settings from GET /api/v1/settings. */
    suspend fun fetch(config: PairedConfig): SettingsResult = withContext(Dispatchers.IO) {
        val request = Request.Builder()
            .url("https://${config.host}:${config.port}/api/v1/settings")
            .header("Authorization", "Bearer ${config.token}")
            .get()
            .build()
        execute(config, request)
    }

    /** Toggle GPU acceleration on or off via POST /api/v1/settings. */
    suspend fun setGpuAcceleration(
        config: PairedConfig,
        enabled: Boolean,
    ): SettingsResult = withContext(Dispatchers.IO) {
        val body = JSONObject().put("gpuAcceleration", enabled).toString()
        val request = Request.Builder()
            .url("https://${config.host}:${config.port}/api/v1/settings")
            .header("Authorization", "Bearer ${config.token}")
            .post(body.toRequestBody(JSON_MEDIA_TYPE))
            .build()
        execute(config, request)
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
        val request = Request.Builder()
            .url("https://${config.host}:${config.port}/api/v1/settings")
            .header("Authorization", "Bearer ${config.token}")
            .post(body.toRequestBody(JSON_MEDIA_TYPE))
            .build()
        execute(config, request)
    }

    /** Parse GET/POST /api/v1/settings JSON payload into typed ServerRuntimeSettings. */
    fun parseRuntimeSettings(raw: String): ServerRuntimeSettings {
        val json = JSONObject(raw)
        val agJson = json.optJSONObject("antigravity")
        return ServerRuntimeSettings(
            gpuEnabled = json.optBoolean("gpuEnabled", true),
            gpuAvailable = json.optBoolean("gpuAvailable", false),
            whisperDevice = json.optString("whisperDevice", "unloaded"),
            antigravity = agJson?.let(::parseAntigravitySettings),
        )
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
            val effortsArr = obj.optJSONArray("efforts")
            val efforts = mutableListOf<String>()
            if (effortsArr != null) {
                for (j in 0 until effortsArr.length()) {
                    val eff = effortsArr.optString(j).trim()
                    if (eff.isNotEmpty()) efforts.add(eff)
                }
            }
            items.add(
                AntigravityModelOption(
                    id = obj.optString("id"),
                    label = obj.optString("label"),
                    description = obj.optString("description"),
                    efforts = efforts,
                    defaultEffort = obj.optString("defaultEffort", ""),
                ),
            )
        }
        return items
    }

    private fun execute(config: PairedConfig, request: Request): SettingsResult {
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
}
