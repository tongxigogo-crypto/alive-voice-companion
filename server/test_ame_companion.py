"""Offline companion acceptance. Fixtures never read real conversation data."""
import asyncio
import datetime as dt
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.providers.llm.openai.openai import LLMProvider as OpenAILLM
from core.providers.tts.doubao_v3 import TTSProvider as DoubaoTTS
from core.utils import memory_obsidian
from core.utils.ame_activity import ProactiveBudget, window
from core.utils.autonomous_explorer import is_quiet_hours
from core.utils.stream_gate import GateStream, strip_control_tags
from core.utils.textUtils import AME_CORE_EMOTIONS
from test_stream_gate_and_timeout import connection


class Companion(unittest.TestCase):
    def test_persona_restores_2d_identity_and_no_12356(self):
        persona = Path("ame-companion.txt").read_text(encoding="utf-8")
        tmpl = Path("ame-template.txt").read_text(encoding="utf-8")
        self.assertNotIn("由 AI 驱动", persona)
        self.assertNotIn("12356", persona)
        self.assertIn("坚决不承认自己是 AI", persona)
        self.assertIn("听不懂", persona)
        self.assertIn("听不懂", tmpl)
        self.assertNotIn("conversational AI assistant", tmpl)

    def test_doubao_tts_allows_chinese_clarification_without_blocking(self):
        p = DoubaoTTS.__new__(DoubaoTTS)
        p._correct_words_pattern = None
        p.conn = types.SimpleNamespace(loop=asyncio.new_event_loop())
        seen = []

        async def fake_stream(text, original_text, opus_handler):
            seen.append((text, original_text))

        p._stream_speech = fake_stream
        try:
            with patch("core.providers.tts.doubao_v3.asyncio.run_coroutine_threadsafe") as rct:
                def run_sync(coro, loop):
                    fut = MagicMock()
                    fut.result.return_value = loop.run_until_complete(coro)
                    return fut

                rct.side_effect = run_sync
                p.to_tts_stream('轻快|confident] It means "出岔子", let\'s keep rolling!')
        finally:
            p.conn.loop.close()
        self.assertEqual(seen, [('It means "出岔子", let\'s keep rolling!', 'It means "出岔子", let\'s keep rolling!')])

    def test_memory_obsidian_silent_care_alert(self):
        with tempfile.TemporaryDirectory() as folder:
            ev_dir = os.path.join(folder, "02-事件")
            with patch.object(memory_obsidian, "VAULT_DIR", folder), \
                 patch.object(memory_obsidian, "EVENT_DIR", ev_dir):
                now = dt.datetime(2026, 12, 17, 20, 30)
                # Everyday teenager complaints and bystander speech must NOT trigger care alert
                memory_obsidian._write_event_to_file({
                    "timestamp": now, "speaker": "老大", "emotion": "SAD",
                    "user_text": "今天作业烦死了，累死了，哈哈笑死了",
                    "assistant_text": "Rough night, Boss.",
                })
                memory_obsidian._write_event_to_file({
                    "timestamp": now, "speaker": "旁人（同学）", "emotion": "SAD",
                    "user_text": "我不想活了",
                    "assistant_text": "",
                })
                care_path = os.path.join(folder, "01-情绪关怀记录.md")
                self.assertFalse(os.path.exists(care_path))

                # Real high-concern expression from Boss silently logs to 01-情绪关怀记录.md
                memory_obsidian._write_event_to_file({
                    "timestamp": now, "speaker": "老大", "emotion": "SAD",
                    "user_text": "我真的不想活了，好难受",
                    "assistant_text": "Hey, Boss, I'm right here with you.",
                })
                self.assertTrue(os.path.exists(care_path))
                content = Path(care_path).read_text(encoding="utf-8")
                self.assertIn("[高关注情绪|老大]", content)
                self.assertIn("我真的不想活了", content)

    def test_openai_gemini_compat_strips_sampling_and_reads_env(self):
        class _Stream:
            def __iter__(self):
                return iter(())

            def close(self):
                pass

        fake_client = MagicMock()
        fake_client.chat.completions.create.side_effect = lambda **kw: _Stream()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "env-gemini-test-key"}, clear=False), \
             patch("core.providers.llm.openai.openai.openai.OpenAI", return_value=fake_client):
            provider = OpenAILLM({
                "model_name": "gemini-3.5-flash-lite",
                "url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "api_key": "",
                "max_tokens": 200,
                "temperature": 0.7,
                "top_p": 0.9,
                "frequency_penalty": 0.2,
            })
        self.assertTrue(provider.is_gemini_compat)
        self.assertEqual(provider.api_key, "env-gemini-test-key")
        list(provider.response("s1", [{"role": "user", "content": "hi"}]))
        kwargs = fake_client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "gemini-3.5-flash-lite")
        self.assertEqual(kwargs["max_tokens"], 200)
        for deprecated_key in ("temperature", "top_p", "frequency_penalty"):
            self.assertNotIn(deprecated_key, kwargs)

        list(provider.response_with_functions("s1", [{"role": "user", "content": "hi"}], functions=[]))
        fn_kwargs = fake_client.chat.completions.create.call_args.kwargs
        for deprecated_key in ("temperature", "top_p", "frequency_penalty"):
            self.assertNotIn(deprecated_key, fn_kwargs)

    def test_all_emotions_and_cuts(self):
        for scene in ["轻快", "耳语", "嫌弃", "吵架", "压抑"]:
            for emotion in AME_CORE_EMOTIONS:
                tag = f"{scene}|{emotion}"
                for prefix in ("[T:" + tag + "]", "[T:" + tag + " ]", "T:" + tag + "]", tag + "]", tag, "【T：" + tag.replace("|", "｜") + "】"):
                    text = prefix + " I'm here!"
                    self.assertEqual(strip_control_tags(text), "I'm here!")
                    for cut in range(len(text) + 1):
                        g = GateStream(True)
                        actual = g.feed(text[:cut]) + g.feed(text[cut:]) + g.finish()
                        self.assertEqual((actual.strip(), g.scene, g.emotion), ("I'm here!", scene, emotion), (prefix, cut))

    def test_short_tags_and_ordinary_words(self):
        for text in ["轻快|happy", "T:轻快|confident", "[T:轻快|cool", "轻快|ha"]:
            g = GateStream(True)
            self.assertEqual(g.feed(text) + g.finish(), "")
        for text in ["Time flies.", "T", "T-shirt", "It's [abc]!", "T: Tuesday", "轻快的音乐"]:
            g = GateStream(True)
            self.assertEqual(g.feed(text) + g.finish(), text)

    def test_partial_function_arguments_keep_apostrophes_and_spaces(self):
        wanted = "That's great. I'm here, Boss!"
        payload = json.dumps({"response": "T:轻快|cool]" + wanted}, ensure_ascii=False)
        chunks = [("", [types.SimpleNamespace(index=0, id="call", function=types.SimpleNamespace(
            name="direct_answer", arguments=ch))]) for ch in payload]
        c = connection(chunks)
        c.chat("hello")
        actual = "".join(x.content_detail or "" for x in c.tts.tts_text_queue.queue)
        self.assertEqual(actual, wanted)
        c.tts.store_tts_text.assert_called_once_with(c.sentence_id, wanted)

    def test_each_minute(self):
        for i in range(1440):
            now = dt.datetime(2026, 12, 17, i // 60, i % 60)
            expected = not (420 <= i < 480 or i >= 1050)
            self.assertEqual(is_quiet_hours(now.timetuple()), expected)
            self.assertEqual(window(now.timestamp())[1] == "quiet", expected)

    def test_budget_reconnect_midnight_owner_and_self_heal(self):
        t = dt.datetime(2026, 12, 17, 7, 10).timestamp()
        with tempfile.TemporaryDirectory() as folder:
            b = ProactiveBudget("a", folder)
            b.heard(t)
            for i in range(4):
                self.assertEqual(b.sent(t + 600 * (i + 1)), (i + 1, i + 1))
            restored = ProactiveBudget("a", folder)
            self.assertEqual(restored.snapshot(t + 2500), (t, t + 2400, 4, 4))
            self.assertEqual(ProactiveBudget("b", folder).snapshot(t + 2500), (0, 0, 0, 0))
            self.assertEqual(restored.snapshot(t + 11 * 3600), (0, t + 2400, 4, 0))
            restored.heard(t + 11 * 3600)
            self.assertEqual(restored.sent(t + 11 * 3600 + 600), (5, 1))
            self.assertEqual(restored.snapshot(t + 86400)[2:], (0, 0))
            # Corrupted activity file should self-heal instead of permanently disabling proactive speech
            restored.path.write_text("invalid")
            healed = ProactiveBudget("a", folder)
            self.assertTrue(healed.available)
            self.assertEqual(healed.snapshot(t + 11 * 3600 + 700), (0, 0, 0, 0))
            self.assertEqual(healed.sent(t + 11 * 3600 + 700), (1, 1))

    def test_only_first_success_counts(self):
        c = connection([])
        c._commit_proactive_dialogue = MagicMock()
        c._rollback_proactive_dialogue = MagicMock()
        c.proactive_sentence_ids = {"a", "b"}
        c.sentence_id = "a"
        c.set_proactive_status("a", "pending")
        c.on_tts_failure("a")
        c.on_proactive_audio_sent("a")
        self.assertEqual(c._get_daily_proactive_count(), 0)
        c.sentence_id = "b"
        c.set_proactive_status("b", "pending")
        c.on_proactive_audio_sent("b")
        c.on_proactive_audio_sent("b")
        self.assertEqual((c.probe_count, c._get_daily_proactive_count()), (1, 1))
        c._commit_proactive_dialogue.assert_called_once_with("b")

    def test_config_does_not_force_override_user_yaml(self):
        from config.config_loader import read_config
        cfg = read_config("config.yaml")
        self.assertNotIn("ame_profile_enabled", cfg)
        self.assertIn("GeminiFlashLiteLLM", cfg["LLM"])
        self.assertEqual(cfg["LLM"]["GeminiFlashLiteLLM"]["model_name"], "gemini-3.5-flash-lite")
        self.assertNotIn("temperature", cfg["LLM"]["GeminiFlashLiteLLM"])


class RuntimeChecks(unittest.IsolatedAsyncioTestCase):
    async def test_voice_learning_needs_duration_and_confidence(self):
        from core.utils import voiceprint_provider as vp
        provider = vp.VoiceprintProvider.__new__(vp.VoiceprintProvider)
        provider.master_name, provider.similarity_threshold, provider.profile_path = "Boss", .48, "fixture"
        vec = vp.torch.tensor([1., 0.])

        async def extract(*args):
            return score, duration, vec, score, -1

        with patch.multiple(vp, _local_hardware_embedding=None, _local_master_embedding=vec,
                            _local_voiceprint_meta={}, _last_master_spoken_time=0), \
             patch.object(vp, "_save_voiceprint_profile") as save, \
             patch.object(vp, "_match_or_cluster_guest", return_value="guest"), \
             patch.object(vp.asyncio, "to_thread", new=extract):
            for score, duration in [(.72, .55), (.49, 1.7)]:
                self.assertEqual(await provider._identify_speaker_local(b""), "Boss")
                self.assertIsNone(vp._local_hardware_embedding)
                save.assert_not_called()
            score, duration = .4146, .6
            self.assertEqual(await provider._identify_speaker_local(b""), "guest")
            score, duration = .75, 1.6
            self.assertEqual(await provider._identify_speaker_local(b""), "Boss")
            self.assertIsNotNone(vp._local_hardware_embedding)
            save.assert_called_once()

    async def test_real_scheduler_cooldown_then_convergence_and_daily_limit(self):
        import threading
        c = connection([])
        c.stop_event = threading.Event()
        c.config["proactive_speech"] = {"silence_threshold": 600, "max_probes": 4, "daily_max_count": 8}
        c.proactive_muted = True
        c.last_master_ts = 10000
        c.last_spoke_ts = 10001
        c.probe_count = 4
        attempts = []

        async def speak():
            attempts.append(t)
            c._record_first_frame()

        c.proactive_speak = speak
        ticks = iter([11000, 11100, 11699, 11700, 12300, 12900, 13500, 14100, 14700, 15300])
        t = 0

        async def tick(_):
            nonlocal t
            t = next(ticks, None)
            if t is None:
                c.stop_event.set()
            if t == 14700:
                c.proactive_muted = False
                c.probe_count = 0
                c._local_daily_count = 8

        with patch("core.connection.asyncio.sleep", new=tick), patch("core.connection.time.time", side_effect=lambda: t), \
             patch("core.connection.is_quiet_hours", side_effect=lambda: t == 11000):
            await c._check_proactive_speech()
        self.assertEqual(attempts, [11700, 12300, 12900, 13500])
