package com.antispeak.app

import android.Manifest
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.content.ContextCompat
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.network.LanDiscovery
import com.antispeak.app.network.PairResult
import com.antispeak.app.network.PairingClient
import com.antispeak.app.network.ServerRuntimeSettings
import com.antispeak.app.network.SettingsClient
import com.antispeak.app.network.SettingsResult
import com.antispeak.app.security.KeystoreTokenStore
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.service.VoiceOverlayService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

/** Minimal launcher/setup activity that disappears immediately once paired and permitted. */
class MainActivity : AppCompatActivity() {
    private val uiScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var tokenStore: KeystoreTokenStore
    private lateinit var discovery: LanDiscovery

    private lateinit var inputHost: EditText
    private lateinit var inputPort: EditText
    private lateinit var inputCode: EditText
    private lateinit var inputFingerprint: EditText
    private lateinit var txtStatus: TextView
    private lateinit var btnMic: Button
    private lateinit var btnOverlay: Button
    private lateinit var btnNotif: Button
    private lateinit var btnStartOverlay: Button
    private lateinit var btnUnpair: Button
    private lateinit var cardPerformance: View
    private lateinit var switchGpuAccel: SwitchCompat
    private lateinit var txtGpuStatus: TextView
    private var syncingGpuSwitch = false

    private val micPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { refreshUi() }

    private val notifPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { refreshUi() }

    companion object {
        const val EXTRA_OPEN_SETTINGS = "open_settings"
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        tokenStore = KeystoreTokenStore(this)

        val openSettings = intent?.getBooleanExtra(EXTRA_OPEN_SETTINGS, false) == true
        val incomingDeepLink = intent?.dataString
        if (!openSettings && incomingDeepLink == null && isReadyToLaunchOverlay()) {
            launchOverlayAndFinish()
            return
        }

        setContentView(R.layout.activity_main)
        bindViews()
        setupListeners()
        incomingDeepLink?.let(::applyPairingUri)

        discovery = LanDiscovery(this) { host, port ->
            runOnUiThread {
                if (inputHost.text.isNullOrBlank()) {
                    inputHost.setText(host)
                    inputPort.setText(port.toString())
                    txtStatus.text = "Found AntiSpeak server at $host:$port"
                }
            }
        }
        discovery.start()
        refreshUi()
    }

    override fun onResume() {
        super.onResume()
        if (::btnMic.isInitialized) refreshUi()
    }

    override fun onDestroy() {
        if (::discovery.isInitialized) discovery.stop()
        uiScope.cancel()
        super.onDestroy()
    }

    private fun bindViews() {
        inputHost = findViewById(R.id.input_host)
        inputPort = findViewById(R.id.input_port)
        inputCode = findViewById(R.id.input_code)
        inputFingerprint = findViewById(R.id.input_fingerprint)
        txtStatus = findViewById(R.id.txt_status)
        btnMic = findViewById(R.id.btn_perm_mic)
        btnOverlay = findViewById(R.id.btn_perm_overlay)
        btnNotif = findViewById(R.id.btn_perm_notif)
        btnStartOverlay = findViewById(R.id.btn_start_overlay)
        btnUnpair = findViewById(R.id.btn_unpair)
        cardPerformance = findViewById(R.id.card_performance)
        switchGpuAccel = findViewById(R.id.switch_gpu_accel)
        txtGpuStatus = findViewById(R.id.txt_gpu_status)
    }

