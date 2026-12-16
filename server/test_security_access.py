import asyncio
import hashlib
import json
import types
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from core.auth import AuthManager, AuthenticationError
from core.websocket_server import WebSocketServer
from core.api.ota_handler import OTAHandler
from plugins_func.functions.control_computer import control_computer

TOKEN = "fixture-private-device-credential-at-least-32-bytes"
DEVICE = "fixture-device"
CLIENT = "fixture-client"

def config(paired=True):
    auth = {"enabled": True, "allowed_devices": [DEVICE]}
    if paired:
        auth.update(mode="paired_device", devices={
            DEVICE: {"token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(), "client_id": CLIENT}
        })
    return {"server": {"auth": auth, "auth_key": "fixture-server-signing-key-at-least-32-bytes",
                       "websocket": "wss://example.test/xiaozhi/v1/", "port": 8000, "http_port": 8003}}

def server(cfg=None):
    s = WebSocketServer.__new__(WebSocketServer)
    s.config = cfg or config()
    s.auth_enable = s.config["server"]["auth"]["enabled"]
    s.allowed_devices = set(s.config["server"]["auth"].get("allowed_devices", []))
    s.auth = AuthManager(s.config["server"]["auth_key"])
    s.logger = MagicMock()
    s.active_connection_lock = asyncio.Lock()
    s.active_device_id = DEVICE
    s.active_websocket = types.SimpleNamespace(closed=False, close=AsyncMock())
    s.active_handler = None
    return s

def socket(token=None, device=DEVICE, client=CLIENT):
    h = {"device-id": device, "client-id": client}
    if token is not None: h["authorization"] = "Bearer " + token
    return types.SimpleNamespace(request=types.SimpleNamespace(headers=h, path="/xiaozhi/v1/"),
                                 send=AsyncMock(), close=AsyncMock())

class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_known_mac_without_token_denied(self):
        with self.assertRaises(AuthenticationError):
            await server()._handle_auth(socket())

    async def test_valid_paired_token_returns_verified_identity(self):
        self.assertEqual(await server()._handle_auth(socket(TOKEN)), DEVICE)

    async def test_invalid_token_unknown_device_and_wrong_client_denied(self):
        for args in [(TOKEN+"x", DEVICE, CLIENT), (TOKEN, "unknown", CLIENT),
                     (TOKEN, DEVICE, "wrong"), ("", DEVICE, CLIENT)]:
            with self.subTest(args=args):
                with self.assertRaises(AuthenticationError):
                    await server()._handle_auth(socket(*args))

    async def test_paired_disabled_or_missing_policy_fails_closed(self):
        for auth in [{"enabled":False,"mode":"paired_device","devices":{}},
                     {"enabled":True,"mode":"paired_device","devices":{}},
                     {"enabled":True,"mode":"unsupported"}]:
            c=config();c["server"]["auth"]=auth
            with self.assertRaises(AuthenticationError):
                await server(c)._handle_auth(socket(TOKEN))

    async def test_legacy_allowlist_requires_token_and_rejects_unlisted(self):
        s=server(config(False))
        with self.assertRaises(AuthenticationError): await s._handle_auth(socket())
        valid=s.auth.generate_token(CLIENT, DEVICE)
        self.assertEqual(await s._handle_auth(socket(valid)), DEVICE)
        with self.assertRaises(AuthenticationError):
            await s._handle_auth(socket(s.auth.generate_token(CLIENT,"unknown"),"unknown"))

    async def test_rejected_spoof_cannot_evict_active_connection(self):
        s=server();old=s.active_websocket
        with patch("core.websocket_server.ConnectionHandler") as handler:
            await s._handle_connection(socket("forged"))
        old.close.assert_not_awaited()
        self.assertIs(s.active_websocket,old)
        handler.assert_not_called()

    async def test_verified_identity_reaches_handler(self):
        s=server();s.config["server"]["device_concurrency"]="multi_device"
        conn=types.SimpleNamespace(handle_connection=AsyncMock())
        s._vad=s._asr=s._llm=s._memory=s._intent=None
        with patch("core.websocket_server.ConnectionHandler", return_value=conn):
            await s._handle_connection(socket(TOKEN))
        self.assertEqual(conn.authenticated_device_id,DEVICE)

class OtaTests(unittest.IsolatedAsyncioTestCase):
    async def request(self,device):
        h=OTAHandler(config())
        h._refresh_bin_cache_if_needed=lambda:None
        req=types.SimpleNamespace(headers={"device-id":device,"client-id":CLIENT,"Host":"attacker.test"},
                                  method="POST",text=AsyncMock(return_value="{}"))
        return await h.handle_post(req)

    async def test_public_paired_metadata_never_mints_token(self):
        r=await self.request(DEVICE)
        self.assertEqual(r.status,200)
        data=json.loads(r.text)
        self.assertNotIn("token",data["websocket"])
        self.assertEqual(data["websocket"]["url"],"wss://example.test/xiaozhi/v1/")

    async def test_unregistered_device_metadata_rejected(self):
        self.assertEqual((await self.request("unknown")).status,403)

    async def test_paired_mode_does_not_issue_mqtt_credentials(self):
        c=config();c["server"].update(mqtt_gateway="mqtt.example.test", mqtt_signature_key="fixture-only")
        h=OTAHandler(c);h._refresh_bin_cache_if_needed=lambda:None
        req=types.SimpleNamespace(headers={"device-id":DEVICE,"client-id":CLIENT,"Host":"attacker.test"},
                                  method="POST",text=AsyncMock(return_value="{}"))
        data=json.loads((await h.handle_post(req)).text)
        self.assertNotIn("mqtt",data)
        self.assertNotIn("token",data["websocket"])

    async def test_legacy_unlisted_device_cannot_obtain_token(self):
        h=OTAHandler(config(False))
        req=types.SimpleNamespace(headers={"device-id":"unknown","client-id":CLIENT},
                                  method="POST",text=AsyncMock(return_value="{}"))
        self.assertEqual((await h.handle_post(req)).status,403)

    async def test_private_request_values_not_logged(self):
        h=OTAHandler(config());h._refresh_bin_cache_if_needed=lambda:None
        req=types.SimpleNamespace(headers={"device-id":DEVICE,"client-id":CLIENT,
                                          "Authorization":"Bearer "+TOKEN},
                                  method="POST",text=AsyncMock(return_value=json.dumps({"private":TOKEN})))
        with patch.object(h,"logger") as logger:
            await h.handle_post(req)
        self.assertNotIn(TOKEN,str(logger.mock_calls))

    def test_explicit_wss_precedes_host_inference(self):
        h=OTAHandler(config())
        req=types.SimpleNamespace(headers={"Host":"attacker.test"})
        self.assertEqual(h._get_websocket_url("127.0.0.1",8000,req),"wss://example.test/xiaozhi/v1/")

class ComputerTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_authenticated_context_cannot_run_or_queue(self):
        conn=types.SimpleNamespace(headers={"device-id":DEVICE})
        with patch("plugins_func.functions.control_computer.subprocess.run") as run:
            await control_computer(conn,"system_status")
            await control_computer(conn,"open_app","Calculator",False)
        run.assert_not_called()
        self.assertFalse(hasattr(conn,"pending_action"))

    async def test_wrong_authenticated_identity_denied(self):
        conn=types.SimpleNamespace(headers={"device-id":DEVICE},authenticated_device_id="other")
        with patch("plugins_func.functions.control_computer._get_system_status") as status:
            await control_computer(conn,"system_status")
        status.assert_not_called()

    async def test_authenticated_device_still_requires_confirmation(self):
        conn=types.SimpleNamespace(headers={"device-id":DEVICE},authenticated_device_id=DEVICE)
        with patch("plugins_func.functions.control_computer.subprocess.run") as run:
            response=await control_computer(conn,"open_app","Calculator",False)
        run.assert_not_called()
        self.assertEqual(conn.pending_action["action"],"open_app")
        self.assertIn("确认",response.result)

class RealHeaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_headers_are_mutable(self):
        from websockets.datastructures import Headers
        headers=Headers([("Device-ID",DEVICE)])
        headers["Client-ID"]=CLIENT
        self.assertEqual(headers["client-id"],CLIENT)

    async def test_native_mixed_case_headers_reach_handler(self):
        from websockets.datastructures import Headers
        c=config();c["server"]["device_concurrency"]="multi_device"
        s=server(c);s._vad=s._asr=s._llm=s._memory=s._intent=None
        ws=socket();ws.request.headers=Headers([
            ("Device-ID",DEVICE),("Client-ID",CLIENT),("Authorization","Bearer "+TOKEN)])
        conn=types.SimpleNamespace(handle_connection=AsyncMock())
        with patch("core.websocket_server.ConnectionHandler",return_value=conn) as handler:
            await s._handle_connection(ws)
        handler.assert_called_once()
        self.assertEqual(conn.authenticated_device_id,DEVICE)
        self.assertEqual(dict(ws.request.headers)["device-id"],DEVICE)

    async def test_concurrency_uses_verified_identity(self):
        s=server();s._vad=s._asr=s._llm=s._memory=s._intent=None
        old=s.active_websocket;ws=socket(TOKEN,device="untrusted-raw-id")
        conn=types.SimpleNamespace(handle_connection=AsyncMock())
        with patch.object(s,"_handle_auth",AsyncMock(return_value=DEVICE)), \
             patch("core.websocket_server.ConnectionHandler",return_value=conn):
            await s._handle_connection(ws)
        old.close.assert_awaited_once()
        conn.handle_connection.assert_awaited_once()

    async def test_credentials_in_url_rejected_without_eviction(self):
        for paired in [True,False]:
            s=server(config(paired));old=s.active_websocket;ws=socket(TOKEN)
            ws.request.path="/xiaozhi/v1/?device-id="+DEVICE+"&authorization="+TOKEN
            await s._handle_connection(ws)
            old.close.assert_not_awaited()

    async def test_legacy_query_identity_uses_header_credential(self):
        from websockets.datastructures import Headers
        c=config(False);c["server"]["device_concurrency"]="multi_device"
        s=server(c);s._vad=s._asr=s._llm=s._memory=s._intent=None
        ws=socket();ws.request.headers=Headers({"Authorization":"Bearer "+s.auth.generate_token(CLIENT,DEVICE)})
        ws.request.path="/xiaozhi/v1/?device-id="+DEVICE+"&client-id="+CLIENT
        conn=types.SimpleNamespace(handle_connection=AsyncMock())
        with patch("core.websocket_server.ConnectionHandler",return_value=conn):
            await s._handle_connection(ws)
        conn.handle_connection.assert_awaited_once()
        self.assertEqual(conn.authenticated_device_id,DEVICE)

    async def test_duplicate_headers_are_rejected_without_eviction(self):
        from websockets.datastructures import Headers
        s=server();old=s.active_websocket;ws=socket()
        ws.request.headers=Headers([("Device-ID",DEVICE),("Client-ID",CLIENT),
                                    ("Authorization","Bearer "+TOKEN),
                                    ("Authorization","Bearer forged")])
        await s._handle_connection(ws)
        old.close.assert_not_awaited()
        ws.close.assert_awaited()

class ReviewOtaTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self,c,authorization=None):
        headers={"device-id":DEVICE,"client-id":CLIENT}
        if authorization:headers["authorization"]="Bearer "+authorization
        h=OTAHandler(c);h._refresh_bin_cache_if_needed=lambda:None
        req=types.SimpleNamespace(headers=headers,method="POST",text=AsyncMock(return_value="{}"))
        return await h.handle_post(req)

    async def test_unknown_mode_denied_without_token(self):
        c=config();c["server"]["auth"]["mode"]="typo"
        r=await self.invoke(c)
        self.assertEqual(r.status,503);self.assertNotIn("token",json.loads(r.text))

    async def test_legacy_known_mac_without_credential_cannot_mint(self):
        r=await self.invoke(config(False))
        self.assertEqual(r.status,401);self.assertNotIn("token",json.loads(r.text))

    async def test_legacy_existing_credential_can_renew(self):
        c=config(False);auth=AuthManager(c["server"]["auth_key"])
        r=await self.invoke(c,auth.generate_token(CLIENT,DEVICE))
        self.assertEqual(r.status,200)
        token=json.loads(r.text)["websocket"]["token"]
        self.assertTrue(auth.verify_token(token,CLIENT,DEVICE))

    async def test_empty_legacy_allowlist_still_requires_credential(self):
        c=config(False);c["server"]["auth"]["allowed_devices"]=[]
        self.assertEqual((await self.invoke(c)).status,401)

    def test_host_cannot_select_endpoint(self):
        c=config(False);c["server"]["websocket"]="ws://trusted.example.test:8000/xiaozhi/v1/"
        h=OTAHandler(c);req=types.SimpleNamespace(headers={"Host":"attacker.example"})
        self.assertEqual(h._get_websocket_url("127.0.0.1",8000,req),c["server"]["websocket"])

