package com.antispeak.app.network

import com.antispeak.app.security.PairedConfig
import com.antispeak.app.security.PinnedTlsFactory
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/** Server-reported Whisper GPU acceleration state. */
data class ServerRuntimeSettings(
    val gpuEnabled: Boolean,
    val gpuAvailable: Boolean,
    val whisperDevice: String,
)

/** Result returned by GET/POST /api/v1/settings calls over pinned TLS. */
sealed class SettingsResult {
    data class Success(val settings: ServerRuntimeSettings) : SettingsResult()
    data class Failure(val reason: String) : SettingsResult()
}

/** Reads and updates runtime settings (GPU acceleration toggle) on the paired desktop server. */
object SettingsClient {
    private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

    /** Fetch current GPU acceleration state from GET /api/v1/settings. */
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

    private fun execute(config: PairedConfig, request: Request): SettingsResult {
        val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
        return runCatching {
            client.newCall(request).execute().use { response ->
                val raw = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    return@use SettingsResult.Failure("HTTP ${response.code}")
                }
                val json = JSONObject(raw)
                SettingsResult.Success(
                    ServerRuntimeSettings(
                        gpuEnabled = json.optBoolean("gpuEnabled", true),
                        gpuAvailable = json.optBoolean("gpuAvailable", false),
                        whisperDevice = json.optString("whisperDevice", "unloaded"),
                    ),
                )
            }
        }.getOrElse { exc ->
            SettingsResult.Failure(exc.message ?: "Unable to reach server")
        }
    }
}
