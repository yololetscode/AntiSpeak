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
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.Spinner
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.content.ContextCompat
import com.antispeak.app.model.ApkUpdateInfo
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.network.AntigravityModelOption
import com.antispeak.app.network.AntigravityModelSettings
import com.antispeak.app.network.ApkUpdateClient
import com.antispeak.app.network.CompactionBounds
import com.antispeak.app.network.CompactionRunResult
import com.antispeak.app.network.CompactionState
import com.antispeak.app.network.LanDiscovery
import com.antispeak.app.network.PairResult
import com.antispeak.app.network.PairingClient
import com.antispeak.app.network.ServerRuntimeSettings
import com.antispeak.app.network.SessionUsageState
import com.antispeak.app.network.SettingsClient
import com.antispeak.app.network.SettingsResult
import com.antispeak.app.network.UsageResult
import com.antispeak.app.security.KeystoreTokenStore
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.service.VoiceOverlayService
import com.antispeak.app.ui.SettingsDisplayFormatter
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import java.io.File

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
    private lateinit var cardAntigravityModels: View
    private lateinit var txtModelsSummary: TextView
    private lateinit var spinnerTalkModel: Spinner
    private lateinit var rowTalkEffort: View
    private lateinit var spinnerTalkEffort: Spinner
    private lateinit var txtTalkDesc: TextView
    private lateinit var spinnerCodingModel: Spinner
    private lateinit var rowCodingEffort: View
    private lateinit var spinnerCodingEffort: Spinner
    private lateinit var txtCodingDesc: TextView
    private lateinit var btnSaveModels: Button
    private lateinit var txtModelsStatus: TextView
    private lateinit var cardVoiceInput: View
    private lateinit var switchPushToTalk: SwitchCompat
    private lateinit var txtPttStatus: TextView
    private lateinit var cardUsageContext: View
    private lateinit var btnRefreshUsage: Button
    private lateinit var txtUsageTurns: TextView
    private lateinit var txtUsageTotals: TextView
    private lateinit var txtUsageQuota: TextView
    private lateinit var cardCompaction: View
    private lateinit var switchAutoCompact: SwitchCompat
    private lateinit var txtCompactionSummary: TextView
    private lateinit var progressContextFullness: ProgressBar
    private lateinit var txtCompactionDetail: TextView
    private lateinit var inputCompactTurns: EditText
    private lateinit var inputCompactIdle: EditText
    private lateinit var inputCompactRatio: EditText
    private lateinit var btnSaveCompaction: Button
    private lateinit var btnCompactNow: Button
    private lateinit var txtCompactionStatus: TextView
    private lateinit var cardPerformance: View
    private lateinit var switchGpuAccel: SwitchCompat
    private lateinit var txtGpuStatus: TextView
    private lateinit var txtUpdateStatus: TextView
    private lateinit var btnCheckUpdate: Button
    private var syncingGpuSwitch = false
    private var syncingPttSwitch = false
    private var syncingCompactSwitch = false
    private var syncingModelPickers = false
    private var compactionBounds: CompactionBounds = CompactionBounds()
    private var talkCatalog: List<AntigravityModelOption> = emptyList()
    private var codingCatalog: List<AntigravityModelOption> = emptyList()
    private var effortLabels: Map<String, String> = emptyMap()
    private var talkEffortIds: List<String> = emptyList()
    private var codingEffortIds: List<String> = emptyList()
    private var pendingInstallApk: File? = null

    private val micPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { refreshUi() }

    private val notifPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { refreshUi() }

    companion object {
        const val EXTRA_OPEN_SETTINGS = "open_settings"
        const val EXTRA_INSTALL_APK_PATH = "install_apk_path"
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
        handleIncomingInstallIntent(intent)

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

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (::txtUpdateStatus.isInitialized) handleIncomingInstallIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        if (::btnMic.isInitialized) refreshUi()
        val waitingApk = pendingInstallApk
        if (waitingApk != null && waitingApk.isFile && ApkUpdateClient.hasInstallPermission(this)) {
            pendingInstallApk = null
            startActivity(ApkUpdateClient.buildInstallIntent(this, waitingApk))
        }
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
        cardAntigravityModels = findViewById(R.id.card_antigravity_models)
        txtModelsSummary = findViewById(R.id.txt_models_summary)
        spinnerTalkModel = findViewById(R.id.spinner_talk_model)
        rowTalkEffort = findViewById(R.id.row_talk_effort)
        spinnerTalkEffort = findViewById(R.id.spinner_talk_effort)
        txtTalkDesc = findViewById(R.id.txt_talk_desc)
        spinnerCodingModel = findViewById(R.id.spinner_coding_model)
        rowCodingEffort = findViewById(R.id.row_coding_effort)
        spinnerCodingEffort = findViewById(R.id.spinner_coding_effort)
        txtCodingDesc = findViewById(R.id.txt_coding_desc)
        btnSaveModels = findViewById(R.id.btn_save_models)
        txtModelsStatus = findViewById(R.id.txt_models_status)
        cardVoiceInput = findViewById(R.id.card_voice_input)
        switchPushToTalk = findViewById(R.id.switch_push_to_talk)
        txtPttStatus = findViewById(R.id.txt_ptt_status)
        cardUsageContext = findViewById(R.id.card_usage_context)
        btnRefreshUsage = findViewById(R.id.btn_refresh_usage)
        txtUsageTurns = findViewById(R.id.txt_usage_turns)
        txtUsageTotals = findViewById(R.id.txt_usage_totals)
        txtUsageQuota = findViewById(R.id.txt_usage_quota)
        cardCompaction = findViewById(R.id.card_compaction)
        switchAutoCompact = findViewById(R.id.switch_auto_compact)
        txtCompactionSummary = findViewById(R.id.txt_compaction_summary)
        progressContextFullness = findViewById(R.id.progress_context_fullness)
        txtCompactionDetail = findViewById(R.id.txt_compaction_detail)
        inputCompactTurns = findViewById(R.id.input_compact_turns)
        inputCompactIdle = findViewById(R.id.input_compact_idle)
        inputCompactRatio = findViewById(R.id.input_compact_ratio)
        btnSaveCompaction = findViewById(R.id.btn_save_compaction)
        btnCompactNow = findViewById(R.id.btn_compact_now)
        txtCompactionStatus = findViewById(R.id.txt_compaction_status)
        cardPerformance = findViewById(R.id.card_performance)
        switchGpuAccel = findViewById(R.id.switch_gpu_accel)
        txtGpuStatus = findViewById(R.id.txt_gpu_status)
        txtUpdateStatus = findViewById(R.id.txt_update_status)
        btnCheckUpdate = findViewById(R.id.btn_check_update)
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
        btnCheckUpdate.setOnClickListener {
            val existing = tokenStore.loadPairing() ?: return@setOnClickListener
            checkForApkUpdate(existing)
        }
        spinnerTalkModel.onItemSelectedListener = createModelSelectionListener { pos ->
            if (syncingModelPickers) return@createModelSelectionListener
            val option = talkCatalog.getOrNull(pos) ?: return@createModelSelectionListener
            val selectedEffort = talkEffortIds.getOrNull(spinnerTalkEffort.selectedItemPosition).orEmpty()
            talkEffortIds = bindEffortSpinner(option, selectedEffort, rowTalkEffort, spinnerTalkEffort)
            txtTalkDesc.text = option.description
        }
        spinnerCodingModel.onItemSelectedListener = createModelSelectionListener { pos ->
            if (syncingModelPickers) return@createModelSelectionListener
            val option = codingCatalog.getOrNull(pos) ?: return@createModelSelectionListener
            val selectedEffort = codingEffortIds.getOrNull(spinnerCodingEffort.selectedItemPosition).orEmpty()
            codingEffortIds = bindEffortSpinner(option, selectedEffort, rowCodingEffort, spinnerCodingEffort)
            txtCodingDesc.text = option.description
        }
        btnSaveModels.setOnClickListener {
            val existing = tokenStore.loadPairing() ?: return@setOnClickListener
            saveAntigravityModels(existing)
        }
        switchPushToTalk.setOnCheckedChangeListener { _, isChecked ->
            if (syncingPttSwitch) return@setOnCheckedChangeListener
            tokenStore.savePushToTalkEnabled(isChecked)
            applyPushToTalkUi(isChecked)
        }
        btnRefreshUsage.setOnClickListener {
            val existing = tokenStore.loadPairing() ?: return@setOnClickListener
            refreshUsageNow(existing)
        }
        switchAutoCompact.setOnCheckedChangeListener { _, isChecked ->
            if (syncingCompactSwitch) return@setOnCheckedChangeListener
            val existing = tokenStore.loadPairing() ?: return@setOnCheckedChangeListener
            saveCompactionSettings(existing, isChecked)
        }
        btnSaveCompaction.setOnClickListener {
            val existing = tokenStore.loadPairing() ?: return@setOnClickListener
            saveCompactionSettings(existing, switchAutoCompact.isChecked)
        }
        btnCompactNow.setOnClickListener {
            val existing = tokenStore.loadPairing() ?: return@setOnClickListener
            triggerManualCompaction(existing)
        }
    }

    private fun createModelSelectionListener(
        onSelected: (Int) -> Unit,
    ): AdapterView.OnItemSelectedListener {
        return object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(
                parent: AdapterView<*>?,
                view: View?,
                position: Int,
                id: Long,
            ) {
                onSelected(position)
            }

            override fun onNothingSelected(parent: AdapterView<*>?) = Unit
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
        val pairedVisibility = if (existing != null) View.VISIBLE else View.GONE
        btnStartOverlay.visibility = pairedVisibility
        btnUnpair.visibility = pairedVisibility
        cardAntigravityModels.visibility = pairedVisibility
        cardVoiceInput.visibility = pairedVisibility
        cardUsageContext.visibility = pairedVisibility
        cardCompaction.visibility = pairedVisibility
        cardPerformance.visibility = pairedVisibility
        applyPushToTalkUi(tokenStore.isPushToTalkEnabled())
        if (existing != null) {
            if (inputHost.text.isNullOrBlank()) {
                inputHost.setText(existing.host)
                inputPort.setText(existing.port.toString())
            }
            fetchServerSettings(existing)
        }
    }

    private fun applyPushToTalkUi(enabled: Boolean) {
        syncingPttSwitch = true
        switchPushToTalk.isChecked = enabled
        syncingPttSwitch = false
        txtPttStatus.text = getString(
            if (enabled) R.string.ptt_mode_desc_ptt else R.string.ptt_mode_desc_always,
        )
    }

    private fun fetchServerSettings(config: PairedConfig) {
        uiScope.launch {
            when (val result = SettingsClient.fetch(config)) {
                is SettingsResult.Success -> applyServerSettings(result.settings)
                is SettingsResult.Failure -> {
                    txtGpuStatus.text = "Server unreachable (${result.reason})"
                    txtModelsStatus.text = "Unable to load models (${result.reason})"
                    txtCompactionStatus.text = "Unable to load compaction (${result.reason})"
                    txtUsageTurns.text = "Unable to load session usage (${result.reason})"
                }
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
        settings.antigravity?.let(::applyAntigravityModels)
        settings.compaction?.let(::applyCompactionState)
        settings.usage?.let(::applyUsageState)
    }

    private fun applyCompactionState(state: CompactionState) {
        compactionBounds = state.bounds
        syncingCompactSwitch = true
        switchAutoCompact.isChecked = state.enabled
        syncingCompactSwitch = false
        txtCompactionSummary.text = SettingsDisplayFormatter.formatCompactionSummary(state)
        progressContextFullness.progress = state.contextFullnessPercent
        txtCompactionDetail.text = SettingsDisplayFormatter.formatCompactionDetail(state)
        if (!inputCompactTurns.hasFocus()) {
            inputCompactTurns.setText(state.turnThreshold.toString())
        }
        if (!inputCompactIdle.hasFocus()) {
            inputCompactIdle.setText(SettingsDisplayFormatter.formatIdleMinutesInput(state.idleMinutes))
        }
        if (!inputCompactRatio.hasFocus()) {
            inputCompactRatio.setText(SettingsDisplayFormatter.formatTargetPercentInput(state.targetRatio))
        }
    }

    private fun applyUsageState(usage: SessionUsageState) {
        txtUsageTurns.text = SettingsDisplayFormatter.formatUsageTurnsAndContext(usage)
        txtUsageTotals.text = SettingsDisplayFormatter.formatUsageTotalsAndSavings(usage)
        txtUsageQuota.text = SettingsDisplayFormatter.formatQuotaSummary(usage.quota)
    }

    private fun saveCompactionSettings(config: PairedConfig, enabled: Boolean) {
        val draft = SettingsDisplayFormatter.parseCompactionDraft(
            turnsText = inputCompactTurns.text.toString(),
            idleText = inputCompactIdle.text.toString(),
            targetPctText = inputCompactRatio.text.toString(),
            bounds = compactionBounds,
        )
        btnSaveCompaction.isEnabled = false
        switchAutoCompact.isEnabled = false
        txtCompactionStatus.text = "Saving auto-compaction settings…"
        uiScope.launch {
            val result = SettingsClient.setCompactionSettings(
                config = config,
                enabled = enabled,
                turnThreshold = draft.turnThreshold,
                idleMinutes = draft.idleMinutes,
                targetRatio = draft.targetRatio,
            )
            btnSaveCompaction.isEnabled = true
            switchAutoCompact.isEnabled = true
            when (result) {
                is SettingsResult.Success -> {
                    applyServerSettings(result.settings)
                    val pct = SettingsDisplayFormatter.formatTargetPercentInput(draft.targetRatio)
                    txtCompactionStatus.text = if (enabled) {
                        "Saved: compact every ${draft.turnThreshold} turns / ${draft.idleMinutes}m idle ($pct% target)"
                    } else {
                        "Auto-compaction paused (manual Compact Now still available)."
                    }
                }
                is SettingsResult.Failure -> {
                    txtCompactionStatus.text = "Failed to save compaction (${result.reason})"
                }
            }
        }
    }

    private fun triggerManualCompaction(config: PairedConfig) {
        btnCompactNow.isEnabled = false
        txtCompactionStatus.text = "Compacting voice context…"
        uiScope.launch {
            val result = SettingsClient.runCompactionNow(config)
            btnCompactNow.isEnabled = true
            when (result) {
                is CompactionRunResult.Success -> {
                    result.outcome.compaction?.let(::applyCompactionState)
                    result.outcome.usage?.let(::applyUsageState)
                    txtCompactionStatus.text =
                        SettingsDisplayFormatter.formatCompactionRunMessage(result.outcome)
                }
                is CompactionRunResult.Failure -> {
                    txtCompactionStatus.text = "Compact Now failed (${result.reason})"
                }
            }
        }
    }

    private fun refreshUsageNow(config: PairedConfig) {
        btnRefreshUsage.isEnabled = false
        txtUsageQuota.text = "Refreshing usage & quota…"
        uiScope.launch {
            val result = SettingsClient.fetchUsage(config, refresh = true)
            btnRefreshUsage.isEnabled = true
            when (result) {
                is UsageResult.Success -> applyUsageState(result.usage)
                is UsageResult.Failure -> txtUsageQuota.text = "Refresh failed (${result.reason})"
            }
        }
    }

    private fun applyAntigravityModels(ag: AntigravityModelSettings) {
        talkCatalog = ag.talkCatalog
        codingCatalog = ag.codingCatalog
        effortLabels = ag.effortLabels
        txtModelsSummary.text = "Active: Talk ${ag.talkLabel} · Coding ${ag.codingLabel}"

        syncingModelPickers = true
        bindModelSpinner(spinnerTalkModel, talkCatalog, ag.talkModel)
        val talkOption = talkCatalog.firstOrNull { it.id == ag.talkModel } ?: talkCatalog.firstOrNull()
        talkEffortIds = bindEffortSpinner(talkOption, ag.talkEffort, rowTalkEffort, spinnerTalkEffort)
        txtTalkDesc.text = talkOption?.description.orEmpty()

        bindModelSpinner(spinnerCodingModel, codingCatalog, ag.codingModel)
        val codingOption = codingCatalog.firstOrNull { it.id == ag.codingModel } ?: codingCatalog.firstOrNull()
        codingEffortIds = bindEffortSpinner(codingOption, ag.codingEffort, rowCodingEffort, spinnerCodingEffort)
        txtCodingDesc.text = codingOption?.description.orEmpty()
        syncingModelPickers = false
        btnSaveModels.isEnabled = talkCatalog.isNotEmpty() && codingCatalog.isNotEmpty()
    }

    private fun bindModelSpinner(
        spinner: Spinner,
        catalog: List<AntigravityModelOption>,
        selectedId: String,
    ) {
        val labels = catalog.map { it.label }
        val adapter = ArrayAdapter(this, R.layout.item_spinner_dark, labels).apply {
            setDropDownViewResource(R.layout.item_spinner_dropdown_dark)
        }
        spinner.adapter = adapter
        val idx = catalog.indexOfFirst { it.id == selectedId }.coerceAtLeast(0)
        if (catalog.isNotEmpty()) spinner.setSelection(idx, false)
    }

    private fun bindEffortSpinner(
        option: AntigravityModelOption?,
        preferredEffort: String,
        rowView: View,
        spinner: Spinner,
    ): List<String> {
        val efforts = option?.efforts.orEmpty()
        if (efforts.isEmpty()) {
            rowView.visibility = View.GONE
            spinner.adapter = null
            return emptyList()
        }
        rowView.visibility = View.VISIBLE
        val labels = efforts.map { effortLabels[it] ?: it.replaceFirstChar(Char::uppercase) }
        val adapter = ArrayAdapter(this, R.layout.item_spinner_dark, labels).apply {
            setDropDownViewResource(R.layout.item_spinner_dropdown_dark)
        }
        spinner.adapter = adapter
        val target = if (preferredEffort in efforts) preferredEffort else option?.defaultEffort.orEmpty()
        val idx = efforts.indexOf(target).coerceAtLeast(0)
        spinner.setSelection(idx, false)
        return efforts
    }

    private fun saveAntigravityModels(config: PairedConfig) {
        val talkOption = talkCatalog.getOrNull(spinnerTalkModel.selectedItemPosition) ?: return
        val codingOption = codingCatalog.getOrNull(spinnerCodingModel.selectedItemPosition) ?: return
        val talkEffort = talkEffortIds.getOrNull(spinnerTalkEffort.selectedItemPosition).orEmpty()
        val codingEffort = codingEffortIds.getOrNull(spinnerCodingEffort.selectedItemPosition).orEmpty()

        btnSaveModels.isEnabled = false
        txtModelsStatus.text = "Saving Antigravity model setup…"
        uiScope.launch {
            val result = SettingsClient.setAntigravityModels(
                config = config,
                talkModel = talkOption.id,
                talkEffort = talkEffort,
                codingModel = codingOption.id,
                codingEffort = codingEffort,
            )
            btnSaveModels.isEnabled = true
            when (result) {
                is SettingsResult.Success -> {
                    applyServerSettings(result.settings)
                    val ag = result.settings.antigravity
                    txtModelsStatus.text = if (ag != null) {
                        "Saved: Talk ${ag.talkLabel} · Coding ${ag.codingLabel}"
                    } else {
                        "Model setup saved."
                    }
                }
                is SettingsResult.Failure -> {
                    txtModelsStatus.text = "Failed to save (${result.reason})"
                }
            }
        }
    }

    private fun handleIncomingInstallIntent(incoming: Intent?) {
        val rawPath = incoming?.getStringExtra(EXTRA_INSTALL_APK_PATH)?.trim().orEmpty()
        if (rawPath.isEmpty()) return
        val apkFile = File(rawPath)
        if (!apkFile.isFile) return
        installOrRequestPermission(apkFile)
    }

    private fun checkForApkUpdate(config: PairedConfig) {
        btnCheckUpdate.isEnabled = false
        txtUpdateStatus.text = "Checking desktop for updates…"
        uiScope.launch {
            val infoResult = ApkUpdateClient.fetchInfo(config)
            infoResult.onFailure { exc ->
                txtUpdateStatus.text = "Update check failed (${exc.message})"
                btnCheckUpdate.isEnabled = true
            }.onSuccess { info ->
                if (info == null) {
                    txtUpdateStatus.text = "No APK build published on desktop yet."
                    btnCheckUpdate.isEnabled = true
                    return@onSuccess
                }
                handleFetchedUpdate(config, info)
            }
        }
    }

    private fun handleFetchedUpdate(config: PairedConfig, info: ApkUpdateInfo) {
        val currentCode = ApkUpdateClient.currentVersionCode(this)
        if (info.versionCode <= currentCode) {
            txtUpdateStatus.text = "Up to date (v${info.versionName})"
            btnCheckUpdate.isEnabled = true
            return
        }
        txtUpdateStatus.text = "Downloading v${info.versionName}…"
        uiScope.launch {
            val downloadResult = ApkUpdateClient.downloadAndVerify(this@MainActivity, config, info.sha256)
            downloadResult.onFailure { exc ->
                txtUpdateStatus.text = "Download failed (${exc.message})"
            }.onSuccess { apkFile ->
                txtUpdateStatus.text = "Verified v${info.versionName}. Launching installer…"
                installOrRequestPermission(apkFile)
            }
            btnCheckUpdate.isEnabled = true
        }
    }

    private fun installOrRequestPermission(apkFile: File) {
        if (ApkUpdateClient.hasInstallPermission(this)) {
            startActivity(ApkUpdateClient.buildInstallIntent(this, apkFile))
            return
        }
        pendingInstallApk = apkFile
        txtUpdateStatus.text = "Allow 'Install unknown apps' to finish updating."
        startActivity(ApkUpdateClient.buildUnknownSourcesIntent(this))
    }

    private fun launchOverlayAndFinish() {
        val serviceIntent = Intent(this, VoiceOverlayService::class.java)
        ContextCompat.startForegroundService(this, serviceIntent)
        finish()
    }
}
