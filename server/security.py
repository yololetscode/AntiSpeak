"""TLS certificate generation, LAN CIDR filtering, pairing codes, and token store."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Final

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from server.config import (
    CERT_VALIDITY_DAYS,
    PAIRING_CODE_DIGITS,
    PAIRING_CODE_TTL_SECONDS,
    PAIR_RATE_LIMIT_MAX,
    PAIR_RATE_LIMIT_WINDOW_SECONDS,
    SECRET_FILE_MODE,
    detect_lan_ip,
)

PRIVATE_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_allowed_lan_ip(raw_ip: str | None) -> bool:
    """Return True only when client IP is loopback or RFC1918/private LAN."""
    if not raw_ip:
        return False
    cleaned = raw_ip.strip()
    if cleaned.startswith("::ffff:"):
        cleaned = cleaned.removeprefix("::ffff:")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return any(addr in network for network in PRIVATE_NETWORKS)


def _write_secret_file(path: Path, data: bytes) -> None:
    """Atomically write sensitive data with restrictive 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SECRET_FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    finally:
        if tmp_path.exists():
            os.replace(tmp_path, path)
            os.chmod(path, SECRET_FILE_MODE)


def compute_cert_fingerprint(cert_path: Path) -> str:
    """Return uppercase colon-separated SHA-256 fingerprint of a PEM certificate."""
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    digest = cert.fingerprint(hashes.SHA256()).hex().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _build_san_entries(lan_ip: str) -> list[x509.GeneralName]:
    """Build Subject Alternative Names covering loopback, hostname, and LAN IP."""
    entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.DNSName(socket.gethostname()),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        x509.IPAddress(ipaddress.ip_address("::1")),
    ]
    if lan_ip != "127.0.0.1":
        entries.append(x509.IPAddress(ipaddress.ip_address(lan_ip)))
    return entries


def ensure_tls_certificate(cert_path: Path, key_path: Path) -> str:
    """Create a self-signed ECDSA TLS certificate if missing and return its fingerprint."""
    if cert_path.exists() and key_path.exists():
        return compute_cert_fingerprint(cert_path)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    private_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AntiSpeak LAN")])
    lan_ip = detect_lan_ip()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=CERT_VALIDITY_DAYS))
        .add_extension(x509.SubjectAlternativeName(_build_san_entries(lan_ip)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )
    key_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    _write_secret_file(key_path, key_bytes)
    _write_secret_file(cert_path, cert_bytes)
    return compute_cert_fingerprint(cert_path)


def ensure_hook_token(token_path: Path) -> str:
    """Load or generate the loopback internal hook/MCP auth token."""
    if token_path.exists():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    _write_secret_file(token_path, token.encode("utf-8"))
    return token


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of a bearer token for safe storage."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class PairingCodeState:
    """Active one-time pairing code and expiration timestamp."""

    code: str
    expires_at: float


class PairRateLimiter:
    """Sliding-window rate limiter keyed by client IP address."""

    def __init__(
        self,
        max_attempts: int = PAIR_RATE_LIMIT_MAX,
        window_seconds: int = PAIR_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, client_ip: str) -> bool:
        """Record an attempt and return True if within the rate limit."""
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._attempts[client_ip]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_attempts:
                return False
            bucket.append(now)
            return True


class SecurityManager:
    """Manages pairing codes, paired device bearer tokens, and rate limiting."""

    def __init__(self, devices_path: Path, hook_token_path: Path) -> None:
        self._devices_path = devices_path
        self._hook_token = ensure_hook_token(hook_token_path)
        self._lock = threading.Lock()
        self._rate_limiter = PairRateLimiter()
        self._devices: list[dict[str, Any]] = self._load_devices()
        self._pairing = self._generate_pairing_state()

    def _generate_pairing_state(self) -> PairingCodeState:
        """Generate a random numeric pairing code with bounded TTL."""
        upper = 10**PAIRING_CODE_DIGITS
        raw_num = secrets.randbelow(upper)
        code = f"{raw_num:0{PAIRING_CODE_DIGITS}d}"
        return PairingCodeState(code=code, expires_at=time.time() + PAIRING_CODE_TTL_SECONDS)

    def _load_devices(self) -> list[dict[str, Any]]:
        """Read paired device records from disk or return an empty list."""
        if not self._devices_path.exists():
            return []
        try:
            raw = json.loads(self._devices_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _save_devices(self) -> None:
        """Persist hashed device records atomically with 0600 permissions."""
        payload = json.dumps(self._devices, indent=2).encode("utf-8")
        _write_secret_file(self._devices_path, payload)

    @property
    def hook_token(self) -> str:
        """Return the internal loopback hook token."""
        return self._hook_token

    def verify_hook_token(self, provided: str | None) -> bool:
        """Verify X-AntiSpeak-Hook-Token in constant time."""
        if not provided:
            return False
        return hmac.compare_digest(provided, self._hook_token)

    def get_pairing_info(self) -> dict[str, Any]:
        """Return the active pairing code, rotating automatically when expired."""
        with self._lock:
            if time.time() >= self._pairing.expires_at:
                self._pairing = self._generate_pairing_state()
            remaining = max(0, int(self._pairing.expires_at - time.time()))
            return {
                "code": self._pairing.code,
                "expiresInSeconds": remaining,
                "pairedDeviceCount": len(self._devices),
            }

    def rotate_pairing_code(self) -> dict[str, Any]:
        """Force generation of a fresh 6-digit pairing code."""
        with self._lock:
            self._pairing = self._generate_pairing_state()
            return {
                "code": self._pairing.code,
                "expiresInSeconds": PAIRING_CODE_TTL_SECONDS,
                "pairedDeviceCount": len(self._devices),
            }

    def pair_device(self, client_ip: str, code: str, device_name: str) -> str | None:
        """Validate pairing code and issue a new bearer token, or return None."""
        if not self._rate_limiter.allow(client_ip):
            raise PermissionError("rate_limited")
        cleaned_code = code.strip()
        with self._lock:
            if time.time() >= self._pairing.expires_at:
                return None
            if not hmac.compare_digest(cleaned_code, self._pairing.code):
                return None
            token = secrets.token_urlsafe(32)
            record = {
                "id": secrets.token_hex(6),
                "name": (device_name or "Android Phone").strip()[:64],
                "tokenHash": hash_token(token),
                "pairedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            self._devices.append(record)
            self._save_devices()
            # Rotate immediately so a code cannot be reused.
            self._pairing = self._generate_pairing_state()
            return token

    def verify_bearer_token(self, token: str | None) -> dict[str, Any] | None:
        """Return the matching device record for a bearer token, or None."""
        if not token:
            return None
        candidate_hash = hash_token(token.strip())
        with self._lock:
            for device in self._devices:
                stored_hash = str(device.get("tokenHash", ""))
                if stored_hash and hmac.compare_digest(candidate_hash, stored_hash):
                    return {"id": device.get("id"), "name": device.get("name")}
        return None
