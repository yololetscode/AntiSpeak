# AGENTS.md — AntiSpeak Engineering Contract

Project root: `/home/james/Documents/AppProjects/AntiSpeak`.

## Governance Documents
1. **`CODING_STANDARDS.md`** — Minimum coding quality, readability, nesting (max 2 layers), comments, constants, modularity, and security standards. Read before writing code.
2. **`SECURITY_GUIDANCE.md`** — Authentication, credential, TLS pinning, LAN isolation, and secret-handling rules (includes AntiSpeak LAN Security Addendum).

## Hard Rules (Never Break)
1. **Local by default.** Audio capture, VAD, STT (`faster-whisper`), and TTS (`piper-tts`) run locally with zero external cloud calls unless explicitly opted in.
2. **Two-plane network isolation.**
   - LAN plane (`0.0.0.0:8765`, HTTPS/WSS) rejects non-private/non-loopback IPs and requires pinned TLS + bearer token authentication.
   - Control plane (`127.0.0.1:8766`, HTTP) binds strictly to loopback; internal hook/MCP routes require `X-AntiSpeak-Hook-Token`.
3. **No secrets in logs, errors, fixtures, or plaintext.** Store key/token files with mode `0600`; hash bearer tokens on disk; encrypt Android tokens via Android Keystore `AES/GCM/NoPadding`.
4. **Max 2 layers of conditional nesting.** Use early returns, guard clauses, or helpers instead of deep `if` nesting.
5. **Clear one-liner comments & deterministic constants.** Use `Final` (Python), `const val` (Kotlin), and `const` (JS) for known fixed values (ports, sample rates, UI dimensions, colors, timeouts).
6. **Zero deprecated dependencies.** Do not use deprecated libraries (e.g., `androidx.security:security-crypto`).
7. **Official Antigravity integration only.** Use documented sidecars (`sidecar.json`), `agentapi`, lifecycle hooks (`hooks.json`), MCP stdio server, and `transcript.jsonl`. Hook scripts MUST always print `{}` to stdout, write nothing to stderr, and exit `0`.
8. **End-to-end verification.** Test the real WSS audio round-trip, hook contract, APK signature, and live server health before finishing.

## Build, Test, Run
- Setup Python env: `make setup`
- Server unit + E2E tests: `make test`
- Build Android APK: `make apk` (outputs `dist/AntiSpeak.apk`)
- Install Antigravity plugin symlink: `make install-plugin`
- Start local server: `./bin/antispeak-server`

## Directory Layout
- `server/` — Modular Python voice bridge, FastAPI LAN/loopback apps, VAD, STT, TTS, mDNS, and `agentapi` bridge.
- `server/web/` — Loopback pairing & status dashboard (no external CDNs, strict CSP).
- `plugin/` — Official Antigravity plugin (sidecar, hooks, MCP server).
- `android/` — Native Kotlin Android app with floating AntiGravity glowing wave ribbon overlay.
- `tests/` — Unit and real end-to-end WSS audio tests.
- `bin/` — Executable launcher (`antispeak-server`).
- `dist/` — Built sideloadable APK (`AntiSpeak.apk`).
