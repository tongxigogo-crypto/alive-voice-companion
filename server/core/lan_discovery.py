"""Zero-config LAN UDP auto-discovery responder for alive-voice-companion."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from typing import Optional

from config.logger import setup_logging
from core.utils.util import get_local_ip

TAG = __name__


def _get_logger():
    try:
        return setup_logging().bind(tag=TAG)
    except FileNotFoundError:
        import logging

        return logging.getLogger(TAG)

DEFAULT_DISCOVERY_PORT = 8004
DISCOVER_MAGIC = b"ALIVE_DISCOVER"

_RFC1918_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


def is_private_lan_ipv4(ip_str: str, allow_loopback: bool = True) -> bool:
    """Return True only for RFC1918 LAN IPv4 addresses (and optionally 127.0.0.0/8)."""
    if not ip_str or not isinstance(ip_str, str):
        return False
    host = ip_str.strip().strip("[]")
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    if addr.is_loopback:
        return allow_loopback
    return any(addr in net for net in _RFC1918_NETS)


def resolve_lan_ip_for_peer(peer_ip: str) -> str:
    """Resolve the local IPv4 address on the interface that routes to peer_ip."""
    if is_private_lan_ipv4(peer_ip, allow_loopback=True):
        if peer_ip.startswith("127."):
            return "127.0.0.1"
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((peer_ip, 9))
            local_ip = sock.getsockname()[0]
            if is_private_lan_ipv4(local_ip, allow_loopback=False):
                return local_ip
        except OSError:
            pass
        finally:
            if sock is not None:
                sock.close()

    fallback = get_local_ip()
    if is_private_lan_ipv4(fallback, allow_loopback=False):
        return fallback
    return ""


def build_discovery_reply(config: dict, lan_ip: str) -> bytes:
    """Build compact JSON discovery response containing live OTA and WebSocket URLs."""
    server_cfg = config.get("server", {}) if isinstance(config, dict) else {}
    http_port = int(server_cfg.get("http_port", 8003))
    ws_port = int(server_cfg.get("port", 8000))
    payload = {
        "type": "alive_server",
        "ota_url": f"http://{lan_ip}:{http_port}/xiaozhi/ota/",
        "ws_url": f"ws://{lan_ip}:{ws_port}/xiaozhi/v1/",
        "http_port": http_port,
        "ws_port": ws_port,
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _is_discover_request(data: bytes) -> bool:
    if not data:
        return False
    stripped = data.strip()
    if stripped.startswith(DISCOVER_MAGIC):
        return True
    if stripped.startswith(b"{"):
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return isinstance(obj, dict) and obj.get("type") == "discover"
    return False


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: "LanDiscoveryServer"):
        self.server = server
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr) -> None:
        if self.transport is None or not addr or not isinstance(addr[0], str):
            return
        peer_ip = addr[0]
        if not is_private_lan_ipv4(peer_ip, allow_loopback=True):
            return
        if not _is_discover_request(data):
            return

        lan_ip = resolve_lan_ip_for_peer(peer_ip)
        if not is_private_lan_ipv4(lan_ip, allow_loopback=peer_ip.startswith("127.")):
            return

        reply = build_discovery_reply(self.server.config, lan_ip)
        self.transport.sendto(reply, addr)
        _get_logger().info(f"LAN发现应答: peer={peer_ip} -> lan_ip={lan_ip}")


class LanDiscoveryServer:
    """Asyncio UDP responder allowing ESP32 clients to find dynamic server IPs on LAN."""

    def __init__(self, config: dict):
        self.config = config
        server_cfg = config.get("server", {}) if isinstance(config, dict) else {}
        self.enabled = bool(server_cfg.get("discovery_enabled", True))
        self.port = int(server_cfg.get("discovery_port", DEFAULT_DISCOVERY_PORT))
        self.bound_port: Optional[int] = None
        self._transport: Optional[asyncio.DatagramTransport] = None

    async def start(self) -> None:
        if not self.enabled or self.port < 0:
            return
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", self.port))
            sock.setblocking(False)
            loop = asyncio.get_running_loop()
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DiscoveryProtocol(self),
                sock=sock,
            )
            self._transport = transport  # type: ignore[assignment]
            sock = None  # ownership transferred to asyncio transport
            sockname = self._transport.get_extra_info("sockname")
            if isinstance(sockname, (tuple, list)) and len(sockname) >= 2:
                self.bound_port = int(sockname[1])
            _get_logger().info(
                f"LAN自动发现UDP已启动: 0.0.0.0:{self.bound_port or self.port}"
            )
        except OSError as exc:
            _get_logger().warning(f"LAN自动发现UDP启动失败（已跳过）: {exc}")
            if sock is not None:
                sock.close()

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
