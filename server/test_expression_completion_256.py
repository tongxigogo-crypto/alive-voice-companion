"""Offline production provider/connection regression tests; no private configuration."""
import asyncio
import json
from pathlib import Path
import threading
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from core.utils.stream_gate import GateStream
from core.utils.textUtils import WIRE_EMOTION_ALIASES, EMOTIONS, EMOJI_MAP, get_emotion
from core.utils.dialogue import Dialogue, Message
from core.providers.llm.openai.openai import LLMProvider
from plugins_func.register import Action, ActionResponse
from test_stream_gate_and_timeout import connection


def tool(name, arguments, index=0, id="call"):
    return types.SimpleNamespace(index=index, id=id, function=types.SimpleNamespace(
        name=name, arguments=arguments))


def delta(content=None, tools=None, reasoning=None):
    return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=types.SimpleNamespace(
        content=content, tool_calls=tools, reasoning_content=reasoning))])


class Stream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False
    def __iter__(self):
        return iter(self.chunks)
    def close(self):
        self.closed = True


def provider(rounds, strict_reasoning=False):
    p = LLMProvider.__new__(LLMProvider)
    p.model_name = "fixture"
    p.base_url = "https://example.test/v1"
    p.max_tokens = p.temperature = p.top_p = p.frequency_penalty = None
    streams = [Stream(chunks) for chunks in rounds]
    stream_iter = iter(streams)
    def create_stream(**kwargs):
        if strict_reasoning:
            pending = set()
            for msg in kwargs["messages"]:
                if msg["role"] == "assistant":
                    if not isinstance(msg.get("reasoning_content"), str):
                        raise ValueError("400: assistant reasoning_content missing")
                    if pending:
                        raise ValueError("400: unresolved tool calls")
                    pending.update(tc["id"] for tc in msg.get("tool_calls", []))
                elif msg["role"] == "tool":
                    if msg["tool_call_id"] not in pending:
                        raise ValueError("400: unexpected tool result")
                    pending.remove(msg["tool_call_id"])
            if pending:
                raise ValueError("400: unresolved tool results")
        return next(stream_iter)
    create = MagicMock(side_effect=create_stream)
    p.client = types.SimpleNamespace(chat=types.SimpleNamespace(
        completions=types.SimpleNamespace(create=create)))
    return p, create, streams


class MetadataTests(unittest.TestCase):
    def test_every_asset_all_boundaries_independent_scene(self):
        for emotion in EMOTIONS:
            text = "[T:耳语|" + emotion + "]自然说话"
            for cut in range(len(text)+1):
                gate = GateStream(True)
                actual = gate.feed(text[:cut])+gate.feed(text[cut:])+gate.finish()
                self.assertEqual(actual, "自然说话")
                self.assertEqual(gate.scene, "耳语")
                self.assertEqual(gate.emotion, WIRE_EMOTION_ALIASES.get(emotion, emotion))

    def test_legacy_invalid_and_silent(self):
        for text, emotion in [("[T:嫌弃]正文", "cool"), ("[T:压抑|invalid]正文", "sad"),
                              ("[T]正文", None)]:
            gate = GateStream(True)
            self.assertEqual(gate.feed(text)+gate.finish(), "正文")
            self.assertEqual(gate.emotion, emotion)
        gate = GateStream(True)
        self.assertEqual(gate.feed("[S]永不说出")+gate.finish(), "")
        self.assertFalse(gate.speak)

    def test_partial_and_repeated_metadata_not_spoken(self):
        for text in ["[T:耳语|cur", "[T:耳语|curious]正文[T:轻快|jealous]不读"]:
            gate = GateStream(True)
            actual = "".join(gate.feed(c) for c in text)+gate.finish()
            self.assertEqual(actual, "正文" if "正文" in text else "")


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_no_emoji_required_and_neutral_fallback(self):
        c = types.SimpleNamespace(websocket=types.SimpleNamespace(send=AsyncMock()),
                                  session_id="fixture", logger=MagicMock())
        await get_emotion(c, "纯文本", emotion="curious")
        self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], "thinking")
        await get_emotion(c, "纯文本")
        self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], "neutral")

    async def test_every_emitted_id_exists_in_versioned_pack_contract(self):
        available = set(['neutral', 'happy', 'laughing', 'winking', 'confident', 'thinking', 'surprised', 'embarrassed', 'confused', 'sad', 'sleepy', 'cool'])
        self.assertEqual(len(available),12)
        c = types.SimpleNamespace(websocket=types.SimpleNamespace(send=AsyncMock()),
                                  session_id="fixture", logger=MagicMock())
        cases = [("plain", emotion) for emotion in EMOTIONS]
        cases += [(emoji, None) for emoji in EMOJI_MAP]
        cases += [("plain", None), ("plain", "invalid")]
        for text, emotion in cases:
            await get_emotion(c, text, emotion=emotion)
            emitted = json.loads(c.websocket.send.await_args.args[0])["emotion"]
            self.assertIn(emitted, available, (text, emotion, emitted))
        for legacy, canonical in [("cool","cool"), ("kissy","winking"), ("roast","cool"), ("goodnight","sleepy")]:
            await get_emotion(c, "plain", emotion=legacy)
            self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], canonical)


