import json
import os
import types
import unittest
from unittest.mock import AsyncMock, patch

from plugins_func.functions import web_search as search_module
from core.providers.tools.device_mcp import mcp_handler


class SearchCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_placeholder_key_falls_back_to_environment(self):
        conn = types.SimpleNamespace(config={
            "plugins": {"web_search": {"provider": "deepseek", "api_key": "sk-xxx"}}
        })
        provider = AsyncMock(return_value="search results")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture-working-key"}), \
             patch.object(search_module, "_search_deepseek", provider), \
             patch.object(search_module, "_search_bing", AsyncMock()) as fallback:
            await search_module.web_search(conn, "fixture query")
        self.assertEqual(provider.await_args.args[0], "fixture-working-key")
        fallback.assert_not_awaited()

    async def test_valid_explicit_key_retains_precedence(self):
        conn = types.SimpleNamespace(config={
            "plugins": {"web_search": {"provider": "deepseek", "api_key": "fixture-explicit-key"}}
        })
        provider = AsyncMock(return_value="search results")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture-environment-key"}), \
             patch.object(search_module, "_search_deepseek", provider):
            await search_module.web_search(conn, "fixture query")
        self.assertEqual(provider.await_args.args[0], "fixture-explicit-key")


class DeviceStatusTests(unittest.IsolatedAsyncioTestCase):
    async def call_status(self, status):
        client = mcp_handler.MCPClient()
        await client.add_tool({"name": "self.get_device_status", "description": "status",
                               "inputSchema": {"type": "object"}})
        await client.set_ready(True)

        class Socket:
            async def send(self, raw):
                payload = json.loads(raw)["payload"]
                if payload.get("method") == "tools/call":
                    await client.resolve_call_result(payload["id"], {
                        "content": [{"type": "text", "text": json.dumps(status)}]
                    })

        conn = types.SimpleNamespace(features={"mcp": True}, websocket=Socket())
        key = next(iter(client.tools))
        result = await mcp_handler.call_mcp_tool(conn, client, key)
        return json.loads(result)

    async def test_missing_battery_is_not_fabricated(self):
        original = {"audio_speaker": {"volume": 50}}
        self.assertEqual(await self.call_status(original), original)

    async def test_real_zero_percent_is_preserved(self):
        original = {"battery": {"level": 0, "charging": False}}
        self.assertEqual(await self.call_status(original), original)

class VisionRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def camera_call(self, refresh, fail_refresh=False):
        client = mcp_handler.MCPClient()
        client.vision_token_refresh = refresh
        await client.add_tool({"name": "self.camera.take_photo", "description": "camera",
                               "inputSchema": {"type": "object"}})
        await client.set_ready(True)
        messages = []

        class Socket:
            async def send(self, raw):
                payload = json.loads(raw)["payload"]
                messages.append(payload)
                if fail_refresh and payload.get("method") == "notifications/vision/update":
                    raise ConnectionError("fixture send failure")
                if payload.get("method") == "tools/call":
                    await client.resolve_call_result(payload["id"], {
                        "content": [{"type": "text", "text": "fixture image result"}]
                    })

        conn = types.SimpleNamespace(
            features={"mcp": True}, websocket=Socket(),
            config={"server": {"auth_key": "fixture-refresh-signing-secret-at-least-32-bytes",
                               "vision_explain": "http://example.test/mcp/vision/explain"}},
            headers={"device-id": "fixture-device"})
        result = await mcp_handler.call_mcp_tool(conn, client, next(iter(client.tools)),
                                                {"question": "fixture question"})
        return result, messages, client

    async def test_capability_refreshes_token_before_each_camera_call(self):
        from core.utils.auth import AuthToken
        result, messages, client = await self.camera_call(True)
        self.assertEqual([m["method"] for m in messages],
                         ["notifications/vision/update", "tools/call"])
        vision = messages[0]["params"]["vision"]
        self.assertEqual(vision["url"], "http://example.test/mcp/vision/explain")
        self.assertEqual(AuthToken("fixture-refresh-signing-secret-at-least-32-bytes").verify_token(vision["token"]),
                         (True, "fixture-device"))
        self.assertEqual(result, "fixture image result")

    async def test_old_device_without_refresh_capability_is_unchanged(self):
        _, messages, _ = await self.camera_call(False)
        self.assertEqual([m["method"] for m in messages], ["tools/call"])

    async def test_initialize_records_refresh_capability(self):
        client = mcp_handler.MCPClient()
        conn = types.SimpleNamespace()
        payload = {"id": 1, "result": {"capabilities": {"vision": {"tokenRefresh": True}},
                                     "serverInfo": {"name": "fixture", "version": "2.5.4"}}}
        with patch.object(mcp_handler.asyncio, "sleep", AsyncMock()), \
             patch.object(mcp_handler, "send_mcp_tools_list_request", AsyncMock()):
            await mcp_handler.handle_mcp_message(conn, client, payload)
        self.assertTrue(getattr(client, "vision_token_refresh", False))

    async def test_failed_refresh_prevents_capture(self):
        with self.assertRaises(RuntimeError):
            await self.camera_call(True, fail_refresh=True)

    async def test_mcp_debug_log_never_contains_vision_token(self):
        socket = types.SimpleNamespace(send=AsyncMock())
        conn = types.SimpleNamespace(features={"mcp": True}, websocket=socket)
        with patch.object(mcp_handler, "logger") as logger:
            await mcp_handler.send_mcp_message(conn, {
                "jsonrpc": "2.0", "method": "notifications/vision/update",
                "params": {"vision": {"token": "fixture-sensitive-token"}}})
        self.assertNotIn("fixture-sensitive-token", str(logger.mock_calls))


class VisionAuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.api.vision_handler import VisionHandler
        from core.utils.auth import AuthToken
        cls.handler = VisionHandler({"server": {"auth_key": "fixture-vision-signing-secret-at-least-32-bytes"}})
        cls.token = AuthToken("fixture-vision-signing-secret-at-least-32-bytes").generate_token("fixture-device")

    def test_test_client_name_does_not_bypass_authentication(self):
        req = types.SimpleNamespace(headers={"Client-Id": "web_test_client",
                                            "Device-Id": "fixture-device"})
        self.assertEqual(self.handler._verify_auth_token(req), (False, None))

    def test_wrong_device_header_is_rejected(self):
        req = types.SimpleNamespace(headers={"Authorization": "Bearer " + self.token,
                                            "Device-Id": "other-device"})
        self.assertEqual(self.handler._verify_auth_token(req), (False, None))

    def test_valid_device_token_is_accepted(self):
        req = types.SimpleNamespace(headers={"Authorization": "Bearer " + self.token,
                                            "Device-Id": "fixture-device"})
        self.assertEqual(self.handler._verify_auth_token(req), (True, "fixture-device"))


if __name__ == "__main__":
    unittest.main()
