# Security Policy

## Supported Versions

Only the latest beta release and `master` branch currently receive security updates.

| Version | Supported |
| ------- | --------- |
| Beta `v1.4.0` (`master`) | :white_check_mark: |
| Older versions | :x: |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, use GitHub's **Private Vulnerability Reporting**:

1. Go to the [Security tab](https://github.com/yololetscode/AntiSpeak/security) of this repository.
2. Select **Report a vulnerability** (under Security Advisories).
3. Include a description of the issue, steps to reproduce, and any relevant logs or environment details (with tokens/secrets redacted).

Reports go privately to the repository maintainer (`yololetscode`). GitHub notifies the maintainer directly without exposing a personal email address.

For non-security bugs or feature requests, please open a standard [GitHub Issue](https://github.com/yololetscode/AntiSpeak/issues).

## Security Architecture

AntiSpeak is designed as a local-first tool with the following boundaries:

- **Local-First Audio & Speech**: Audio capture, speech-to-text, and text-to-speech (Piper) run locally on your machine rather than being uploaded to a third-party cloud service by default.
- **API Separation**: The LAN WebSocket server (used by the Android app over your local network) and the loopback control API are strictly separated.
- **Credential Storage**: The Android app stores authentication tokens using Android Keystore-backed storage.
- **Network Exposure**: AntiSpeak is intended for trusted local networks (LAN). Do not expose the voice bridge server directly to the public internet without additional authentication and transport security (such as a VPN or reverse proxy with TLS).
