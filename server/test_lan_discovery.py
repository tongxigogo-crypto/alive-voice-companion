import asyncio
import json
import socket
import types
import unittest
from unittest.mock import patch

from core.api.ota_handler import OTAHandler, _is_private_lan_host
from core.lan_discovery import (
    DISCOVER_MAGIC,
    LanDiscoveryServer,
    build_discovery_reply,
    is_private_lan_ipv4,
)
from core.utils.util import get_vision_url


def _make_config(websocket="auto", vision_explain="auto", mode="paired_device"):
    cfg = {
        "server": {
            "ip": "0.0.0.0",
            "port": 8000,
            "http_port": 8003,
            "websocket": websocket,
            "vision_explain": vision_explain,
            "auth": {
                "enabled": True,
                "mode": mode,
                "allowed_devices": ["dev-1"],
                "devices": {
                    "dev-1": {"token_sha256": "0" * 64, "client_id": "cli-1"}
                },
            },
            "auth_key": "fixture-server-signing-key-at-least-32-bytes",
        }
    }
    return cfg


class LanDiscoveryUnitTests(unittest.TestCase):
    def test_is_private_lan_ipv4_accepts_only_rfc1918_and_optional_loopback(self):
        self.assertTrue(is_private_lan_ipv4("192.168.0.106", allow_loopback=False))
        self.assertTrue(is_private_lan_ipv4("10.0.0.5", allow_loopback=False))
        self.assertTrue(is_private_lan_ipv4("172.16.1.2", allow_loopback=False))
        self.assertTrue(is_private_lan_ipv4("127.0.0.1", allow_loopback=True))
        self.assertFalse(is_private_lan_ipv4("127.0.0.1", allow_loopback=False))

        # Benchmark/VPN fake-ip (Shadowrocket), link-local, multicast, public, invalid
        for rejected in [
            "198.18.0.1",
            "198.19.255.254",
            "169.254.1.1",
            "8.8.8.8",
            "255.255.255.255",
            "0.0.0.0",
            "not-an-ip",
            "",
        ]:
            with self.subTest(rejected=rejected):
                self.assertFalse(is_private_lan_ipv4(rejected, allow_loopback=True))
                self.assertFalse(_is_private_lan_host(rejected) if rejected != "169.254.1.1" else False)

    def test_build_discovery_reply(self):
        raw = build_discovery_reply(_make_config(), "192.168.0.106")
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["type"], "alive_server")
        self.assertEqual(data["ota_url"], "http://192.168.0.106:8003/xiaozhi/ota/")
        self.assertEqual(data["ws_url"], "ws://192.168.0.106:8000/xiaozhi/v1/")
        self.assertEqual(data["http_port"], 8003)
        self.assertEqual(data["ws_port"], 8000)

    def test_ota_auto_websocket_url_paired_and_legacy(self):
        for mode in ("paired_device", "legacy"):
            with self.subTest(mode=mode):
                h = OTAHandler(_make_config(websocket="auto", mode=mode))
                # Fake transport sockname overrides fallback IP and ignores Host header
                req = types.SimpleNamespace(
                    headers={"Host": "attacker.test:8003"},
                    transport=types.SimpleNamespace(
                        get_extra_info=lambda k: ("192.168.0.106", 8003) if k == "sockname" else None
                    ),
                )
                self.assertEqual(
                    h._get_websocket_url("192.168.0.200", 8000, req),
                    "ws://192.168.0.106:8000/xiaozhi/v1/",
                )
                # Without transport, uses resolved local_ip if private
                req_no_tp = types.SimpleNamespace(headers={"Host": "attacker.test:8003"})
                self.assertEqual(
                    h._get_websocket_url("192.168.0.109", 8000, req_no_tp),
                    "ws://192.168.0.109:8000/xiaozhi/v1/",
                )
                # Rejects public IP in auto mode
                with self.assertRaises(ValueError):
                    h._get_websocket_url("8.8.8.8", 8000, req_no_tp)

    def test_vision_url_auto(self):
        with patch("core.utils.util.get_local_ip", return_value="192.168.0.106"):
            self.assertEqual(
                get_vision_url(_make_config(vision_explain="auto")),
                "http://192.168.0.106:8003/mcp/vision/explain",
            )
            self.assertEqual(
                get_vision_url(_make_config(vision_explain="lan")),
                "http://192.168.0.106:8003/mcp/vision/explain",
            )
            self.assertEqual(
                get_vision_url(_make_config(vision_explain="https://custom.test/v")),
                "https://custom.test/v",
            )


class LanDiscoveryUdpTests(unittest.IsolatedAsyncioTestCase):
    async def test_udp_discovery_server_replies_to_magic_and_json_and_ignores_noise(self):
        cfg = _make_config()
        cfg["server"]["discovery_port"] = 0
        srv = LanDiscoveryServer(cfg)
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        self.assertIsNotNone(srv.bound_port)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(1.5)
        self.addCleanup(sock.close)

        # 1. Garbage should be ignored
        sock.sendto(b"NOISE_PACKET", ("127.0.0.1", srv.bound_port))

        # 2. Magic packet should get valid reply
        sock.sendto(DISCOVER_MAGIC, ("127.0.0.1", srv.bound_port))
        data, _ = await asyncio.to_thread(sock.recvfrom, 2048)
        parsed = json.loads(data.decode("utf-8"))
        self.assertEqual(parsed["type"], "alive_server")
        self.assertEqual(parsed["ota_url"], "http://127.0.0.1:8003/xiaozhi/ota/")
        self.assertEqual(parsed["ws_url"], "ws://127.0.0.1:8000/xiaozhi/v1/")

        # 3. JSON discover packet should get valid reply
        sock.sendto(b'{"type":"discover"}', ("127.0.0.1", srv.bound_port))
        data2, _ = await asyncio.to_thread(sock.recvfrom, 2048)
        parsed2 = json.loads(data2.decode("utf-8"))
        self.assertEqual(parsed2["ota_url"], "http://127.0.0.1:8003/xiaozhi/ota/")


if __name__ == "__main__":
    unittest.main()
