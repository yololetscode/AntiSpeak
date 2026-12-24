package com.antispeak.app.network

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build

/** Discovers the AntiSpeak LAN server automatically via mDNS (_antispeak._tcp.). */
class LanDiscovery(
    context: Context,
    private val onFound: (host: String, port: Int) -> Unit,
) {
    private val nsdManager = context.getSystemService(Context.NSD_SERVICE) as? NsdManager
    private var listener: NsdManager.DiscoveryListener? = null
    private var active = false

    companion object {
        private const val SERVICE_TYPE = "_antispeak._tcp."
    }

    /** Begin listening for AntiSpeak mDNS broadcasts on the local Wi-Fi network. */
    fun start() {
        val manager = nsdManager ?: return
        if (active) return
        active = true
        val discoveryListener = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(serviceType: String?, errorCode: Int) {
                active = false
            }

            override fun onStopDiscoveryFailed(serviceType: String?, errorCode: Int) = Unit
            override fun onDiscoveryStarted(serviceType: String?) = Unit
            override fun onDiscoveryStopped(serviceType: String?) = Unit
            override fun onServiceLost(serviceInfo: NsdServiceInfo?) = Unit

            override fun onServiceFound(serviceInfo: NsdServiceInfo?) {
                if (serviceInfo == null) return
                resolveService(serviceInfo)
            }
        }
        listener = discoveryListener
        runCatching {
            manager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, discoveryListener)
        }.onFailure { active = false }
    }

    @Suppress("DEPRECATION")
    private fun resolveService(serviceInfo: NsdServiceInfo) {
        val manager = nsdManager ?: return
        manager.resolveService(
            serviceInfo,
            object : NsdManager.ResolveListener {
                override fun onResolveFailed(info: NsdServiceInfo?, errorCode: Int) = Unit

                override fun onServiceResolved(info: NsdServiceInfo?) {
                    val resolved = info ?: return
                    val host = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                        resolved.hostAddresses.firstOrNull()?.hostAddress
                    } else {
                        resolved.host?.hostAddress
                    }
                    if (!host.isNullOrBlank()) onFound(host, resolved.port)
                }
            },
        )
    }

    /** Stop mDNS discovery cleanly to avoid leaking listeners. */
    fun stop() {
        if (!active) return
        active = false
        val current = listener ?: return
        listener = null
        runCatching { nsdManager?.stopServiceDiscovery(current) }
    }
}