    private fun setupListeners() {
        btnMic.setOnClickListener {
            micPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
        }
        btnOverlay.setOnClickListener {
            val intent = Intent(
                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                Uri.parse("package:$packageName"),
            )
            startActivity(intent)
        }
        btnNotif.setOnClickListener {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                notifPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        findViewById<Button>(R.id.btn_paste_link).setOnClickListener { pastePairingLink() }
        findViewById<Button>(R.id.btn_pair_launch).setOnClickListener { submitPairing() }
        btnStartOverlay.setOnClickListener {
            if (hasRequiredPermissions()) launchOverlayAndFinish()
            else txtStatus.text = "Grant Microphone and Overlay permissions first."
        }
        btnUnpair.setOnClickListener {
            tokenStore.clearPairing()
            stopService(Intent(this, VoiceOverlayService::class.java))
            txtStatus.text = "Device unpaired."
            refreshUi()
        }
        switchGpuAccel.setOnCheckedChangeListener { _, isChecked ->
            if (syncingGpuSwitch) return@setOnCheckedChangeListener
            val existing = tokenStore.loadPairing() ?: return@setOnCheckedChangeListener
            updateGpuAcceleration(existing, isChecked)
        }
    }

    private fun pastePairingLink() {
        val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
        val text = clipboard?.primaryClip?.getItemAt(0)?.text?.toString().orEmpty()
        if (!applyPairingUri(text)) {
            txtStatus.text = "Clipboard does not contain an antispeak://pair link."
        }
    }

    private fun applyPairingUri(raw: String): Boolean {
        val parsed = ProtocolMessage.parsePairingUri(raw) ?: return false
        inputHost.setText(parsed.host)
        inputPort.setText(parsed.port.toString())
        inputCode.setText(parsed.code)
        inputFingerprint.setText(parsed.fingerprint)
        txtStatus.text = "Loaded pairing link for ${parsed.host}:${parsed.port}"
        return true
    }

    private fun submitPairing() {
        if (!hasRequiredPermissions()) {
            txtStatus.text = "Grant Microphone and Overlay permissions first."
            return
        }
        val host = inputHost.text.toString().trim()
        val port = inputPort.text.toString().toIntOrNull() ?: ProtocolMessage.DEFAULT_LAN_PORT
        val code = inputCode.text.toString().trim()
        val fp = inputFingerprint.text.toString().trim().ifEmpty { null }
        if (host.isEmpty() || code.length != 6) {
            txtStatus.text = "Enter a server IP and the 6-digit pairing code."
            return
        }
        txtStatus.text = "Pairing with $host:$port..."
        uiScope.launch {
            when (val result = PairingClient.pair(host, port, code, fp)) {
                is PairResult.Success -> {
                    tokenStore.savePairing(result.config)
                    launchOverlayAndFinish()
                }
                is PairResult.Failure -> txtStatus.text = result.reason
            }
        }
    }

    private fun hasMicPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED

    private fun hasOverlayPermission(): Boolean = Settings.canDrawOverlays(this)

    private fun hasNotifPermission(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        return ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
            PackageManager.PERMISSION_GRANTED
    }

    private fun hasRequiredPermissions(): Boolean = hasMicPermission() && hasOverlayPermission()

    private fun isReadyToLaunchOverlay(): Boolean =
        tokenStore.loadPairing() != null && hasRequiredPermissions()

    private fun refreshUi() {
        val micOk = hasMicPermission()
        val overlayOk = hasOverlayPermission()
        val notifOk = hasNotifPermission()
        btnMic.text = getString(if (micOk) R.string.btn_granted else R.string.btn_grant)
        btnOverlay.text = getString(if (overlayOk) R.string.btn_granted else R.string.btn_grant)
        btnNotif.text = getString(if (notifOk) R.string.btn_granted else R.string.btn_grant)
        btnMic.isEnabled = !micOk
        btnOverlay.isEnabled = !overlayOk
        btnNotif.isEnabled = !notifOk

        val existing = tokenStore.loadPairing()
        btnStartOverlay.visibility = if (existing != null) View.VISIBLE else View.GONE
        btnUnpair.visibility = if (existing != null) View.VISIBLE else View.GONE
        cardPerformance.visibility = if (existing != null) View.VISIBLE else View.GONE
        if (existing != null) {
            if (inputHost.text.isNullOrBlank()) {
                inputHost.setText(existing.host)
                inputPort.setText(existing.port.toString())
            }
            fetchServerSettings(existing)
        }
    }

    private fun fetchServerSettings(config: PairedConfig) {
        uiScope.launch {
            when (val result = SettingsClient.fetch(config)) {
                is SettingsResult.Success -> applyServerSettings(result.settings)
                is SettingsResult.Failure -> txtGpuStatus.text = "Server unreachable (${result.reason})"
            }
        }
    }

    private fun updateGpuAcceleration(config: PairedConfig, enabled: Boolean) {
        switchGpuAccel.isEnabled = false
        txtGpuStatus.text = if (enabled) "Switching Whisper to GPU…" else "Switching Whisper to CPU…"
        uiScope.launch {
            when (val result = SettingsClient.setGpuAcceleration(config, enabled)) {
                is SettingsResult.Success -> applyServerSettings(result.settings)
                is SettingsResult.Failure -> {
                    syncingGpuSwitch = true
                    switchGpuAccel.isChecked = !enabled
                    syncingGpuSwitch = false
                    switchGpuAccel.isEnabled = true
                    txtGpuStatus.text = "Failed to update (${result.reason})"
                }
            }
        }
    }

    private fun applyServerSettings(settings: ServerRuntimeSettings) {
        syncingGpuSwitch = true
        switchGpuAccel.isChecked = settings.gpuEnabled && settings.gpuAvailable
        syncingGpuSwitch = false
        switchGpuAccel.isEnabled = settings.gpuAvailable
        txtGpuStatus.text = when {
            !settings.gpuAvailable -> "GPU unavailable on server — running on CPU"
            settings.gpuEnabled -> "Active on GPU (${settings.whisperDevice.uppercase()})"
            else -> "Off — running on CPU (VRAM freed)"
        }
    }

    private fun launchOverlayAndFinish() {
        val serviceIntent = Intent(this, VoiceOverlayService::class.java)
        ContextCompat.startForegroundService(this, serviceIntent)
        finish()
    }
}
