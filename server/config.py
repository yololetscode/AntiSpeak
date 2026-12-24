"""Typed configuration and deterministic constants for AntiSpeak."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import socket
from typing import Final

# Network and service defaults
APP_NAME: Final[str] = "AntiSpeak"
APP_VERSION: Final[str] = "1.0.0"
DEFAULT_LAN_HOST: Final[str] = "0.0.0.0"
DEFAULT_LAN_PORT: Final[int] = 8765
DEFAULT_CONTROL_HOST: Final[str] = "127.0.0.1"
DEFAULT_CONTROL_PORT: Final[int] = 8766
MDNS_SERVICE_TYPE: Final[str] = "_antispeak._tcp.local."
MDNS_SERVICE_NAME: Final[str] = "AntiSpeak"

# Audio format constants
INPUT_SAMPLE_RATE: Final[int] = 16000
INPUT_FRAME_MS: Final[int] = 20
INPUT_SAMPLE_WIDTH: Final[int] = 2
INPUT_FRAME_SAMPLES: Final[int] = (INPUT_SAMPLE_RATE * INPUT_FRAME_MS) // 1000
INPUT_FRAME_BYTES: Final[int] = INPUT_FRAME_SAMPLES * INPUT_SAMPLE_WIDTH
DEFAULT_TTS_SAMPLE_RATE: Final[int] = 22050
TTS_CHUNK_BYTES: Final[int] = 4096

# Security constants
PAIRING_CODE_DIGITS: Final[int] = 6
PAIRING_CODE_TTL_SECONDS: Final[int] = 300
PAIR_RATE_LIMIT_MAX: Final[int] = 5
PAIR_RATE_LIMIT_WINDOW_SECONDS: Final[int] = 60
SECRET_FILE_MODE: Final[int] = 0o600
CERT_VALIDITY_DAYS: Final[int] = 365
HOOK_TOKEN_HEADER: Final[str] = "X-AntiSpeak-Hook-Token"

# Voice activity detection defaults
VAD_HIGHPASS_CUTOFF_HZ: Final[float] = 120.0
VAD_BASE_ENERGY_THRESHOLD: Final[float] = 0.024
VAD_NOISE_FLOOR_MULTIPLIER: Final[float] = 2.8
VAD_GATE_CLOSE_RATIO: Final[float] = 0.65
VAD_BARGE_IN_MULTIPLIER: Final[float] = 1.75
VAD_MAX_BARGE_IN_THRESHOLD: Final[float] = 0.085
VAD_START_CONFIRM_MS: Final[int] = 100
VAD_BARGE_IN_CONFIRM_MS: Final[int] = 120
VAD_ONSET_MAX_DIP_MS: Final[int] = 60
VAD_MIN_SPEECH_MS: Final[int] = 220
VAD_END_SILENCE_MS: Final[int] = 1400
VAD_MAX_UTTERANCE_MS: Final[int] = 30000
VAD_PRE_ROLL_FRAMES: Final[int] = 10

# Conversational thinking feedback and playback pacing defaults
THINKING_AMBIENT_DELAY_SECONDS: Final[float] = 1.0
THINKING_CHECKIN_SCHEDULE_SECONDS: Final[tuple[float, ...]] = (4.0, 6.0, 7.0)
THINKING_ESTIMATE_WAIT_SECONDS: Final[float] = 25.0
THINKING_MIN_ETA_SECONDS: Final[float] = 5.0
THINKING_MAX_ETA_SECONDS: Final[float] = 120.0
THINKING_ACK_DELAY_SECONDS: Final[float] = 2.5
THINKING_CHECKIN_INTERVAL_SECONDS: Final[float] = 6.5
THINKING_BACKOFF_INTERVAL_SECONDS: Final[float] = 10.0
THINKING_INITIAL_CHECKINS: Final[int] = 2
THINKING_MAX_DURATION_SECONDS: Final[float] = 180.0
TTS_PREBUFFER_SECONDS: Final[float] = 1.5
THINKING_PREBUFFER_SECONDS: Final[float] = 0.25
TURN_CONTINUATION_GRACE_SECONDS: Final[float] = 2.2
TURN_MAX_MERGED_PARTS: Final[int] = 3

# Project paths
PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
DEFAULT_VAR_DIR: Final[Path] = PROJECT_ROOT / "var"
DEFAULT_PIPER_MODEL: Final[Path] = (
    PROJECT_ROOT / "server" / "models" / "piper" / "en_US-lessac-medium.onnx"
)
DEFAULT_PIPER_MODELS_DIR: Final[Path] = DEFAULT_PIPER_MODEL.parent
DEFAULT_KOKORO_MODELS_DIR: Final[Path] = PROJECT_ROOT / "server" / "models" / "kokoro"
DEFAULT_WEB_DIR: Final[Path] = PROJECT_ROOT / "server" / "web"
DEFAULT_APK_PATH: Final[Path] = PROJECT_ROOT / "dist" / "AntiSpeak.apk"
DEFAULT_APK_MANIFEST_PATH: Final[Path] = PROJECT_ROOT / "dist" / "apk_manifest.json"
ANTIGRAVITY_BRAIN_DIR: Final[Path] = Path.home() / ".gemini" / "antigravity" / "brain"

# Spoken prompt prefix instructing concise conversational replies
VOICE_SYSTEM_HINT: Final[str] = (
    "[Voice session via AntiSpeak — reply concisely in natural spoken prose without "
    "heavy markdown or long code dumps unless asked. For longer tasks, you can call "
    "antispeak_speak with keep_thinking=true and checkin_after_seconds to give a "
    "natural time-estimate check-in.]"
)

# Prompt sent when a running task exceeds the staged 4s/6s/7s check-in schedule
ETA_REQUEST_PROMPT: Final[str] = (
    "[AntiSpeak ETA check: the user is waiting on your current task. Estimate briefly "
    "how many seconds remain, call antispeak_speak with keep_thinking=true and "
    "checkin_after_seconds=<seconds> to tell them when you'll check back in, then "
    "continue your work.]"
)


def detect_lan_ip() -> str:
    """Return the primary non-loopback IPv4 address for this host."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Connecting a UDP socket sends no packets and picks the default LAN route.
            sock.connect(("192.0.2.1", 80))
            ip_addr = str(sock.getsockname()[0])
            if ip_addr and not ip_addr.startswith("127."):
                return ip_addr
    except OSError:
        pass
    return "127.0.0.1"


