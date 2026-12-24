package com.antispeak.app.network

import android.os.Build
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.security.PinnedTlsFactory
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/** Result returned from a pairing attempt against POST /api/v1/pair. */
sealed class PairResult {
    data class Success(val config: PairedConfig) : PairResult()
    data class Failure(val reason: String) : PairResult()
}

/** Exchanges a 6-digit pairing code over HTTPS for a persistent bearer token. */
object PairingClient {
    private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

    /** Submit pairing code to the AntiSpeak LAN server and return pinned credentials. */
    suspend fun pair(
        host: String,
        port: Int,
        code: String,
        expectedFingerprint: String?,
    ): PairResult = withContext(Dispatchers.IO) {
        val client = PinnedTlsFactory.createClient(expectedFingerprint)
        val payload = JSONObject()
            .put("code", code.trim())
            .put("deviceName", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
            .toString()
        val request = Request.Builder()
            .url("https://$host:$port/api/v1/pair")
            .post(payload.toRequestBody(JSON_MEDIA_TYPE))
            .build()

        runCatching {
            client.newCall(request).execute().use { response ->
                val raw = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    val codeLabel = if (response.code == 429) "Rate limited — wait a minute" else "Invalid or expired code"
                    return@withContext PairResult.Failure("$codeLabel (HTTP ${response.code})")
                }
                val json = JSONObject(raw)
                val token = json.optString("token")
                val fingerprint = json.optString("tlsFingerprint")
                if (token.isBlank() || fingerprint.isBlank()) {
                    return@withContext PairResult.Failure("Server returned incomplete pairing payload")
                }
                PairResult.Success(
                    PairedConfig(
                        host = host.trim(),
                        port = port,
                        token = token,
                        tlsFingerprint = PinnedTlsFactory.normalizeFingerprint(fingerprint),
                    ),
                )
            }
        }.getOrElse { exc ->
            PairResult.Failure(exc.message ?: "Unable to reach server")
        }
    }
}