class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_true_does_not_bypass_pending_match_or_expiry(self):
        for pending in [None,{"action":"open_url","target":"Calculator","time":time.time()},
                        {"action":"open_app","target":"OtherApp","time":time.time()},
                        {"action":"open_app","target":"Calculator","time":time.time()-121}]:
            c=types.SimpleNamespace(headers={"device-id":DEVICE},authenticated_device_id=DEVICE)
            if pending:c.pending_action=pending
            with patch("plugins_func.functions.control_computer.subprocess.run") as run:
                await control_computer(c,"open_app","Calculator",True)
            run.assert_not_called()

class DelimiterTests(unittest.TestCase):
    def test_legacy_delimiter_collision_rejected(self):
        auth=AuthManager("fixture-signing-key-at-least-32-bytes")
        for client,device in [("a|b","c"),("a","b|c")]:
            with self.assertRaises(ValueError):auth.generate_token(client,device)

class HeaderLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_never_logs_header_values(self):
        from core.connection import ConnectionHandler
        c=ConnectionHandler.__new__(ConnectionHandler)
        c.logger=MagicMock()
        c._save_and_close=AsyncMock()
        # Stop after header handling without starting tasks or audio.
        ws=types.SimpleNamespace(
            request=types.SimpleNamespace(headers={
                "authorization":"Bearer "+TOKEN,
                "cookie":"fixture-cookie-secret",
                "x-private-key":"fixture-custom-secret",
                "device-id":DEVICE}, path=None),
            remote_address=("127.0.0.1",1234))
        await c.handle_connection(ws)
        logged=str(c.logger.mock_calls)
        for secret in [TOKEN,"fixture-cookie-secret","fixture-custom-secret"]:
            self.assertNotIn(secret,logged)
        self.assertIn("authorization",logged)

class SignatureTests(unittest.TestCase):
    def test_future_signed_token_rejected(self):
        a=AuthManager("fixture-signing-key-at-least-32-bytes")
        with patch("core.auth.time.time",return_value=10000):
            token=a.generate_token(CLIENT,DEVICE)
        with patch("core.auth.time.time",return_value=1000):
            self.assertFalse(a.verify_token(token,CLIENT,DEVICE))

if __name__=="__main__":unittest.main()