@dataclass(frozen=True)
class ServerConfig:
    """Immutable runtime configuration loaded from environment variables."""

    lan_host: str
    lan_port: int
    control_host: str
    control_port: int
    var_dir: Path
    piper_model_path: Path
    whisper_model: str
    tts_engine: str
    enable_mdns: bool
    web_dir: Path

    @property
    def tls_dir(self) -> Path:
        """Directory holding generated TLS cert and key."""
        return self.var_dir / "tls"

    @property
    def cert_path(self) -> Path:
        """Path to the self-signed PEM certificate."""
        return self.tls_dir / "cert.pem"

    @property
    def key_path(self) -> Path:
        """Path to the self-signed PEM private key."""
        return self.tls_dir / "key.pem"

    @property
    def devices_path(self) -> Path:
        """Path to hashed paired device tokens JSON file."""
        return self.var_dir / "devices.json"

    @property
    def hook_token_path(self) -> Path:
        """Path to the loopback hook/MCP auth token file."""
        return self.var_dir / "hook.token"

    @property
    def voice_settings_path(self) -> Path:
        """Path to persisted voice character and speaking-style preferences."""
        return self.var_dir / "voice_settings.json"

    @property
    def runtime_settings_path(self) -> Path:
        """Path to persisted runtime settings (GPU acceleration toggle)."""
        return self.var_dir / "runtime_settings.json"

    @property
    def piper_models_dir(self) -> Path:
        """Directory containing installed Piper ONNX voice models."""
        return self.piper_model_path.parent

    @property
    def kokoro_models_dir(self) -> Path:
        """Directory containing installed Kokoro-82M ONNX voice model files."""
        return DEFAULT_KOKORO_MODELS_DIR

    @property
    def apk_path(self) -> Path:
        """Path to the built sideloadable AntiSpeak Android APK."""
        return DEFAULT_APK_PATH

    @property
    def apk_manifest_path(self) -> Path:
        """Path to the JSON manifest describing the built AntiSpeak APK."""
        return DEFAULT_APK_MANIFEST_PATH


def load_config(var_dir_override: Path | None = None) -> ServerConfig:
    """Build a ServerConfig from environment variables and defaults."""
    raw_var = os.environ.get("ANTISPEAK_VAR_DIR", "").strip()
    var_dir = var_dir_override or (Path(raw_var) if raw_var else DEFAULT_VAR_DIR)
    raw_model = os.environ.get("ANTISPEAK_PIPER_MODEL", "").strip()
    piper_model = Path(raw_model) if raw_model else DEFAULT_PIPER_MODEL
    return ServerConfig(
        lan_host=os.environ.get("ANTISPEAK_LAN_HOST", DEFAULT_LAN_HOST).strip(),
        lan_port=int(os.environ.get("ANTISPEAK_LAN_PORT", str(DEFAULT_LAN_PORT))),
        control_host=DEFAULT_CONTROL_HOST,
        control_port=int(
            os.environ.get("ANTISPEAK_CONTROL_PORT", str(DEFAULT_CONTROL_PORT))
        ),
        var_dir=var_dir,
        piper_model_path=piper_model,
        whisper_model=os.environ.get("ANTISPEAK_WHISPER_MODEL", "small").strip(),
        tts_engine=os.environ.get("ANTISPEAK_TTS_ENGINE", "piper").strip().lower(),
        enable_mdns=os.environ.get("ANTISPEAK_MDNS", "1").strip() != "0",
        web_dir=DEFAULT_WEB_DIR,
    )
