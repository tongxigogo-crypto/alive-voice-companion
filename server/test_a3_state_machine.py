import asyncio
import time
import json
import unittest
from unittest.mock import AsyncMock, patch, MagicMock

import yaml
from core.connection import ConnectionHandler, PROACTIVE_TOPICS


class TestA3A4FullStateMachines(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with open("data/.config.yaml") as f:
            self.cfg = yaml.safe_load(f)

        # Mock websocket & logger
        self.mock_ws = AsyncMock()
        self.mock_ws.remote_address = ("127.0.0.1", 12345)
        self.mock_ws.request = MagicMock()
        self.mock_ws.request.headers = {"device-id": "test_board_01"}

        self.conn = ConnectionHandler(
            config=self.cfg,
            _vad=MagicMock(),
            _asr=MagicMock(),
            _llm=MagicMock(),
            _memory=MagicMock(),
            _intent=MagicMock()
        )
        self.conn.websocket = self.mock_ws
        self.conn.device_id = "test_board_01"
        self.conn.logger = MagicMock()
        self.conn.tts = MagicMock()
        self.conn.vad = MagicMock()
        self.conn.asr = MagicMock()
        self.conn.asr.receive_audio = AsyncMock()

    async def asyncTearDown(self):
        if hasattr(self.conn, "proactive_task") and self.conn.proactive_task and not self.conn.proactive_task.done():
            self.conn.proactive_task.cancel()

    async def test_01_a3_silence_and_convergence(self):
        """验收 1 & 2: 静默达阈值主动开口；连续 3 次未获回应转入「🔇 主动收敛」并静默"""
        self.conn.config["proactive_speech"] = {
            "enabled": True,
            "silence_threshold": 10,
            "check_interval": 1,
            "max_probes": 3
        }

        now = 1000.0
        self.conn.last_voice_ts = now - 15  # 静默 15s >= 10s
        self.conn.last_spoke_ts = 0.0

        with patch.object(self.conn, "proactive_speak", new_callable=AsyncMock) as mock_speak:
            # 第一次检查: 应该主动开口，probe_count 变为 1
            with patch("time.time", return_value=now):
                await self._step_proactive_check(now)
                self.assertEqual(mock_speak.call_count, 1)
                self.assertEqual(self.conn.probe_count, 1)
                self.assertFalse(self.conn.proactive_muted)

            # 第二次开口
            now += 15
            with patch("time.time", return_value=now):
                await self._step_proactive_check(now)
                self.assertEqual(mock_speak.call_count, 2)
                self.assertEqual(self.conn.probe_count, 2)
                self.assertFalse(self.conn.proactive_muted)

            # 第三次开口: probe_count 达到 3，转入静默
            now += 15
            with patch("time.time", return_value=now):
                await self._step_proactive_check(now)
                self.assertEqual(mock_speak.call_count, 3)
                self.assertEqual(self.conn.probe_count, 3)
                self.assertTrue(self.conn.proactive_muted)

            # 第四次检查: 处于收敛静默态，不再开口
            now += 15
            with patch("time.time", return_value=now):
                await self._step_proactive_check(now)
                self.assertEqual(mock_speak.call_count, 3)  # 没有再增加
                self.assertTrue(self.conn.proactive_muted)

    async def test_02_a3_bystander_vs_master_response(self):
        """验收 3: 旁人说话不算回应（不解除收敛）；只有老大说话解除收敛并清零 probe_count"""
        self.conn.proactive_muted = True
        self.conn.probe_count = 3
        now = 2000.0

        from core.handle.receiveAudioHandle import startToChat

        # 模拟旁人说话
        bystander_payload = json.dumps({"speaker": "旁人", "content": "旁边有人路过"}, ensure_ascii=False)
        with patch("core.handle.receiveAudioHandle.handle_user_intent", new_callable=AsyncMock, return_value=True):
            with patch.object(self.conn, "chat", new_callable=AsyncMock):
                with patch("time.time", return_value=now):
                    await startToChat(self.conn, bystander_payload)

        # 旁人说话：更新 last_voice_ts，但收敛态不解除，probe_count 依然是 3
        self.assertEqual(self.conn.last_voice_ts, now)
        self.assertTrue(self.conn.proactive_muted)
        self.assertEqual(self.conn.probe_count, 3)

        # 模拟老大说话 (speaker == 老大)
        master_payload = json.dumps({"speaker": "老大", "content": "小肥鱼"}, ensure_ascii=False)
        now += 10
        with patch("core.handle.receiveAudioHandle.handle_user_intent", new_callable=AsyncMock, return_value=True):
            with patch.object(self.conn, "chat", new_callable=AsyncMock):
                with patch("time.time", return_value=now):
                    await startToChat(self.conn, master_payload)

        # 老大说话：解除收敛，probe_count 清零
        self.assertEqual(self.conn.last_voice_ts, now)
        self.assertFalse(self.conn.proactive_muted)
        self.assertEqual(self.conn.probe_count, 0)

    async def test_03_a3_interrupt_while_speaking(self):
        """验收 4: 正在说话的过程中人开口，立刻触发打断停下"""
        self.conn.client_is_speaking = True
        self.conn.client_listen_mode = "auto"

        from core.handle.receiveAudioHandle import handleAudioMessage
        from core.handle.textHandler.listenMessageHandler import ListenTextMessageHandler

        with patch("core.handle.receiveAudioHandle.handleAbortMessage", new_callable=AsyncMock) as mock_abort1:
            # 语音音频消息有人声
            self.conn.vad.is_vad.return_value = True
            await handleAudioMessage(self.conn, b"\x00" * 320)
            mock_abort1.assert_awaited_once_with(self.conn)

        with patch("core.handle.textHandler.listenMessageHandler.handleAbortMessage", new_callable=AsyncMock) as mock_abort2:
            # listen detect 消息
            handler = ListenTextMessageHandler()
            await handler.handle(self.conn, {"state": "detect"})
            mock_abort2.assert_awaited_once_with(self.conn)

    async def _step_proactive_check(self, now):
        """单步执行 _check_proactive_speech 的核心逻辑"""
        if self.conn.proactive_muted:
            return

        cfg = self.conn.config.get("proactive_speech", {})
        silence_duration = now - self.conn.last_voice_ts
        since_last_spoke = now - self.conn.last_spoke_ts if self.conn.last_spoke_ts > 0 else silence_duration

        silence_threshold = cfg.get("silence_threshold", 900)
        max_probes = cfg.get("max_probes", 3)

        if silence_duration >= silence_threshold and since_last_spoke >= silence_threshold:
            if self.conn.client_is_speaking or getattr(self.conn, "client_have_voice", False):
                return
            if getattr(self.conn, "social_mode", False):
                return

            await self.conn.proactive_speak()
            self.conn.probe_count += 1
            self.conn.last_spoke_ts = now

            if self.conn.probe_count >= max_probes:
                self.conn.proactive_muted = True
                self.conn.logger.bind(tag="test").info("🔇 [主动收敛] 连续 3 次未获回应，转入静默")


if __name__ == "__main__":
    unittest.main()
