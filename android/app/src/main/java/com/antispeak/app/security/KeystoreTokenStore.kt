package com.antispeak.app.security

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Saved pairing configuration returned after authenticating with the LAN server. */
data class PairedConfig(
    val host: String,
    val port: Int,
    val token: String,
    val tlsFingerprint: String,
)

/** Encrypts pairing secrets with Android Keystore AES/GCM before storing in SharedPreferences. */
class KeystoreTokenStore(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    companion object {
        private const val PREFS_NAME = "antispeak_secure_prefs"
        private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
        private const val KEY_ALIAS = "antispeak_master_aes_key"
        private const val CIPHER_MODE = "AES/GCM/NoPadding"
        private const val GCM_TAG_BITS = 128

        private const val KEY_HOST = "host"
        private const val KEY_PORT = "port"
        private const val KEY_TOKEN_ENC = "token_enc"
        private const val KEY_FP_ENC = "fp_enc"
        private const val KEY_OVERLAY_X = "overlay_x"
        private const val KEY_OVERLAY_Y = "overlay_y"
        private const val KEY_PUSH_TO_TALK = "push_to_talk_enabled"
    }

    private fun getOrCreateKey(): SecretKey {
        val keyStore = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = keyStore.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    private fun encrypt(plaintext: String): String {
        val cipher = Cipher.getInstance(CIPHER_MODE)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        val ciphertext = cipher.doFinal(plaintext.toByteArray(Charsets.UTF_8))
        val ivB64 = Base64.encodeToString(iv, Base64.NO_WRAP)
        val ctB64 = Base64.encodeToString(ciphertext, Base64.NO_WRAP)
        return "$ivB64:$ctB64"
    }

    private fun decrypt(encoded: String?): String? {
        if (encoded.isNullOrBlank()) return null
        val parts = encoded.split(":", limit = 2)
        if (parts.size != 2) return null
        return runCatching {
            val iv = Base64.decode(parts[0], Base64.NO_WRAP)
            val ciphertext = Base64.decode(parts[1], Base64.NO_WRAP)
            val cipher = Cipher.getInstance(CIPHER_MODE)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), GCMParameterSpec(GCM_TAG_BITS, iv))
            String(cipher.doFinal(ciphertext), Charsets.UTF_8)
        }.getOrNull()
    }

    /** Persist the paired LAN endpoint, bearer token, and pinned TLS fingerprint. */
    fun savePairing(config: PairedConfig) {
        prefs.edit()
            .putString(KEY_HOST, config.host)
            .putInt(KEY_PORT, config.port)
            .putString(KEY_TOKEN_ENC, encrypt(config.token))
            .putString(KEY_FP_ENC, encrypt(config.tlsFingerprint))
            .apply()
    }

    /** Load the decrypted pairing configuration, or null if unpaired/corrupted. */
    fun loadPairing(): PairedConfig? {
        val host = prefs.getString(KEY_HOST, null)?.takeIf { it.isNotBlank() } ?: return null
        val port = prefs.getInt(KEY_PORT, 8765)
        val token = decrypt(prefs.getString(KEY_TOKEN_ENC, null)) ?: return null
        val fp = decrypt(prefs.getString(KEY_FP_ENC, null)) ?: return null
        return PairedConfig(host = host, port = port, token = token, tlsFingerprint = fp)
    }

    /** Clear all saved pairing credentials. */
    fun clearPairing() {
        prefs.edit()
            .remove(KEY_HOST)
            .remove(KEY_PORT)
            .remove(KEY_TOKEN_ENC)
            .remove(KEY_FP_ENC)
            .apply()
    }

    /** Save the last dragged overlay coordinates. */
    fun saveOverlayPosition(x: Int, y: Int) {
        prefs.edit().putInt(KEY_OVERLAY_X, x).putInt(KEY_OVERLAY_Y, y).apply()
    }

    /** Return saved overlay coordinates or null if never moved. */
    fun loadOverlayPosition(): Pair<Int, Int>? {
        if (!prefs.contains(KEY_OVERLAY_X) || !prefs.contains(KEY_OVERLAY_Y)) return null
        return prefs.getInt(KEY_OVERLAY_X, 0) to prefs.getInt(KEY_OVERLAY_Y, 0)
    }

    /** Persist whether Push-to-Talk mode is enabled (defaults to false / Always-Listening). */
    fun savePushToTalkEnabled(enabled: Boolean) {
        prefs.edit().putBoolean(KEY_PUSH_TO_TALK, enabled).apply()
    }

    /** Return true when Push-to-Talk mode is enabled; Always-Listening is the default. */
    fun isPushToTalkEnabled(): Boolean = prefs.getBoolean(KEY_PUSH_TO_TALK, false)

    /** Listen for live Push-to-Talk preference toggles while the overlay service is running. */
    fun registerPushToTalkListener(
        onChanged: (Boolean) -> Unit,
    ): SharedPreferences.OnSharedPreferenceChangeListener {
        val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (key == KEY_PUSH_TO_TALK) {
                onChanged(isPushToTalkEnabled())
            }
        }
        prefs.registerOnSharedPreferenceChangeListener(listener)
        return listener
    }

    /** Unregister a previously registered SharedPreferences change listener. */
    fun unregisterListener(listener: SharedPreferences.OnSharedPreferenceChangeListener) {
        prefs.unregisterOnSharedPreferenceChangeListener(listener)
    }
}
