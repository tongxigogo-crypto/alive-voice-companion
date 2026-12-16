import asyncio
import concurrent.futures
import itertools
import json
import queue
import threading
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from core.utils.stream_gate import GateStream, wait_tool_result
from core.connection import ConnectionHandler
from core.providers.tools.server_plugins.plugin_executor import ServerPluginExecutor
from plugins_func.register import Action, ToolType

class GateTests(unittest.TestCase):
    def parse(self,chunks):
        p=GateStream(True)
        return "".join(p.feed(c) for c in chunks)+p.finish(),p
    def test_every_partition_of_all_marker_variants(self):
        for opener,closer in [("[","]"),("【","】"),("［","］")]:
            for inner in ["T:嫌弃","T：轻快","T","S"," T ： 嫌弃 "]:
                text=" \n"+opener+inner+closer+"你好"
                for cut in range(len(text)+1):
                    actual,p=self.parse([text[:cut],text[cut:]])
                    self.assertEqual(actual,"" if inner=="S" else "你好",(text,cut))
                actual,p=self.parse(list(text))
                self.assertEqual(actual,"" if inner=="S" else "你好")
    def test_normal_literals_and_body_brackets_are_preserved(self):
        for text in ["正常文字","[说明]你好","[abc] test","ST是字母","你好[说明]","你好["]:
            for cut in range(len(text)+1):
                self.assertEqual(self.parse([text[:cut],text[cut:]])[0],text)
    def test_partial_control_marker_not_spoken_on_eof(self):
        for text in ["[","[T","[T:嫌","【S"]:
            self.assertEqual(self.parse(list(text))[0],"")
    def test_second_marker_cross_chunk_is_not_spoken(self):
        text="[T:嫌弃]你好[T:轻快]多余段落"
        for cut in range(len(text)+1):
            self.assertEqual(self.parse([text[:cut],text[cut:]])[0],"你好")
    def test_malformed_marker_is_bounded(self):
        p=GateStream(True)
        for _ in range(10000):p.feed(" ")
        self.assertLessEqual(len(p.pending),32)
        p=GateStream(True);p.feed("[T:"+"x"*1000)
        self.assertTrue(p.decided)
        self.assertLessEqual(len(p.pending),32)

class TimeoutTests(unittest.TestCase):
    def test_timeout_cancels_and_reports_truthfully(self):
        f=concurrent.futures.Future()
        r=wait_tool_result(f,0.001,"search_notes")
        self.assertTrue(f.cancelled());self.assertEqual(r.action,Action.ERROR)
        self.assertIn("超时",r.response);self.assertNotIn("网络",r.response)
    def test_caller_cancellation_propagates(self):
        f=concurrent.futures.Future();f.cancel()
        with self.assertRaises(concurrent.futures.CancelledError):
            wait_tool_result(f,0.01,"search_notes")

class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_plugin_does_not_block_event_loop(self):
        conn=types.SimpleNamespace(config={})
        started=threading.Event();finished=threading.Event()
        def slow():
            started.set();finished.wait(0.3);return "done"
        item=types.SimpleNamespace(type=ToolType.WAIT,func=slow)
        executor=ServerPluginExecutor(conn)
        with patch("core.providers.tools.server_plugins.plugin_executor.all_function_registry",{"fixture":item}):
            task=asyncio.create_task(executor.execute(conn,"fixture",{}))
            for _ in range(20):
                await asyncio.sleep(0.005)
                if started.is_set():break
            self.assertTrue(started.is_set());self.assertFalse(task.done())
            finished.set();self.assertEqual(await task,"done")

def connection(responses):
    c=ConnectionHandler.__new__(ConnectionHandler)
    c.config={};c.logger=MagicMock();c.current_speaker=None;c.system_introduced_speakers=set()
    c._budget=None;c._local_daily_count=0;c.probe_count=0;c._last_attempt_ts=0
    c.memory=None;c.intent_type="function_call";c.client_abort=False;c.features={"emoji":False}
    c.session_id="fixture";c.last_speaker_is_master=True;c.unmarked_streak=0
    c.dialogue=MagicMock();c.tts=MagicMock();c.tts.tts_text_queue=queue.Queue()
    c.func_handler=types.SimpleNamespace(finish_init=True,get_functions=lambda:[])
    c.llm=types.SimpleNamespace(response_with_functions=lambda *a,**k:iter(responses))
    return c

