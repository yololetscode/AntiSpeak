package com.antispeak.app.network

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import com.antispeak.app.model.ApkUpdateInfo
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.security.PinnedTlsFactory
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest

/** Downloads, verifies, and prepares LAN OTA AntiSpeak APK updates over pinned TLS. */
object ApkUpdateClient {
    private const val UPDATE_DIR_NAME = "updates"
    private const val UPDATE_FILE_NAME = "AntiSpeak.apk"
    private const val BUFFER_BYTES = 16384

    /** Fetch metadata for the latest APK available on the paired LAN server. */
    suspend fun fetchInfo(config: PairedConfig): Result<ApkUpdateInfo?> =
        withContext(Dispatchers.IO) {
            runCatching {
                val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
                val request = Request.Builder()
                    .url("https://${config.host}:${config.port}/api/v1/apk/info")
                    .header("Authorization", "Bearer ${config.token}")
                    .get()
                    .build()
                client.newCall(request).execute().use { response ->
                    if (!response.isSuccessful) {
                        error("HTTP ${response.code}")
                    }
                    val raw = response.body?.string().orEmpty()
                    val json = JSONObject(raw)
                    if (!json.optBoolean("available", false)) {
                        return@use null
                    }
                    ProtocolMessage.parseApkUpdateInfo(json)
                }
            }
        }

    /** Stream GET /api/v1/apk/download into app cache and verify its SHA-256 digest. */
    suspend fun downloadAndVerify(
        context: Context,
        config: PairedConfig,
        expectedSha256: String,
    ): Result<File> = withContext(Dispatchers.IO) {
        val targetDir = File(context.cacheDir, UPDATE_DIR_NAME)
        targetDir.mkdirs()
        val targetFile = File(targetDir, UPDATE_FILE_NAME)
        val tempFile = File(targetDir, "$UPDATE_FILE_NAME.tmp")
        runCatching {
            val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
            val request = Request.Builder()
                .url("https://${config.host}:${config.port}/api/v1/apk/download")
                .header("Authorization", "Bearer ${config.token}")
                .get()
                .build()
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    error("HTTP ${response.code}")
                }
                val body = response.body ?: error("Empty download body")
                val digest = MessageDigest.getInstance("SHA-256")
                val buffer = ByteArray(BUFFER_BYTES)
                body.byteStream().use { input ->
                    FileOutputStream(tempFile).use { output ->
                        while (true) {
                            val read = input.read(buffer)
                            if (read <= 0) break
                            digest.update(buffer, 0, read)
                            output.write(buffer, 0, read)
                        }
                    }
                }
                val actualHash = digest.digest().joinToString("") { "%02x".format(it) }
                if (!actualHash.equals(expectedSha256.trim(), ignoreCase = true)) {
                    tempFile.delete()
                    error("SHA-256 verification failed")
                }
                if (targetFile.exists()) targetFile.delete()
                if (!tempFile.renameTo(targetFile)) {
                    tempFile.copyTo(targetFile, overwrite = true)
                    tempFile.delete()
                }
                targetFile
            }
        }.onFailure {
            tempFile.delete()
            targetFile.delete()
        }
    }

    /** Return the currently installed AntiSpeak versionCode. */
    @Suppress("DEPRECATION")
    fun currentVersionCode(context: Context): Int {
        val info = context.packageManager.getPackageInfo(context.packageName, 0)
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            info.longVersionCode.toInt()
        } else {
            info.versionCode
        }
    }

    /** Return true when Android allows this app to launch APK package installs. */
    fun hasInstallPermission(context: Context): Boolean =
        context.packageManager.canRequestPackageInstalls()

    /** Build an installer intent backed by FileProvider for the verified APK file. */
    fun buildInstallIntent(context: Context, apkFile: File): Intent {
        val uri = FileProvider.getUriForFile(
            context,
            "${context.packageName}.fileprovider",
            apkFile,
        )
        return Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
    }

    /** Build the system settings intent to grant "Install unknown apps" permission. */
    fun buildUnknownSourcesIntent(context: Context): Intent =
        Intent(
            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
            Uri.parse("package:${context.packageName}"),
        ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
}