class ProductionPathTests(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()

    def conn(self, p):
        c = connection([])
        c.llm = p
        c.loop = self.loop
        c.features = {"emoji": True}
        c.dialogue = Dialogue()
        c.websocket = types.SimpleNamespace(send=AsyncMock())
        return c

    def texts(self, c):
        values = list(c.tts.tts_text_queue.queue)
        self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values), 1)
        return "".join(x.content_detail or "" for x in values)

    def flush(self):
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), self.loop).result(1)

    def history(self, c):
        values = []
        for m in c.dialogue.dialogue:
            c.dialogue.getMessages(m, values)
        return values

    def test_normal_actual_provider_reasoning_and_nonhappy(self):
        p, create, streams = provider([[delta(reasoning="private thought"),
                                       *[delta(ch) for ch in "[T:轻快|curious]这是什么呀？"]]])
        c = self.conn(p)
        c.chat("fixture")
        self.flush()
        self.assertEqual(self.texts(c), "这是什么呀？")
        self.assertEqual(c.current_scene, "轻快")
        self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], "thinking")
        self.assertEqual(c.websocket.send.await_count, 1)
        self.assertEqual(self.history(c)[-1]["reasoning_content"], "private thought")
        self.assertTrue(streams[0].closed)

    def test_direct_answer_every_argument_boundary(self):
        args = json.dumps({"response": "[T:耳语|jealous]这话我可听见啦。"}, ensure_ascii=False)
        for cut in range(1,len(args)):
            p, _, _ = provider([[delta(tools=[tool("direct_answer", args[:cut])]),
                                 delta(tools=[tool(None,args[cut:],id=None)])]])
            c = self.conn(p)
            c.chat("fixture")
            self.flush()
            self.assertEqual(self.texts(c), "这话我可听见啦。", cut)
            self.assertEqual(c.current_scene, "耳语")
            self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], "winking")
            self.assertEqual(c.websocket.send.await_count, 1)

    def test_silent_normal_and_direct_answer_send_no_emotion(self):
        for rounds in [[[delta("[S]")]], [[delta(tools=[tool("direct_answer", '{"response":"[S]"}')])]]]:
            p, _, _ = provider(rounds)
            c = self.conn(p)
            c.chat("fixture")
            self.flush()
            self.assertEqual(self.texts(c), "")
            c.websocket.send.assert_not_awaited()
            self.assertFalse(any(m.role=="assistant" for m in c.dialogue.dialogue))
            c.tts.store_tts_text.assert_not_called()

    def test_real_provider_connection_two_tools_recursive_next_request(self):
        p, create, streams = provider([
            [delta(reasoning="plan "), delta(reasoning="both", tools=[
                tool("first", "{}", 0, "c1"), tool("second", "{}", 1, "c2")])],
            [delta(reasoning="final"), delta("[T:压抑|protect]有我在，慢慢来。")]])
        c = self.conn(p)
        async def run(conn, data):
            return ActionResponse(action=Action.REQLLM, result=data["name"]+" result")
        c.func_handler.handle_llm_function_call = run
        with patch("core.connection.enqueue_tool_report"):
            c.chat("fixture")
        self.flush()
        self.assertEqual(create.call_count, 2)
        messages = create.call_args_list[1].kwargs["messages"]
        assistant = next(m for m in messages if m.get("tool_calls"))
        self.assertEqual(assistant["reasoning_content"], "plan both")
        self.assertEqual([m["tool_call_id"] for m in messages if m["role"]=="tool"], ["c1","c2"])
        self.assertEqual(len(assistant["tool_calls"]), 2)
        self.assertEqual(self.texts(c), "有我在，慢慢来。")
        self.assertEqual(c.current_scene, "压抑")
        self.assertEqual(json.loads(c.websocket.send.await_args.args[0])["emotion"], "confident")
        self.assertTrue(all(s.closed for s in streams))
        self.assertEqual(self.history(c)[-1]["reasoning_content"], "final")

    def test_silence_does_not_execute_simultaneous_tool_call(self):
        p, _, _ = provider([[delta("[S]", tools=[tool("first", "{}")])]])
        c = self.conn(p)
        c.func_handler.handle_llm_function_call = AsyncMock()
        c.chat("fixture")
        self.flush()
        self.assertEqual(self.texts(c), "")
        c.func_handler.handle_llm_function_call.assert_not_awaited()
        c.websocket.send.assert_not_awaited()

    def test_mixed_tool_actions_are_complete_before_next_request(self):
        for local_action in [Action.RECORD, Action.RESPONSE]:
            p, create, _ = provider([
                [delta(reasoning="private", tools=[
                    tool("local", "{}", 0, "c1"), tool("query", "{}", 1, "c2")])],
                [delta(reasoning="final"), delta("[T:耳语|worried]咱们慢慢看。")]],
                strict_reasoning=True)
            c = self.conn(p)
            async def run(conn, data):
                if data["name"] == "local":
                    return ActionResponse(action=local_action, result="recorded", response="记住啦。")
                return ActionResponse(action=Action.REQLLM, result="query result")
            c.func_handler.handle_llm_function_call = run
            with patch("core.connection.enqueue_tool_report"):
                c.chat("fixture")
            self.flush()
            self.assertEqual(create.call_count, 2)
            history = create.call_args_list[1].kwargs["messages"]
            self.assertEqual([m["role"] for m in history[:4]], ["user","assistant","tool","tool"])
            self.assertEqual(history[1]["reasoning_content"], "private")
            self.assertEqual([m["tool_call_id"] for m in history if m["role"]=="tool"], ["c1","c2"])
            generated = history[4]
            self.assertEqual(generated["role"], "assistant")
            self.assertEqual(generated["reasoning_content"], "")
            self.assertIn("咱们慢慢看。", self.texts(c))
            self.assertNotIn("private", str(c.logger.mock_calls))
            self.assertNotIn("private", str(c.tts.mock_calls))

    def test_plain_provider_reasoning_never_spoken(self):
        p, _, _ = provider([[delta(reasoning="private"), delta("[T:耳语|heartache]歇歇吧。")]])
        c = self.conn(p)
        c.intent_type = "nointent"
        c.chat("fixture")
        self.flush()
        self.assertEqual(self.texts(c), "歇歇吧。")
        self.assertEqual(self.history(c)[-1]["reasoning_content"], "private")


class SerializationTests(unittest.TestCase):
    def test_memory_export_has_no_reasoning_attribute_and_keeps_api_state(self):
        d = Dialogue()
        d.put(Message(role="assistant", content="public", reasoning_content="private"))
        exported = d.get_memory_messages()
        self.assertFalse(hasattr(exported[0], "reasoning_content"))
        self.assertEqual(exported[0].content, "public")
        self.assertEqual(d.dialogue[0].reasoning_content, "private")

    def test_reasoning_missing_empty_and_populated(self):
        d = Dialogue()
        for tools in [None, [{"id":"x","type":"function","function":{"name":"f","arguments":"{}"}}]]:
            for reasoning in [None, "", "private"]:
                out = []
                d.getMessages(Message(role="assistant",content="body",tool_calls=tools,
                                      reasoning_content=reasoning), out)
                self.assertEqual("reasoning_content" in out[0], reasoning is not None)
                if reasoning is not None:
                    self.assertEqual(out[0]["reasoning_content"], reasoning)

if __name__ == "__main__":
    unittest.main()