class ChatIntegrationTests(unittest.TestCase):
    def texts(self,c):
        values=list(c.tts.tts_text_queue.queue)
        return "".join(x.content_detail or "" for x in values if getattr(x,"content_detail",None)),values
    def test_direct_answer_marker_split_at_all_boundaries(self):
        args=json.dumps({"response":"[T:嫌弃]你好"},ensure_ascii=False)
        for cut in range(1,len(args)):
            c=connection([])
            # Actual incremental function-argument wire fragments.
            args=json.dumps({"response":"[T:嫌弃]你好"},ensure_ascii=False)
            chunks=[args[:cut],args[cut:]]
            c.llm.response_with_functions=lambda *a,**k:iter([
                ("",[types.SimpleNamespace(index=0,id="call",function=types.SimpleNamespace(name="direct_answer",arguments=part))])
                for part in chunks])
            c.chat("fixture")
            text,values=self.texts(c)
            self.assertEqual(text,"你好")
            self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values),1)
    def test_llm_failure_still_closes_turn(self):
        c=connection([]);c.llm.response_with_functions=MagicMock(side_effect=RuntimeError("fixture"))
        c.chat("fixture")
        _,values=self.texts(c)
        self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values),1)


    def test_actual_tool_timeout_emits_fallback_and_last(self):
        loop=asyncio.new_event_loop()
        thread=threading.Thread(target=loop.run_forever,daemon=True);thread.start()
        try:
            tc=types.SimpleNamespace(index=0,id="call",function=types.SimpleNamespace(name="search_notes",arguments='{"keywords":"fixture"}'))
            c=connection([("",[tc])]);c.loop=loop;c.config["tool_call_timeout"]=0.02
            cancelled=threading.Event()
            async def slow(*args):
                try:await asyncio.sleep(10)
                finally:cancelled.set()
            c.func_handler.handle_llm_function_call=slow
            with patch("core.connection.enqueue_tool_report"):
                c.chat("fixture")
            text=c.tts.tts_one_sentence.call_args.kwargs["content_detail"]
            self.assertIn("超时",text);self.assertNotIn("网络",text)
            self.assertTrue(cancelled.wait(0.3))
            _,values=self.texts(c)
            self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values),1)
        finally:
            loop.call_soon_threadsafe(loop.stop);thread.join();loop.close()

    def test_cancelled_tool_propagates_and_closes_turn(self):
        loop=asyncio.new_event_loop()
        thread=threading.Thread(target=loop.run_forever,daemon=True);thread.start()
        try:
            tc=types.SimpleNamespace(index=0,id="call",function=types.SimpleNamespace(name="search_notes",arguments='{}'))
            c=connection([("",[tc])]);c.loop=loop
            async def cancelled(*args):raise asyncio.CancelledError()
            c.func_handler.handle_llm_function_call=cancelled
            with patch("core.connection.enqueue_tool_report"):
                with self.assertRaises(concurrent.futures.CancelledError):c.chat("fixture")
            c.tts.tts_one_sentence.assert_not_called()
            _,values=self.texts(c)
            self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values),1)
        finally:
            loop.call_soon_threadsafe(loop.stop);thread.join();loop.close()

class LocalSearchTests(unittest.TestCase):
    def test_search_deadline_returns_direct_truthful_fallback(self):
        from plugins_func.functions import search_notes as module
        with patch.object(module,"_get_scannable_files",side_effect=module.SearchDeadlineExceeded):
            result=module.search_notes("fixture")
        self.assertEqual(result.action,Action.ERROR)
        self.assertIn("超时",result.response)
        self.assertNotIn("网络",result.response)


class ReviewRegressionTests(unittest.TestCase):
    def test_malformed_tool_arguments_are_not_executed_and_close_turn(self):
        tc=types.SimpleNamespace(index=0,id="call",function=types.SimpleNamespace(name="search_notes",arguments='{"keywords":'))
        c=connection([("",[tc])])
        with patch("core.connection.enqueue_tool_report"):
            c.chat("fixture")
        text=c.tts.tts_one_sentence.call_args.kwargs["content_detail"]
        self.assertNotIn("网络",text)
        self.assertIn("还没执行",text)
        values=list(c.tts.tts_text_queue.queue)
        self.assertEqual(sum(x.sentence_type.name=="LAST" for x in values),1)

    def test_unexpected_search_failure_is_direct_error(self):
        from plugins_func.functions import search_notes as module
        with patch.object(module,"execute_search_notes",side_effect=OSError("fixture")):
            result=module.search_notes("fixture")
        self.assertEqual(result.action,Action.ERROR)
        self.assertIn("失败",result.response)

    def test_no_existing_search_roots_does_not_spawn_grep(self):
        from plugins_func.functions import search_notes as module
        with patch.object(module,"AUTHORITY_FILES",[]), patch.object(module,"_get_scannable_files",return_value=[]), patch.object(module.os.path,"exists",return_value=False), patch.object(module.subprocess,"run") as run:
            result=module.execute_search_notes("fixture")
        self.assertEqual(result["hits"],[])
        run.assert_not_called()

class ProactivePersonaTests(unittest.IsolatedAsyncioTestCase):
    @patch("core.connection.is_quiet_hours", return_value=False)
    async def test_proactive_uses_primary_persona_and_warm_default_scene(self, _quiet):
        c=connection([])
        c.config["prompt"]="你叫小肥鱼，对老大温柔暖心为主，偶尔机灵逗趣。"
        create=MagicMock(return_value=types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="我在这儿陪着你。"))]))
        c.llm=types.SimpleNamespace(model_name="fixture",client=types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))))
        with patch("core.handle.sendAudioHandle.send_tts_message",new=AsyncMock()), patch("core.connection.asyncio.sleep",new=AsyncMock()):
            await c.proactive_speak()
        system=create.call_args.kwargs["messages"][0]["content"]
        self.assertIn(c.config["prompt"],system)
        self.assertNotIn("必须符合傲娇毒舌人设",system)
        self.assertEqual(c.current_scene,"轻快")

if __name__=="__main__":unittest.main()
