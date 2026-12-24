# AntiSpeak

AntiSpeak is a local-first voice bridge for [Google Antigravity](https://antigravity.google) that lets you talk naturally with your coding agent from your Android phone over your local network.

It combines an on-device/LAN Android floating overlay app, a Python voice bridge server with local STT/TTS, and an Antigravity plugin so you can step away from your desk, brainstorm, interrupt mid-sentence, and delegate coding work by voice.

## Download

- **Android APK (Beta v1.4.0):** [Download AntiSpeak.apk](https://github.com/yololetscode/AntiSpeak/releases/download/v1.4.0/AntiSpeak.apk)
- **All Releases:** [GitHub Releases](https://github.com/yololetscode/AntiSpeak/releases/tag/v1.4.0)

## Key Features

- **Natural Voice Loop & Barge-In**: Always-listening mode with voice activity detection (VAD) and immediate playback cancellation when you start speaking.
- **Push-to-Talk Mode**: Switch between Always-Listening and Push-to-Talk from app settings or the floating overlay action menu.
- **Separate Talk & Coding Models**: Pick a fast, lightweight Antigravity model and effort level for voice conversation while delegating project coding and debugging to a stronger model (e.g., Orchestrator).
- **Voice-Side Context Auto-Compaction**: Automatically compresses long voice conversations on configurable turn and idle thresholds, with a manual **Compact Now** control in settings.
- **Session Usage & Quota Card**: View local voice session usage and context metrics directly in the Android app (and Antigravity quota when `agy` CLI is available).
- **Local-First & Private**: Audio, speech-to-text, and text-to-speech (Piper) run locally on your machine. LAN and loopback APIs are strictly separated.

## Known Issues

- **Usage Function**: The session usage and quota function is known to not be working right now.

## Repository Layout

- `android/` — Android app (`com.antispeak.app`) with floating overlay, audio engine, settings UI, and Keystore-backed token storage.
- `server/` — Python voice bridge server (FastAPI/WebSocket LAN server, loopback control API, VAD, STT/TTS, context compactor, usage tracker).
- `plugin/` — Antigravity plugin, sidecar configuration, MCP tools (`antispeak_speak`, `antispeak_status`), and reply hook.
- `tests/` — Python unit and integration tests.

## Quick Start

1. **Set up the Python environment**
   ```bash
   make setup
   ```
2. **Install the Antigravity plugin**
   ```bash
   make install-plugin
   ```
3. **Run the server**
   ```bash
   make run
   ```
4. **Build the Android APK** (requires JDK 21 and Android SDK)
   ```bash
   make apk
   ```
5. **Run tests**
   ```bash
   make test
   ```

## License

This project is licensed under the [MIT License](LICENSE). Anyone is free to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the software.
