"""mDNS broadcaster advertising AntiSpeak on the local LAN."""

from __future__ import annotations

import logging
import socket
from typing import Final

from server.config import MDNS_SERVICE_NAME, MDNS_SERVICE_TYPE, detect_lan_ip

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.mdns")


class LanBroadcaster:
    """Publishes _antispeak._tcp.local. via zeroconf when enabled."""

    def __init__(self, port: int, fingerprint: str, enabled: bool = True) -> None:
        self._port = port
        self._fingerprint = fingerprint
        self._enabled = enabled
        self._zeroconf = None
        self._info = None

    def start(self) -> None:
        """Register the mDNS service record on the active LAN interface."""
        if not self._enabled:
            return
        lan_ip = detect_lan_ip()
        if lan_ip == "127.0.0.1":
            LOGGER.info("Skipping mDNS advertisement (no non-loopback LAN IP found)")
            return
        try:
            from zeroconf import ServiceInfo, Zeroconf

            short_fp = self._fingerprint.replace(":", "")[:16]
            hostname = socket.gethostname().split(".")[0]
            self._info = ServiceInfo(
                type_=MDNS_SERVICE_TYPE,
                name=f"{MDNS_SERVICE_NAME}-{hostname}.{MDNS_SERVICE_TYPE}",
                addresses=[socket.inet_aton(lan_ip)],
                port=self._port,
                properties={"ver": "1", "fp": short_fp, "host": hostname},
                server=f"{hostname}.local.",
            )
            self._zeroconf = Zeroconf()
            self._zeroconf.register_service(self._info)
            LOGGER.info("Advertising %s on %s:%d", MDNS_SERVICE_TYPE, lan_ip, self._port)
        except Exception as exc:
            LOGGER.warning("mDNS advertisement unavailable: %s", exc)
            self._zeroconf = None
            self._info = None

    def stop(self) -> None:
        """Unregister the mDNS record and close zeroconf cleanly."""
        if self._zeroconf is None:
            return
        try:
            if self._info is not None:
                self._zeroconf.unregister_service(self._info)
            self._zeroconf.close()
        except Exception as exc:
            LOGGER.debug("mDNS shutdown warning: %s", exc)
        finally:
            self._zeroconf = None
            self._info = None
