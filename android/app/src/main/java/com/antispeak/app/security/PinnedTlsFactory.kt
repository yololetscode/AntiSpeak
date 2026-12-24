package com.antispeak.app.security

import okhttp3.OkHttpClient
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager

/** Builds OkHttpClients that pin the AntiSpeak server's exact SHA-256 certificate fingerprint. */
object PinnedTlsFactory {
    private const val CONNECT_TIMEOUT_SECONDS = 8L
    private const val READ_TIMEOUT_SECONDS = 0L

    /** Compute uppercase colon-separated SHA-256 fingerprint of an X.509 certificate. */
    fun sha256Fingerprint(cert: X509Certificate): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(cert.encoded)
        return digest.joinToString(":") { "%02X".format(it) }
    }

    /** Normalize a user-supplied fingerprint for reliable equality comparison. */
    fun normalizeFingerprint(raw: String): String =
        raw.trim().uppercase().replace(" ", "")

    /** Build an OkHttpClient trusting only the exact pinned leaf cert (or tofu during initial pairing). */
    fun createClient(expectedFingerprint: String?): OkHttpClient {
        val normalizedExpected = expectedFingerprint
            ?.let(::normalizeFingerprint)
            ?.takeIf { it.isNotEmpty() }

        val trustManager = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) = Unit

            override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
                val leaf = chain.firstOrNull()
                    ?: throw CertificateException("Server presented an empty certificate chain")
                if (normalizedExpected == null) return
                val actual = sha256Fingerprint(leaf)
                if (!actual.equals(normalizedExpected, ignoreCase = true)) {
                    throw CertificateException("TLS fingerprint mismatch")
                }
            }

            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }

        val sslContext = SSLContext.getInstance("TLS")
        sslContext.init(null, arrayOf(trustManager), SecureRandom())

        return OkHttpClient.Builder()
            .sslSocketFactory(sslContext.socketFactory, trustManager)
            // LAN servers are accessed by raw IP with a pinned leaf certificate.
            .hostnameVerifier { _, _ -> true }
            .connectTimeout(CONNECT_TIMEOUT_SECONDS, TimeUnit.SECONDS)
            .readTimeout(READ_TIMEOUT_SECONDS, TimeUnit.SECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
    }
}
