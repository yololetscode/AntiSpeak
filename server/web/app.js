(() => {
  "use strict";

  const POLL_INTERVAL_MS = 2000;
  const MATCH_TOLERANCE = 0.005;
  const DEFAULT_PREVIEW_SAMPLE = "Hello! This is a preview of my AntiSpeak voice style.";

  let currentPairUri = "";
  let voiceFormInitialized = false;
  let voiceFormDirty = false;
  let installedVoices = [];
  let stylePresets = [];
  let activeAudioUrl = "";
  let activeAudio = null;
  let gpuToggleBusy = false;

  const byId = (id) => document.getElementById(id);

  function setVoiceFeedback(message, isError = false) {
    const el = byId("voice-feedback");
    el.textContent = message;
    el.className = isError ? "voice-feedback voice-feedback-error" : "voice-feedback";
  }

  function updateSliderProgress(input) {
    const min = Number(input.min || 0);
    const max = Number(input.max || 1);
    const value = Number(input.value || 0);
    const pct = max > min ? ((value - min) / (max - min)) * 100 : 0;
    input.style.setProperty("--progress", `${pct.toFixed(1)}%`);
  }

  function updateSliderOutputs() {
    const speedInput = byId("speed-range");
    const exprInput = byId("expr-range");
    byId("speed-value").textContent = `${Number(speedInput.value).toFixed(2)}×`;
    byId("expr-value").textContent = Number(exprInput.value).toFixed(2);
    updateSliderProgress(speedInput);
    updateSliderProgress(exprInput);
  }

  function findVoiceById(voiceId) {
    return installedVoices.find((item) => item.id === voiceId) || null;
  }

  function findMatchingPreset(speed, expr) {
    return (
      stylePresets.find(
        (preset) =>
          Math.abs(preset.speed - speed) <= MATCH_TOLERANCE &&
          Math.abs(preset.expressiveness - expr) <= MATCH_TOLERANCE
      ) || null
    );
  }

  function updateVoiceDescription() {
    const selected = findVoiceById(byId("voice-select").value);
    const exprRange = byId("expr-range");
    const isKokoro = Boolean(selected && selected.engine === "kokoro");
    exprRange.disabled = isKokoro;
    if (!selected) {
      byId("voice-description").textContent = "Local neural ONNX voice";
      return;
    }
    const suffix = isKokoro
      ? " — Expressiveness uses Kokoro's built-in natural prosody."
      : "";
    byId("voice-description").textContent =
      `${selected.accent} · ${selected.tone} — ${selected.description}${suffix}`;
  }

  function syncPresetRadioSelection() {
    const speed = Number(byId("speed-range").value);
    const expr = Number(byId("expr-range").value);
    const match = findMatchingPreset(speed, expr);
    document.querySelectorAll('input[name="styleId"]').forEach((radio) => {
      radio.checked = Boolean(match && radio.value === match.id);
    });
  }

  function buildVoiceOptions(voices) {
    const select = byId("voice-select");
    select.textContent = "";
    voices.forEach((voice) => {
      const option = document.createElement("option");
      option.value = voice.id;
      const engineTag = voice.engine === "kokoro" ? "Kokoro HD" : "Piper";
      option.textContent = `${voice.label} (${voice.accent} · ${voice.tone} · ${engineTag})`;
      select.appendChild(option);
    });
  }

  function buildPresetRadios(presets) {
    const grid = byId("preset-grid");
    grid.textContent = "";
    presets.forEach((preset) => {
      const wrapper = document.createElement("div");
      wrapper.className = "preset-card";

      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "styleId";
      radio.id = `style-${preset.id}`;
      radio.value = preset.id;
      radio.addEventListener("change", () => {
        if (!radio.checked) return;
        voiceFormDirty = true;
        byId("speed-range").value = String(preset.speed.toFixed(2));
        byId("expr-range").value = String(preset.expressiveness.toFixed(2));
        updateSliderOutputs();
      });

      const label = document.createElement("label");
      label.className = "preset-label";
      label.htmlFor = radio.id;
      const title = document.createElement("span");
      title.className = "preset-title";
      title.textContent = preset.label;
      const desc = document.createElement("span");
      desc.className = "preset-desc";
      desc.textContent = `${preset.description} (${preset.speed.toFixed(2)}×)`;
      label.appendChild(title);
      label.appendChild(desc);

      wrapper.appendChild(radio);
      wrapper.appendChild(label);
      grid.appendChild(wrapper);
    });
  }

  function applyVoiceState(voiceState, forceSyncForm = false) {
    if (!voiceState || !voiceState.active) return;
    const active = voiceState.active;
    installedVoices = Array.isArray(voiceState.voices) ? voiceState.voices : [];
    stylePresets = Array.isArray(voiceState.presets) ? voiceState.presets : [];

    byId("active-voice-pill").textContent = `${active.voiceLabel} · ${active.styleLabel} (${Number(active.speed).toFixed(2)}×)`;

    if (!voiceFormInitialized) {
      buildVoiceOptions(installedVoices);
      buildPresetRadios(stylePresets);
      voiceFormInitialized = true;
      forceSyncForm = true;
    }

    if (voiceFormDirty && !forceSyncForm) return;
    byId("voice-select").value = active.voiceId;
    byId("speed-range").value = Number(active.speed).toFixed(2);
    byId("expr-range").value = Number(active.expressiveness).toFixed(2);
    updateVoiceDescription();
    updateSliderOutputs();
    syncPresetRadioSelection();
  }

  function getSelectedVoicePayload() {
    const speed = Number(byId("speed-range").value);
    const expressiveness = Number(byId("expr-range").value);
    const checked = document.querySelector('input[name="styleId"]:checked');
    const styleId = checked ? checked.value : "custom";
    return {
      voiceId: byId("voice-select").value,
      styleId,
      speed,
      expressiveness,
    };
  }

  function renderHistory(items) {
    const list = byId("history-list");
    list.textContent = "";
    if (!Array.isArray(items) || items.length === 0) {
      const empty = document.createElement("li");
      empty.className = "empty";
      empty.textContent = "No voice turns yet.";
      list.appendChild(empty);
      return;
    }
    items.slice(-12).reverse().forEach((entry) => {
      const row = document.createElement("li");
      row.className = "history-item";
      const role = document.createElement("span");
      const isAssistant = entry.role === "assistant";
      role.className = isAssistant ? "history-role history-role-assistant" : "history-role";
      role.textContent = isAssistant ? "Antigravity" : "You";
      const body = document.createElement("span");
      body.textContent = String(entry.text || "");
      row.appendChild(role);
      row.appendChild(body);
      list.appendChild(row);
    });
  }

  function formatEngineSummary(session) {
    const bridge = session.bridgeMode || "standalone";
    const tts = session.ttsEngine || "piper";
    const voiceSummary = session.voiceLabel
      ? `${tts} (${session.voiceLabel} · ${session.styleLabel || "Natural"})`
      : tts;
    return `${bridge} · ${voiceSummary} · whisper(${session.whisperDevice || "lazy"})`;
  }

  function applyAccelerationState(accel) {
    if (!accel || gpuToggleBusy) return;
    const toggle = byId("gpu-toggle");
    const hint = byId("gpu-status-hint");
    const available = Boolean(accel.gpuAvailable);
    const enabled = Boolean(accel.gpuEnabled);
    const device = String(accel.whisperDevice || "unloaded").toUpperCase();
    toggle.checked = enabled && available;
    toggle.disabled = !available;
    if (!available) {
      hint.textContent = "CUDA runtime unavailable — running on CPU";
      return;
    }
    hint.textContent = enabled
      ? `On — Whisper active on ${device}`
      : `Off — Whisper active on ${device} (VRAM freed)`;
  }

  function applyStatus(data) {
    const session = data.session || {};
    const pairing = data.pairing || {};
    currentPairUri = String(data.pairUri || "");

    const badge = byId("conn-badge");
    badge.textContent = session.connected ? "Phone connected" : "Waiting for phone";
    badge.className = session.connected ? "badge badge-live" : "badge badge-idle";

    byId("qr-img").src = String(data.qrDataUri || "");
    byId("pair-code").textContent = String(pairing.code || "------");
    byId("pair-ttl").textContent = String(pairing.expiresInSeconds ?? "--");
    byId("lan-endpoint").textContent = `${data.lanIp}:${data.lanPort}`;
    byId("tls-fp").textContent = String(data.tlsFingerprint || "--");
    byId("device-name").textContent = session.deviceName || "Not connected";
    byId("voice-state").textContent = String(session.state || "idle");
    byId("conv-id").textContent = session.conversationId || "Auto-created on first turn";
    byId("engine-info").textContent = formatEngineSummary(session);
    byId("ufw-cmd").textContent = String(data.firewallCommand || "--");
    applyAccelerationState(data.acceleration);
    applyVoiceState(data.voice, false);
    renderHistory(session.history);
  }

  async function refreshStatus() {
    try {
      const response = await fetch("/api/v1/status", { cache: "no-store" });
      if (!response.ok) return;
      applyStatus(await response.json());
    } catch (_err) {
      // Leave the previous status visible if a transient poll fails.
    }
  }

  async function rotateCode() {
    const response = await fetch("/api/v1/pairing-code/rotate", { method: "POST" });
    if (response.ok) applyStatus(await response.json());
  }

  async function speakTest() {
    await fetch("/api/v1/test-speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: "AntiSpeak test. Your glowing ribbon is connected and ready." }),
    });
    await refreshStatus();
  }

  async function postVoiceSettings() {
    const payload = getSelectedVoicePayload();
    const response = await fetch("/api/v1/voice", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err.error || "Unable to save voice settings.");
    }
    const updated = await response.json();
    voiceFormDirty = false;
    applyVoiceState(updated, true);
    return updated;
  }

  async function handleVoiceSubmit(event) {
    event.preventDefault();
    const applyBtn = byId("btn-apply-voice");
    applyBtn.disabled = true;
    setVoiceFeedback("Saving and warming voice model…");
    try {
      const updated = await postVoiceSettings();
      const active = updated.active;
      setVoiceFeedback(`Saved: ${active.voiceLabel} · ${active.styleLabel} (${Number(active.speed).toFixed(2)}×)`);
      await refreshStatus();
    } catch (err) {
      setVoiceFeedback(err.message || "Failed to update voice style.", true);
    } finally {
      applyBtn.disabled = false;
    }
  }

  async function previewInBrowser() {
    const btn = byId("btn-preview-browser");
    btn.disabled = true;
    setVoiceFeedback("Generating preview audio…");
    try {
      const payload = getSelectedVoicePayload();
      const selectedVoice = findVoiceById(payload.voiceId);
      const label = selectedVoice ? selectedVoice.label : "AntiSpeak";
      const response = await fetch("/api/v1/voice/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...payload,
          text: `Hi! I'm ${label}. ${DEFAULT_PREVIEW_SAMPLE}`,
        }),
      });
      if (!response.ok) throw new Error("Preview synthesis failed.");
      const blob = await response.blob();
      if (activeAudio) activeAudio.pause();
      if (activeAudioUrl) URL.revokeObjectURL(activeAudioUrl);
      activeAudioUrl = URL.createObjectURL(blob);
      activeAudio = new Audio(activeAudioUrl);
      await activeAudio.play();
      setVoiceFeedback(`Playing preview for ${label}…`);
    } catch (_err) {
      setVoiceFeedback("Could not play preview audio in the browser.", true);
    } finally {
      btn.disabled = false;
    }
  }

  async function previewOnPhone() {
    const btn = byId("btn-preview-phone");
    btn.disabled = true;
    setVoiceFeedback("Applying style and sending preview to phone…");
    try {
      const updated = await postVoiceSettings();
      const active = updated.active;
      const sample = `Hi! I'm now using the ${active.voiceLabel} voice in ${active.styleLabel} style.`;
      const resp = await fetch("/api/v1/test-speak", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: sample }),
      });
      const result = resp.ok ? await resp.json() : { connected: false };
      setVoiceFeedback(
        result.connected
          ? `Sent preview to phone (${active.voiceLabel} · ${active.styleLabel}).`
          : `Saved ${active.voiceLabel} · ${active.styleLabel}. Connect your phone to hear it.`
      );
      await refreshStatus();
    } catch (err) {
      setVoiceFeedback(err.message || "Failed to send preview to phone.", true);
    } finally {
      btn.disabled = false;
    }
  }

  async function copyPairingUri() {
    if (!currentPairUri || !navigator.clipboard) return;
    await navigator.clipboard.writeText(currentPairUri);
    const btn = byId("btn-copy-uri");
    btn.textContent = "Copied!";
    window.setTimeout(() => {
      btn.textContent = "Copy Pairing Link";
    }, 1400);
  }

  async function handleGpuToggle() {
    const toggle = byId("gpu-toggle");
    const hint = byId("gpu-status-hint");
    const target = Boolean(toggle.checked);
    gpuToggleBusy = true;
    toggle.disabled = true;
    hint.textContent = target ? "Switching Whisper to GPU…" : "Switching Whisper to CPU…";
    try {
      const response = await fetch("/api/v1/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gpuAcceleration: target }),
      });
      if (!response.ok) throw new Error("Settings update failed");
      const updated = await response.json();
      gpuToggleBusy = false;
      applyAccelerationState(updated);
      await refreshStatus();
    } catch (_err) {
      gpuToggleBusy = false;
      toggle.checked = !target;
      toggle.disabled = false;
      hint.textContent = "Unable to update GPU setting.";
    }
  }

  byId("gpu-toggle").addEventListener("change", handleGpuToggle);
  byId("voice-select").addEventListener("change", () => {
    voiceFormDirty = true;
    updateVoiceDescription();
  });
  byId("speed-range").addEventListener("input", () => {
    voiceFormDirty = true;
    updateSliderOutputs();
    syncPresetRadioSelection();
  });
  byId("expr-range").addEventListener("input", () => {
    voiceFormDirty = true;
    updateSliderOutputs();
    syncPresetRadioSelection();
  });
  byId("voice-form").addEventListener("submit", handleVoiceSubmit);
  byId("btn-preview-browser").addEventListener("click", previewInBrowser);
  byId("btn-preview-phone").addEventListener("click", previewOnPhone);
  byId("btn-rotate").addEventListener("click", rotateCode);
  byId("btn-speak").addEventListener("click", speakTest);
  byId("btn-copy-uri").addEventListener("click", copyPairingUri);

  refreshStatus();
  window.setInterval(refreshStatus, POLL_INTERVAL_MS);
})();
