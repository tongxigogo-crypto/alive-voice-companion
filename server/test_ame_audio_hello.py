import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from core.handle.helloHandle import handleHelloMessage


class HelloSampleRate(unittest.IsolatedAsyncioTestCase):
    async def test_capture_does_not_override_output(self):
        for rate in (16000, 24000):
            uplink = dict(format="opus", sample_rate=16000, channels=1, frame_duration=60)
            welcome = dict(type="hello", audio_params=dict(sample_rate=rate))
            conn = SimpleNamespace(sample_rate=rate, logger=MagicMock(),
                                   welcome_msg=welcome, websocket=SimpleNamespace(send=AsyncMock()))
            await handleHelloMessage(conn, {"audio_params": uplink})
            packet = json.loads(conn.websocket.send.await_args.args[0])
            self.assertEqual(packet["audio_params"], dict(uplink, sample_rate=rate))
            self.assertEqual(welcome["audio_params"], {"sample_rate": rate})
            self.assertEqual(uplink["sample_rate"], 16000)
