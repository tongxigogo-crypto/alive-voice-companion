"""工单3综合单元与契约测试套件 (Test Work Order 3)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)

覆盖范围:
1. 不可变声音快照机制 (VoiceProfileContext)
2. P1–P7 完整受控工具集 (select_voice, read_web_article, manage_notes, manage_todos, control_autonomous_activity, apply_capability)
3. 正文读取安全沙箱与逐跳防SSRF (fetch_web_article, check_safe_url_target)
4. 探索强度限制与额度持久化 (滚动1小时1轮、3次搜索、5篇正文、单轮最多4次LLM请求、单次最多1024 token)
5. 谈资候选池与五状态流转 (candidate -> shared/deferred/discarded/expired, 7天过期, 最多100条)
6. 安静时段 (00:00–11:00) 规则 (后台允许静默研究，绝对禁止自主搭话与主动分享)
7. 真实工具执行闭环与前后台谈资池解耦 (候选发起主动搭话、sent确认后晋级shared、追问延续话题)
"""

import asyncio
import copy
import json
import os
import queue
import shutil
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core.utils.autonomous_state import (
    AutonomousStateManager,
    DEFAULT_VOICE,
    ALLOWED_VOICE_POOL,
    ExecutionSource,
    NoteCategory,
    SourceSnapshot,
    TodoStatus,
    TopicStatus,
    VoiceProfileContext,
)
from core.utils.autonomous_explorer import AutonomousExplorer
from core.utils.tool_guard import ToolExecutionGuard
from core.utils.web_article_fetcher import (
    check_safe_url_target,
    clean_html_to_text,
    fetch_web_article,
    is_ip_private_or_restricted,
)
from plugins_func.functions.apply_capability import apply_capability
from plugins_func.functions.manage_activities import control_autonomous_activity
from plugins_func.functions.manage_autonomous_notes import manage_notes, manage_todos
from plugins_func.functions.manage_voice import select_voice
from plugins_func.functions.read_web_article import read_web_article
from plugins_func.register import Action, ActionResponse


class TestWorkOrder3(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="xfy_test_wo3_")
        self.mgr = AutonomousStateManager(state_dir=self.test_dir)
        import core.utils.autonomous_state as a_state
        self._orig_mgr = a_state._STATE_MANAGER_INSTANCE
        a_state._STATE_MANAGER_INSTANCE = self.mgr

        self.master_source = SourceSnapshot(
            source=ExecutionSource.MASTER,
            session_id="sess_master",
            speaker_label="老大",
            turn_id="turn_master_1",
        )
        self.auto_source = SourceSnapshot(
            source=ExecutionSource.AUTONOMOUS,
            session_id="sess_auto",
            speaker_label="小肥鱼自主后台",
            turn_id="turn_auto_1",
        )
        self.bystander_source = SourceSnapshot(
            source=ExecutionSource.BYSTANDER,
            session_id="sess_bystander",
            speaker_label="访客小王",
            turn_id="turn_bystander_1",
        )

        # Mock Connection
        self.mock_conn = MagicMock()
        self.mock_conn.session_id = "test_conn_wo3"
        self.mock_conn.last_speaker_is_master = False
        self.mock_conn.current_speaker = "老大"
        self.mock_conn.current_source_snapshot = self.master_source
        self.mock_conn.is_autonomous_task = False
        self.mock_conn.cached_speaker_volume = 50
        self.mock_conn.cached_screen_brightness = 50
        self.mock_conn.is_muted = False
        self.mock_conn.is_device_muted = False
        self.mock_conn.client_is_speaking = False
        self.mock_conn.client_have_voice = False
        self.mock_conn.features = {"emoji": False}
        self.mock_conn.config = {
            "prompt": "你叫小肥鱼",
            "proactive_speech": {"enabled": True},
        }

    def tearDown(self):
        import core.utils.autonomous_state as a_state
        a_state._STATE_MANAGER_INSTANCE = self._orig_mgr
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # =========================================================================
    # 1. 不可变声音快照机制 (VoiceProfileContext)
    # =========================================================================

    def test_01_voice_profile_context_immutability(self):
        """[VoiceProfileContext] 声音快照不可变，中途切换音色不影响当前句与重试"""
        ctx1 = self.mgr.create_voice_context(
            scene="轻快",
            context_texts=["温柔微笑"],
            speech_rate=8,
            pitch=2,
        )
        self.assertIsInstance(ctx1, VoiceProfileContext)
        self.assertEqual(ctx1.speaker, DEFAULT_VOICE)
        self.assertEqual(ctx1.speech_rate, 8)
        self.assertEqual(ctx1.pitch, 2)
        self.assertEqual(ctx1.scene, "轻快")

        # 快照不可变性验证 (frozen dataclass 拒绝就地篡改)
        with self.assertRaises((AttributeError, TypeError)):
            ctx1.speaker = "zh_male_m191_uranus_bigtts"

        # 中途切换音色
        switch_ok = self.mgr.set_voice("zh_male_m191_uranus_bigtts", self.master_source)
        self.assertTrue(switch_ok)

        # 验证之前的句子快照 ctx1 依然保持原音色 (DEFAULT_VOICE)，完全不受影响
        self.assertEqual(ctx1.speaker, DEFAULT_VOICE)

        # 下一句生成时提取的新快照才生效为新音色
        ctx2 = self.mgr.create_voice_context(scene="默认")
        self.assertEqual(ctx2.speaker, "zh_male_m191_uranus_bigtts")

        # 换回刚才的音色 (restore_previous_voice)
        restored = self.mgr.restore_previous_voice(self.master_source)
        self.assertEqual(restored, DEFAULT_VOICE)

        # 恢复默认音色 (restore_default_voice)
        def_restored = self.mgr.restore_default_voice(self.master_source)
        self.assertEqual(def_restored, DEFAULT_VOICE)

    # =========================================================================
    # 2. P1–P7 完整受控工具集
    # =========================================================================

    def test_02_select_voice_tool(self):
        """[P2] select_voice: 查询、切换、换回刚才与恢复默认"""
        # 1. 查询音色列表
        resp_list = select_voice(self.mock_conn, action="list")
        self.assertEqual(resp_list.action, Action.REQLLM)
        self.assertIn("当前音色", resp_list.result)
        self.assertIn("zh_male_m191_uranus_bigtts", resp_list.result)

        # 2. 切换到云舟2.0
        resp_switch = select_voice(self.mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
        self.assertEqual(resp_switch.action, Action.REQLLM)
        self.assertIn("音色已切换", resp_switch.result)
        self.assertEqual(self.mgr.get_voice_profile()["current"], "zh_male_m191_uranus_bigtts")

        # 3. 非白名单非法音色拒绝
        resp_invalid = select_voice(self.mock_conn, action="switch", voice_name="evil_voice_not_exist")
        self.assertEqual(resp_invalid.action, Action.REQLLM)
        self.assertIn("指定的音色无效", resp_invalid.result)

        # 4. 换回刚才的声音
        resp_prev = select_voice(self.mock_conn, action="restore_previous")
        self.assertEqual(resp_prev.action, Action.REQLLM)
        self.assertIn("换回刚才的音色", resp_prev.result)
        self.assertEqual(self.mgr.get_voice_profile()["current"], DEFAULT_VOICE)

        # 5. 恢复默认声音
        resp_def = select_voice(self.mock_conn, action="restore_default")
        self.assertEqual(resp_def.action, Action.REQLLM)
        self.assertIn("恢复为默认音色", resp_def.result)

        # 6. 端到端设备端音色档案同步 (self.set_voice_profile) 验证
        mock_mcp = MagicMock()
        mock_mcp.has_tool = MagicMock(return_value=True)
        self.mock_conn.mcp_client = mock_mcp
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        self.mock_conn.loop = mock_loop

        mock_fut = MagicMock()
        mock_fut.result.return_value = "yunzhou"
        def _safe_threadsafe(coro, loop):
            coro.close()
            return mock_fut

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_safe_threadsafe) as mock_threadsafe:
            select_voice(self.mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertTrue(mock_threadsafe.called)

    def test_03_manage_notes_and_todos_tools(self):
        """[P4] manage_notes & manage_todos: 观察/自设目标与五态事项流转"""
        # 1. 记观察笔记 (agent_observation)
        resp_n1 = manage_notes(self.mock_conn, action="add", category="agent_observation", content="老大今天专注敲代码")
        self.assertEqual(resp_n1.action, Action.REQLLM)
        self.assertIn("已为你记下私有笔记", resp_n1.result)

        # 2. user_fact 隔离拒绝，引导至现有记忆机制
        resp_uf = manage_notes(self.mock_conn, action="add", category="user_fact", content="老大喜欢吃苹果")
        self.assertEqual(resp_uf.action, Action.REQLLM)
        self.assertIn("用户事实（user_fact）已由现有长期记忆库在对话中自动沉淀", resp_uf.result)

        # 3. 列出笔记
        resp_list = manage_notes(self.mock_conn, action="list")
        self.assertIn("老大今天专注敲代码", resp_list.result)

        # 4. manage_todos: 新建待办 (pending)
        resp_t1 = manage_todos(self.mock_conn, action="add", title="研究开源机器狗运动算法")
        self.assertEqual(resp_t1.action, Action.REQLLM)
        self.assertIn("已建立新事项", resp_t1.result)
        todos = self.mgr.list_todos(status=TodoStatus.PENDING)
        self.assertEqual(len(todos), 1)
        todo_id = todos[0]["id"]

        # 5. 状态流转: pending -> running (进度 40%)
        resp_up1 = manage_todos(self.mock_conn, action="update", todo_id=todo_id, status="running", progress=40)
        self.assertIn("已更新完成", resp_up1.result)
        self.assertEqual(self.mgr.list_todos(status=TodoStatus.RUNNING)[0]["progress"], 40)

        # 6. 状态流转: running -> completed (终态)
        resp_up2 = manage_todos(self.mock_conn, action="update", todo_id=todo_id, status="completed", progress=100)
        self.assertIn("已更新完成", resp_up2.result)
        self.assertEqual(len(self.mgr.list_todos(status=TodoStatus.COMPLETED)), 1)

        # 7. 终态保护拦截: completed -> running 必须拒绝
        resp_up3 = manage_todos(self.mock_conn, action="update", todo_id=todo_id, status="running")
        self.assertIn("更新事项失败", resp_up3.result)

    def test_04_control_activity_and_apply_capability_tools(self):
        """[P6 & P7] control_autonomous_activity & apply_capability"""
        # 1. 查询自主活动状态与配额
        resp_status = control_autonomous_activity(self.mock_conn, action="status")
        self.assertIn("全局一键止血", resp_status.result)
        self.assertIn("探索额度", resp_status.result)

        # 2. 一键止血暂停 (Kill-Switch)
        resp_pause = control_autonomous_activity(self.mock_conn, action="pause")
        self.assertIn("已全部暂停", resp_pause.result)
        self.assertTrue(self.mgr.is_paused())

        # 3. 恢复自主活动
        resp_resume = control_autonomous_activity(self.mock_conn, action="resume")
        self.assertIn("已恢复正常", resp_resume.result)
        self.assertFalse(self.mgr.is_paused())

        # 4. apply_capability 申请新能力
        resp_cap = apply_capability(
            self.mock_conn,
            capability_name="外壳顶部电容触摸",
            reason="方便老大摸头时更灵敏响应",
            estimated_cost="需要占用ESP32的一个ADC引脚",
        )
        self.assertEqual(resp_cap.action, Action.REQLLM)
        self.assertIn("自设清单", resp_cap.result)
        notes = self.mgr.list_notes(category=NoteCategory.AGENT_TODO)
        self.assertTrue(any("外壳顶部电容触摸" in n["content"] for n in notes))

    # =========================================================================
    # 3. 正文读取安全沙箱与防 SSRF
    # =========================================================================

    def test_05_anti_ssrf_and_safe_url_checker(self):
        """[Security] 逐跳防 SSRF：回环、私网地址及非法协议硬性阻断"""
        # 1. 本地回环
        safe, err, _ = check_safe_url_target("http://127.0.0.1/admin")
        self.assertFalse(safe)
        self.assertIn("回环", err)

        safe, err, _ = check_safe_url_target("http://localhost:8080/")
        self.assertFalse(safe)

        # 2. 内网私有网段
        self.assertTrue(is_ip_private_or_restricted("192.168.1.1"))
        self.assertTrue(is_ip_private_or_restricted("10.0.0.1"))
        self.assertTrue(is_ip_private_or_restricted("172.16.0.1"))
        self.assertTrue(is_ip_private_or_restricted("169.254.169.254"))  # 云厂商元数据地址
        self.assertTrue(is_ip_private_or_restricted("0.0.0.0"))

        # 公网 IP
        self.assertFalse(is_ip_private_or_restricted("8.8.8.8"))

        # 3. 非法协议
        safe, err, _ = check_safe_url_target("file:///etc/passwd")
        self.assertFalse(safe)
        self.assertIn("不支持的协议", err)

        safe, err, _ = check_safe_url_target("gopher://127.0.0.1:6379/")
        self.assertFalse(safe)

    def test_06_clean_html_and_fetch_web_article(self):
        """[WebArticle] 正文提取、降噪清洗与截断标记"""
        html_sample = """
        <html>
            <head><title>机器人制作指南</title><script>alert('bad');</script></head>
            <body>
                <header>导航栏内容</header>
                <div class="content">
                    <p>第一章：舵机选择与控制。</p>
                    <p>小肥鱼采用微型数字总线舵机，支持高精度角度回传。</p>
                </div>
                <footer>版权所有 2026</footer>
            </body>
        </html>
        """
        title, body = clean_html_to_text(html_sample)
        self.assertEqual(title, "机器人制作指南")
        self.assertIn("第一章：舵机选择与控制", body)
        self.assertNotIn("alert", body)
        self.assertNotIn("导航栏内容", body)
        self.assertNotIn("版权所有", body)

        # 模拟真实 fetch_web_article
        with patch("urllib.request.build_opener") as mock_opener:
            mock_resp = MagicMock()
            mock_resp.geturl.return_value = "https://example.com/robot_guide"
            mock_resp.headers.get_content_type.return_value = "text/html"
            mock_resp.headers.get_content_charset.return_value = "utf-8"
            mock_resp.read.side_effect = [html_sample.encode("utf-8"), b""]
            mock_resp.__enter__.return_value = mock_resp
            mock_opener.return_value.open.return_value = mock_resp

            with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
                res = fetch_web_article("https://example.com/robot_guide")
                self.assertEqual(res["status"], "success")
                self.assertEqual(res["title"], "机器人制作指南")
                self.assertFalse(res["is_partial"])
                self.assertGreater(res["read_chars"], 0)

    # =========================================================================
    # 4. 探索强度限制与额度持久化
    # =========================================================================

    def test_07_exploration_quota_frequency_and_persistence(self):
        """[Quota] 滚动1小时最多1轮自主探索，预占额度持久化，重启不重置"""
        # 初始状态允许启动
        quota1 = self.mgr.check_exploration_quota()
        self.assertTrue(quota1["can_start_round"])
        self.assertEqual(quota1["searches_left"], 3)
        self.assertEqual(quota1["reads_left"], 5)

        # 启动一轮探索预占额度
        started = self.mgr.start_exploration_round(self.auto_source)
        self.assertTrue(started)

        # 再次检查：1小时内不可重复启动
        quota2 = self.mgr.check_exploration_quota()
        self.assertFalse(quota2["can_start_round"])
        self.assertEqual(quota2["hourly_round_count"], 1)

        # 模拟服务重启 (重新初始化 StateManager 实例)
        new_mgr = AutonomousStateManager(state_dir=self.test_dir)
        quota_after_restart = new_mgr.check_exploration_quota()
        self.assertFalse(quota_after_restart["can_start_round"])
        self.assertEqual(quota_after_restart["hourly_round_count"], 1)

        # 单轮消耗：搜索最多 3 次，正文最多 5 篇
        for _ in range(3):
            self.assertTrue(new_mgr.consume_search_quota())
        # 第 4 次搜索必须被额度拦截
        self.assertFalse(new_mgr.consume_search_quota())

        for _ in range(5):
            self.assertTrue(new_mgr.consume_read_quota())
        # 第 6 次读取必须被额度拦截
        self.assertFalse(new_mgr.consume_read_quota())

    # =========================================================================
    # 5. 谈资候选池与五状态流转
    # =========================================================================

    def test_08_topic_pool_lifecycle_and_pruning(self):
        """[TopicPool] 谈资状态机 (candidate -> shared/deferred/discarded/expired)，7天过期与100条淘汰"""
        # 1. 录入候选谈资
        t_id = self.mgr.add_topic(
            title="ESP32-S3 低功耗睡眠实测",
            url="https://espressif.com/esp32s3_sleep",
            summary="深度睡眠电流降至 15uA，触摸唤醒耗时小于 5ms。",
            source=self.auto_source,
            read_chars=1200,
            is_partial=False,
            recommend_reason="硬件功耗优化参考",
            ttl_days=7,
        )
        self.assertIsNotNone(t_id)

        # 2. 状态查询
        cand_list = self.mgr.list_topics(status=TopicStatus.CANDIDATE)
        self.assertEqual(len(cand_list), 1)
        self.assertEqual(cand_list[0]["id"], t_id)

        # 3. 合法跃迁: candidate -> deferred -> candidate -> shared
        self.assertTrue(self.mgr.update_topic_status(t_id, TopicStatus.DEFERRED, self.auto_source))
        self.assertEqual(self.mgr.list_topics(status=TopicStatus.DEFERRED)[0]["id"], t_id)

        self.assertTrue(self.mgr.update_topic_status(t_id, TopicStatus.CANDIDATE, self.auto_source))
        self.assertTrue(self.mgr.update_topic_status(t_id, TopicStatus.SHARED, self.auto_source, feedback="老大觉得很有用"))
        self.assertEqual(self.mgr.list_topics(status=TopicStatus.SHARED)[0]["feedback"], "老大觉得很有用")

        # 4. 终态不可逆转: shared -> candidate 抛出 ValueError
        with self.assertRaises(ValueError):
            self.mgr.update_topic_status(t_id, TopicStatus.CANDIDATE, self.auto_source)

        # 5. URL 去重验证
        dup_id = self.mgr.add_topic(
            title="重复URL条目",
            url="https://espressif.com/esp32s3_sleep",
            summary="内容不同但URL相同",
            source=self.auto_source,
        )
        self.assertEqual(dup_id, t_id)

        # 6. 谈资池上限 100 条淘汰机制 (淘汰旧谈资，事项不受影响)
        tid = self.mgr.add_todo("重要长期事项", self.master_source)
        for i in range(120):
            self.mgr.add_topic(
                title=f"测试谈资 {i}",
                url=f"https://example.com/topic_{i}",
                summary="测试",
                source=self.auto_source,
            )
        all_topics = self.mgr.list_topics(include_expired=True)
        self.assertEqual(len(all_topics), 100)
        # 事项完全不受谈资淘汰影响
        todos = self.mgr.list_todos()
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0]["id"], tid)

    # =========================================================================
    # 6. 安静时段 (00:00–11:00) 规则
    # =========================================================================

    async def test_09_quiet_hours_rules(self):
        """[QuietHours] 00:00–11:00 绝对禁止自主开口与主动分享，允许后台静默研究"""
        from core.connection import ConnectionHandler

        conn = ConnectionHandler(
            config={"prompt": "你叫小肥鱼", "proactive_speech": {"enabled": True}},
            _vad=MagicMock(),
            _asr=MagicMock(),
            _llm=MagicMock(),
            _memory=MagicMock(),
            _intent=MagicMock(),
        )
        conn.sentence_id = "test_sentence_sid"

        # 模拟时间处于 03:00 (夜间安静时段)
        mock_night_time = time.struct_time((2026, 11, 8, 3, 30, 0, 6, 312, 0))

        with patch("time.localtime", return_value=mock_night_time):
            # 1. proactive_speak 在安静时段直接返回，绝不开口
            with patch.object(conn, "llm") as mock_llm:
                await conn.proactive_speak()
                mock_llm.client.chat.completions.create.assert_not_called()

            # 2. 自主探索引擎在安静时段允许后台静默研究
            explorer = AutonomousExplorer(conn, state_manager=self.mgr)
            self.assertTrue(explorer.is_quiet_hours())
            can_explore, reason = explorer.can_explore()
            self.assertTrue(can_explore)
            self.assertEqual(reason, "ready")

    # =========================================================================
    # 7. 真实工具执行闭环与前后台谈资池解耦
    # =========================================================================

    async def test_10_autonomous_exploration_tool_loop_and_topic_sharing(self):
        """[ExecutionLoop] 后台真实工具调用闭环 -> 谈资池候选 -> 主动搭话确认后晋级 shared"""
        from core.connection import ConnectionHandler

        conn = ConnectionHandler(
            config={"prompt": "你叫小肥鱼", "proactive_speech": {"enabled": True}},
            _vad=MagicMock(),
            _asr=MagicMock(),
            _llm=MagicMock(),
            _memory=MagicMock(),
            _intent=MagicMock(),
        )
        conn.session_id = "sess_loop_test"
        conn.tts = MagicMock()
        conn.tts.tts_text_queue = queue.Queue()

        explorer = AutonomousExplorer(conn, state_manager=self.mgr)

        # 模拟大模型在后台探索中调用工具: web_search -> read_web_article -> 产生结论
        mock_llm_responses = [
            # 第 1 轮: LLM 决定调用 web_search
            {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_search_1",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"query": "双足机器人最新步态"}),
                        },
                    }
                ],
            },
            # 第 2 轮: LLM 决定阅读返回的具体正文
            {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_read_1",
                        "function": {
                            "name": "read_web_article",
                            "arguments": json.dumps({"url": "https://robotics-journal.org/bipedal-gait-2026"}),
                        },
                    }
                ],
            },
            # 第 3 轮: LLM 总结探索结论
            {
                "content": "通过阅读该文章，了解到2026年开源双足机器人普遍引入了强化学习实时摆动脚控制，稳定性提升了3倍。",
                "tool_calls": [],
            },
        ]

        # 模拟 web_search 与 read_web_article
        with patch.object(explorer, "_call_llm", side_effect=mock_llm_responses):
            with patch("core.utils.web_article_fetcher.fetch_web_article") as mock_fetch:
                mock_fetch.return_value = {
                    "status": "success",
                    "url": "https://robotics-journal.org/bipedal-gait-2026",
                    "title": "2026开源双足机器人运动控制突破",
                    "content": "通过阅读该文章，了解到2026年开源双足机器人普遍引入了强化学习实时摆动脚控制，稳定性提升了3倍。",
                    "read_chars": 65,
                    "is_partial": False,
                }
                with patch("plugins_func.functions.web_search.web_search", return_value="搜索到最新论文：2026开源双足机器人运动控制突破"):
                    # 执行自主探索
                    res = await explorer.run_exploration_round(focus_topic="双足机器人步态")
                    self.assertEqual(res["status"], "success")
                    self.assertEqual(res["searches"], 1)
                    self.assertEqual(res["reads"], 1)
                    self.assertIsNotNone(res["topic_id"])

        # 验证产生的谈资已存入谈资池，状态为 candidate
        topics = self.mgr.list_topics(status=TopicStatus.CANDIDATE)
        self.assertEqual(len(topics), 1)
        cand_topic = topics[0]
        self.assertIn("双足机器人", cand_topic["title"])

        # 模拟白天 15:00 (非安静时段)，静默触发主动搭话
        mock_day_time = time.struct_time((2026, 11, 8, 15, 0, 0, 6, 312, 0))
        with patch("time.localtime", return_value=mock_day_time):
            # 模拟 LLM 主动搭话生成
            mock_choice = MagicMock()
            mock_choice.message.content = "[T:轻快] 老大，我刚才看到双足机器人的最新算法好酷呀！"
            conn.llm.client.chat.completions.create.return_value = MagicMock(choices=[mock_choice])

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

        # 此时音频正在合成发送阶段，生命周期处于 pending，谈资尚未晋级 shared
        current_sid = conn.sentence_id
        self.assertIsNotNone(current_sid)
        self.assertEqual(conn.get_proactive_status(current_sid), "pending")
        self.assertEqual(self.mgr.list_topics(status=TopicStatus.CANDIDATE)[0]["status"], TopicStatus.CANDIDATE.value)

        # 模拟音频帧真实在网络发送成功，触发 on_proactive_audio_sent 回调
        conn.on_proactive_audio_sent(current_sid)
        self.assertEqual(conn.get_proactive_status(current_sid), "sent")

        # 验证谈资状态机原子晋级为 shared
        shared_topics = self.mgr.list_topics(status=TopicStatus.SHARED)
        self.assertEqual(len(shared_topics), 1)
        self.assertEqual(shared_topics[0]["id"], cand_topic["id"])

        # 验证短期会话历史 dialogue 已收录该句主动搭话，确保老大后续追问能连贯接上
        self.assertTrue(any("双足机器人" in m.content for m in conn.dialogue.dialogue))

    # =========================================================================
    # 8. 工单3复审负向与边界强化测试 (Tests 11–16)
    # =========================================================================

    def test_11_ssrf_pinned_ip_and_timeout_guard(self):
        """[P1] SSRF物理IP强绑定、重定向逐跳校验、Host保留与5秒总超时防御"""
        import socket
        import urllib.error
        import urllib.request
        from core.utils.web_article_fetcher import (
            check_safe_url_target,
            SafeHTTPConnection,
            SafeRedirectHandler,
        )

        # 1. 验证目标检测：阻止回环、私网与受限地址
        for bad_url in [
            "http://127.0.0.1:8080/admin",
            "http://localhost:3000/",
            "http://192.168.1.1/",
            "http://10.0.0.1/status",
            "http://[::1]/secret",
            "http://[::ffff:127.0.0.1]/test",
        ]:
            safe, err, _ = check_safe_url_target(bad_url)
            self.assertFalse(safe, f"应该拦截恶意地址: {bad_url}")

        # 2. 验证 SafeHTTPConnection 物理连接层断言：当目标绑定为回环IP时拒绝连接
        conn_bad = SafeHTTPConnection("127.0.0.1", "evil.com", 80)
        with self.assertRaises(urllib.error.URLError) as ctx:
            conn_bad.connect()
        self.assertIn("SSRF Blocked", str(ctx.exception))

        # 3. 验证 Host 标头保留原始域名而不是被替换为 IP
        conn_host = SafeHTTPConnection("93.184.216.34", "example.com", 80)
        mock_headers = {}
        with patch.object(conn_host, "putheader", side_effect=lambda k, v: mock_headers.update({k: v})):
            with patch("http.client.HTTPConnection.putrequest"):
                conn_host.putrequest("GET", "/index.html")
        self.assertEqual(mock_headers.get("Host"), "example.com")

        # 4. 验证 SafeRedirectHandler 逐跳检查：若重定向目标为内网则抛出 HTTPError 403
        redirect_handler = SafeRedirectHandler()
        fake_req = urllib.request.Request("http://example.com/redirect")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            redirect_handler.redirect_request(fake_req, None, 302, "Found", {}, "http://127.0.0.1/internal")
        self.assertEqual(ctx.exception.code, 403)

        # 5. 验证统一 5 秒总超时 deadline
        conn_timeout = SafeHTTPConnection("93.184.216.34", "example.com", 80, deadline=time.monotonic() - 1.0)
        with self.assertRaises(socket.timeout) as ctx:
            conn_timeout.connect()
        self.assertIn("超时", str(ctx.exception))

    async def test_12_turn_source_snapshot_isolation(self):
        """[P1] 回合来源快照强传递与跨回合隔离：严禁回退/修改共享连接属性"""
        from core.providers.tools.unified_tool_handler import UnifiedToolHandler

        # 构造一个连接，其动态共享属性已被新回合并发修改为 Master
        conn = MagicMock()
        conn.last_speaker_is_master = True
        conn.current_speaker = "老大"
        conn.current_source_snapshot = self.master_source
        conn.is_autonomous_task = False
        conn.config = {}

        handler = UnifiedToolHandler(conn)
        conn.func_handler = handler

        # 模拟上一回合由访客小王（BYSTANDER）发起的异步工具调用（携带 bystander_source 快照）
        bystander_call = {
            "name": "select_voice",
            "arguments": json.dumps({"action": "switch", "voice_name": "zh_male_m191_uranus_bigtts"}),
            "source_snapshot": self.bystander_source,
        }

        # 派发入口处理该函数调用
        res = await handler.handle_llm_function_call(conn, bystander_call)
        # 断言：必须严格使用本次调用绑定的 bystander_source 进行鉴权，而不是 conn 当前的 Master 身份
        # 旁人无权修改音色，被权限拦截
        self.assertIn("权限", res.response)

        # 验证自主探索器 _execute_tool 不会污染 conn 属性
        explorer = AutonomousExplorer(conn)
        auto_source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        with patch.object(handler.tool_manager, "execute_tool", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = ActionResponse(Action.REQLLM, "ok")
            await explorer._execute_tool("search_notes", {"keywords": "test"}, auto_source)
            # conn 的 is_autonomous_task 依然保持 False，不受篡改
            self.assertFalse(conn.is_autonomous_task)

    async def test_13_explorer_text_result_and_async_search_await(self):
        """[P1] 探索器解析契约统一（纯文本与JSON）与备用路径异步搜索正确await"""
        conn = MagicMock()
        conn.config = {}
        conn.func_handler = None  # 禁用 func_handler，验证备用直接执行路径
        explorer = AutonomousExplorer(conn)

        # 1. 测试真实正文工具直接返回纯文本说明（非JSON）时，探索器能够正确提炼候选谈资
        tools_executed_text = [
            {
                "name": "read_web_article",
                "result": (
                    "【成功阅读网页】标题: 具身智能双足机器人2026进展\n"
                    "真实URL: https://embodied-ai.org/bipedal-2026\n"
                    "阅读字数: 300 字 (已截取前6000字)\n\n"
                    "正文内容:\n最新的强化学习模型大幅降低了双足机器人摔倒率，实现了平稳跨越复杂障碍物。"
                ),
            }
        ]
        topic = explorer._parse_topic_from_text("总结完成", tools_executed_text)
        self.assertIsNotNone(topic)
        self.assertEqual(topic["title"], "具身智能双足机器人2026进展")
        self.assertEqual(topic["url"], "https://embodied-ai.org/bipedal-2026")
        self.assertTrue(topic["is_partial"])
        self.assertIn("最新的强化学习模型", topic["summary"])

        # 2. 测试备用路径中 web_search 为 async coroutine function 时被正确 await
        async def mock_async_search(connection, query=""):
            return ActionResponse(Action.REQLLM, "异步搜索返回内容", None)

        auto_source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        with patch("plugins_func.functions.web_search.web_search", new=mock_async_search):
            res_str = await explorer._execute_tool("web_search", {"query": "双足机器人"}, auto_source)
            self.assertEqual(res_str, "异步搜索返回内容")

    async def test_14_kill_switch_blocks_proactive_speaking_and_gates(self):
        """[P1] 全局暂停 (Kill-Switch) 彻底覆盖主动搭话模型请求与扬声器发声门禁"""
        conn = MagicMock()
        conn.llm = MagicMock()
        conn.config = {"prompt": "你叫小肥鱼"}
        conn.logger = MagicMock()
        conn.turn_source_snapshots = {}
        conn.is_proactive_speaking = False
        conn.proactive_status = {}
        conn.set_proactive_status = lambda sid, st: conn.proactive_status.update({sid: st})
        conn.get_proactive_status = lambda sid: conn.proactive_status.get(sid)

        # 绑定 ConnectionHandler 中的 proactive_speak 实现
        from core.connection import ConnectionHandler
        conn.proactive_speak = ConnectionHandler.proactive_speak.__get__(conn, ConnectionHandler)

        # 1. 全局暂停下调用 proactive_speak：立刻返回，绝不请求 LLM
        self.mgr.set_paused(True, self.master_source)
        fake_time_struct = time.struct_time((2026, 11, 8, 15, 0, 0, 6, 312, 0))
        with patch("time.localtime", return_value=fake_time_struct):
            await conn.proactive_speak()
            self.assertFalse(conn.llm.client.chat.completions.create.called)

        # 2. 模拟 LLM 请求生成期间被触发一键暂停：发声前门禁复查拦截，中止主动发声
        self.mgr.set_paused(False, self.master_source)
        mock_choice = MagicMock()
        mock_choice.message.content = "[T:轻快] 老大写代码辛苦啦！"

        def _simulate_pause_during_llm(**kwargs):
            self.mgr.set_paused(True, self.master_source)
            return MagicMock(choices=[mock_choice])

        conn.llm.client.chat.completions.create.side_effect = _simulate_pause_during_llm

        with patch("time.localtime", return_value=fake_time_struct):
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock) as mock_tts:
                await conn.proactive_speak()
                # 验证发声协议 start 未被调用，扬声器未被开启
                self.assertFalse(mock_tts.called)
                # 验证主动搭话状态被标记为 aborted
                self.assertEqual(conn.get_proactive_status(conn.sentence_id), "aborted")
                self.assertFalse(conn.is_proactive_speaking)

    async def test_15_device_voice_sync_receipt_and_mcp_reinject(self):
        """[P1] 换声端到端等待回执（核验超时与部分成功）与MCP就绪自动回灌"""
        import concurrent.futures
        from plugins_func.functions.manage_voice import select_voice, reinject_device_voice_profile

        # 1. 模拟设备端 MCP 同步超时：如实报告部分成功
        mock_conn = MagicMock()
        mock_conn.mcp_client = MagicMock()
        mock_conn.mcp_client.has_tool = MagicMock(return_value=True)
        mock_conn.current_source_snapshot = self.master_source
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_conn.loop = mock_loop

        mock_fut = concurrent.futures.Future()
        mock_fut.set_exception(concurrent.futures.TimeoutError())

        def _fake_threadsafe(coro, loop):
            coro.close()
            return mock_fut

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_fake_threadsafe):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("设备响应超时", resp.result)

        # 2. 模拟 MCP 就绪 / 重连后的音色档案自动回灌
        # 先将当前音色设为云舟2.0
        self.mgr.set_voice("zh_male_m191_uranus_bigtts", self.master_source)
        with patch("core.providers.tools.device_mcp.mcp_handler.call_mcp_tool", new_callable=AsyncMock) as mock_call_mcp:
            mock_call_mcp.return_value = "yunzhou"
            await reinject_device_voice_profile(mock_conn)
            self.assertTrue(mock_call_mcp.called)
            call_args = mock_call_mcp.call_args[0]
            # 验证回灌的档案为 yunzhou
            self.assertIn('"profile": "yunzhou"', call_args[3])

    def test_16_recall_recent_hard_budget_and_no_volume_night_clamp(self):
        """[P2] recall_recent首条记录超长严格截断与Guard无夜间音量<=35限制"""
        from core.utils.memory_obsidian import read_recent_events
        from core.utils.tool_guard import ToolExecutionGuard

        # 1. 测试 recall_recent 对单条/首条 10006 字符超长记录的严格预算截断
        event_file = os.path.join(self.test_dir, "2026-11.md")
        os.makedirs(self.test_dir, exist_ok=True)
        long_assistant_text = "超长回复内容" * 1668  # 10008 字符
        with open(event_file, "w", encoding="utf-8") as f:
            f.write(f"- 14:00 `[老大]` 老大问了一个很长的问题\n  → {long_assistant_text}\n")

        with patch("core.utils.memory_obsidian.EVENT_DIR", self.test_dir):
            res = read_recent_events(limit=10, max_chars=200)
            entries = res.get("entries", [])
            self.assertTrue(len(entries) > 0)
            total_chars = sum(len(e["user"]) + len(e["assistant"]) for e in entries)
            # 严格受控于 200 字符预算内，绝不受单条超长逃逸
            self.assertLessEqual(total_chars, 200)

        # 2. 验证 Guard 已彻底移除夜间音量<=35规则：主人夜间设置 60 不被 clamp 到 35
        night_time_struct = time.struct_time((2026, 11, 8, 2, 0, 0, 6, 312, 0))
        with patch("time.localtime", return_value=night_time_struct):
            allowed, rej, safe_args = ToolExecutionGuard.intercept_pre_execution(
                self.mock_conn,
                "self.audio_speaker.set_volume",
                {"volume": 60},
                source_snapshot=self.master_source,
            )
            self.assertTrue(allowed)
            self.assertIsNone(rej)
            self.assertEqual(safe_args.get("volume"), 60)

    async def test_17_voice_profile_receipt_validation_negative(self):
        """[P1 负向用例] 换声回执核验：设备返回 false、返回小何、缺少工具及回灌失败均如实判定为部分失败"""
        import concurrent.futures
        from plugins_func.functions.manage_voice import select_voice, reinject_device_voice_profile

        mock_conn = MagicMock()
        mock_conn.current_source_snapshot = self.master_source
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_conn.loop = mock_loop

        # 场景 A: 设备返回 false -> 必须判定为部分失败
        mock_mcp = MagicMock()
        mock_mcp.has_tool = MagicMock(return_value=True)
        mock_conn.mcp_client = mock_mcp

        def _make_fut(res):
            f = concurrent.futures.Future()
            f.set_result(res)
            return f

        def _threadsafe_false(coro, loop):
            coro.close()
            return _make_fut(False)

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_false):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("设备返回失败", resp.result)

        # 场景 B: 目标为云舟 (yunzhou)，设备返回小何 (xiaohe) -> 实际与目标不符，判定为部分失败
        def _threadsafe_xiaohe(coro, loop):
            coro.close()
            return _make_fut("xiaohe")

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_xiaohe):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("不符", resp.result)

        # 场景 B2: 目标为云舟，设备返回 {"success": True, "voice": "xiaohe"} 仍需准确识别档案并判定不符
        def _threadsafe_voice_key(coro, loop):
            coro.close()
            return _make_fut({"success": True, "voice": "xiaohe"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_voice_key):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("不符", resp.result)

        # 场景 B3: 设备返回单引号字典文本 "{'profile': 'xiaohe'}" 也能正确识别并判定不符
        def _threadsafe_single_quote(coro, loop):
            coro.close()
            return _make_fut("{'profile': 'xiaohe'}")

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_single_quote):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("不符", resp.result)

        # 场景 B4: 设备返回错误字典 {"isError": True, "error": "device busy"}
        def _threadsafe_error_dict(coro, loop):
            coro.close()
            return _make_fut({"isError": True, "error": "device busy"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_error_dict):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("device busy", resp.result)

        # 场景 B5: 目标为云舟，设备返回 {"profile": "yunzhou", "actual": "xiaohe"} -> actual 优先级最高且不符，判定为部分失败
        def _threadsafe_conflict_actual(coro, loop):
            coro.close()
            return _make_fut({"profile": "yunzhou", "actual": "xiaohe"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_conflict_actual):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("不符", resp.result)

        # 场景 B6: 未知档案 ("alien_voice") 绝不默认映射为小何，严格判定不符/未知
        def _threadsafe_unknown_voice(coro, loop):
            coro.close()
            return _make_fut({"voice": "alien_voice"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_unknown_voice):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_female_xiaohe_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertTrue("未知" in resp.result or "不符" in resp.result)

        # 场景 B7: 设备返回 True 或 {"success": True}，没有证明实际档案
        # 当缺少查询状态工具时，必须如实判定为部分失败
        def _threadsafe_true(coro, loop):
            coro.close()
            return _make_fut(True)

        mock_mcp.has_tool = MagicMock(side_effect=lambda t: t == "self.set_voice_profile")
        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_true):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("未证明实际生效档案", resp.result)

        # 场景 B7b: 设备返回 {"success": True}，但缺少 actual/profile 证明
        def _threadsafe_success_true(coro, loop):
            coro.close()
            return _make_fut({"success": True})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_success_true):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("未证明实际生效档案", resp.result)

        # 场景 B7c: 设备返回纯文本 "ok"
        def _threadsafe_ok(coro, loop):
            coro.close()
            return _make_fut("ok")

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_ok):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("部分成功", resp.result)
            self.assertIn("未证明实际生效档案", resp.result)

        # 场景 B8: 设备返回 True，但支持通过 self.get_device_status 查询设备状态进行二次核验
        call_count = 0
        def _threadsafe_query_flow(coro, loop):
            nonlocal call_count
            call_count += 1
            coro.close()
            if call_count == 1:
                return _make_fut(True)  # set_voice_profile 返回 True
            else:
                return _make_fut({"voice_profile": "yunzhou"})  # 查询状态返回云舟

        mock_mcp.has_tool = MagicMock(return_value=True)
        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_query_flow):
            resp = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("音色已切换为 zh_male_m191_uranus_bigtts", resp.result)
            self.assertNotIn("部分成功", resp.result)

        # 场景 B9: 未知档案白名单拒绝：_to_device_profile 对未知音色一律返回 None，不默认回退小何
        from plugins_func.functions.manage_voice import _to_device_profile, _verify_device_profile_response
        self.assertIsNone(_to_device_profile("alien_sound"))
        self.assertIsNone(_to_device_profile(""))
        self.assertEqual(_to_device_profile("zh_female_xiaohe_uranus_bigtts"), "xiaohe")
        self.assertEqual(_to_device_profile("zh_male_m191_uranus_bigtts"), "yunzhou")

        # 目标档案若不在白名单 (xiaohe/yunzhou)，_verify_device_profile_response 必须直接拒绝
        ok_unknown, err_unknown = _verify_device_profile_response("alien_voice", {"profile": "alien_voice"})
        self.assertFalse(ok_unknown)
        self.assertIn("不符合白名单契约", err_unknown)

        # 场景 C: 设备缺少设置工具 (has_tool 为 False) -> 判定为部分失败
        mock_mcp.has_tool = MagicMock(return_value=False)
        resp_no_tool = select_voice(mock_conn, action="switch", voice_name="zh_male_m191_uranus_bigtts")
        self.assertEqual(resp_no_tool.action, Action.REQLLM)
        self.assertIn("部分成功", resp_no_tool.result)
        self.assertIn("缺少音色设置工具", resp_no_tool.result)

        # 场景 D: 重连回灌复用相同核验：设备返回小何或缺少工具时报告失败
        mock_mcp.has_tool = MagicMock(return_value=True)
        self.mgr.set_voice("zh_male_m191_uranus_bigtts", self.master_source)
        with patch("core.providers.tools.device_mcp.mcp_handler.call_mcp_tool", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = "xiaohe"  # 目标为 yunzhou 却返回 xiaohe
            ok, err = await reinject_device_voice_profile(mock_conn)
            self.assertFalse(ok)
            self.assertIn("不符", err)

        mock_mcp.has_tool = MagicMock(return_value=False)
        ok_no_tool, err_no_tool = await reinject_device_voice_profile(mock_conn)
        self.assertFalse(ok_no_tool)
        self.assertIn("缺少音色设置工具", err_no_tool)

        # 场景 D2: 重连回灌时若状态管理器内档案未知，绝对禁止默认回退至小何，必须报错
        mock_mcp.has_tool = MagicMock(return_value=True)
        with patch.object(self.mgr, "get_voice_profile", return_value={"current": "zh_alien_custom_voice"}):
            ok_bad_profile, err_bad_profile = await reinject_device_voice_profile(mock_conn)
            self.assertFalse(ok_bad_profile)
            self.assertIn("未知", err_bad_profile)

    async def test_18_handshake_pause_aborts_tts_and_audio(self):
        """[P1 负向用例] 真实生命周期测试：暂停拦截、sent 历史保护、恢复后旧帧永久丢弃及旧句A/新句B隔离"""
        from core.connection import ConnectionHandler
        from core.handle.sendAudioHandle import _do_send_audio, _start_background_sender
        from core.utils.audioRateController import AudioRateController
        from core.utils.dialogue import Dialogue

        conn = MagicMock()
        conn.logger = self.mock_conn.logger
        conn.session_id = "test_handshake_pause"
        conn.features = {"emoji": False}
        conn.tts = MagicMock()
        conn.client_is_speaking = False
        conn.is_proactive_speaking = False
        conn.proactive_sentence_ids = set()
        conn.proactive_speech_status = {}
        conn._pending_proactive_texts = {}
        conn._cancelled_proactive_sentences = set()
        conn.dialogue = Dialogue()
        conn.client_abort = False
        conn.conn_from_mqtt_gateway = False
        conn.websocket = MagicMock()
        conn.websocket.send = AsyncMock()
        conn.llm = MagicMock()
        conn.config = {"prompt": "你叫小肥鱼"}
        conn.turn_source_snapshots = {}

        # 绑定 ConnectionHandler 真实的生命周期与状态方法
        conn.set_proactive_status = ConnectionHandler.set_proactive_status.__get__(conn, ConnectionHandler)
        conn.get_proactive_status = ConnectionHandler.get_proactive_status.__get__(conn, ConnectionHandler)
        conn.is_proactive_cancelled = ConnectionHandler.is_proactive_cancelled.__get__(conn, ConnectionHandler)
        conn.mark_proactive_sentence_cancelled = ConnectionHandler.mark_proactive_sentence_cancelled.__get__(conn, ConnectionHandler)
        conn._commit_proactive_dialogue = ConnectionHandler._commit_proactive_dialogue.__get__(conn, ConnectionHandler)
        conn._rollback_proactive_dialogue = ConnectionHandler._rollback_proactive_dialogue.__get__(conn, ConnectionHandler)
        conn.on_proactive_audio_sent = ConnectionHandler.on_proactive_audio_sent.__get__(conn, ConnectionHandler)
        conn.proactive_speak = ConnectionHandler.proactive_speak.__get__(conn, ConnectionHandler)

        fake_time_struct = time.struct_time((2026, 11, 8, 15, 0, 0, 6, 312, 0))
        mock_choice = MagicMock()
        mock_choice.message.content = "[T:轻快] 老大辛苦啦！"
        conn.llm.client.chat.completions.create.return_value = MagicMock(choices=[mock_choice])

        # 1. 场景一：pending 阶段握手期间暂停系统 -> 状态转为 aborted，tts 撤销
        async def _fake_send_tts(c, state, text=None):
            if state == "start":
                self.mgr.set_paused(True, self.master_source)

        with patch("time.localtime", return_value=fake_time_struct):
            with patch("core.handle.sendAudioHandle.send_tts_message", side_effect=_fake_send_tts):
                await conn.proactive_speak()

                # 验证：tts_one_sentence 绝不能被调用
                self.assertFalse(conn.tts.tts_one_sentence.called)
                self.assertFalse(conn.is_proactive_speaking)
                self.assertFalse(conn.client_is_speaking)
                self.assertEqual(len(conn._pending_proactive_texts), 0)
                self.assertEqual(conn.get_proactive_status(conn.sentence_id), "aborted")

        # 2. 场景二：sent 状态遇暂停，保留送达历史，恢复后旧帧永久丢弃
        self.mgr.set_paused(False, self.master_source)
        sid_sent = "sid_sent_proactive_123"
        conn.sentence_id = sid_sent
        conn.proactive_sentence_ids.add(sid_sent)
        conn._pending_proactive_texts[sid_sent] = "首帧已发主动句"
        conn.set_proactive_status(sid_sent, "pending")

        # 触发首帧发送：真实生命周期推进为 sent 并登记进 dialogue 历史
        conn.on_proactive_audio_sent(sid_sent)
        self.assertEqual(conn.get_proactive_status(sid_sent), "sent")
        self.assertEqual(len(conn.dialogue.dialogue), 1)
        self.assertEqual(conn.dialogue.dialogue[0].content, "首帧已发主动句")

        # 此时系统被置为暂停
        self.mgr.set_paused(True, self.master_source)

        # 模拟后台发送回调触发（带真实 rate_controller）
        rate_controller = AudioRateController(frame_duration=20)
        flow_ctrl = {"packet_count": 1, "sequence": 1, "sentence_id": sid_sent}

        # 启动后台发送，并向队列中加入后续音频帧
        _start_background_sender(conn, rate_controller, flow_ctrl)
        rate_controller.add_audio(b"opus_subsequent_frame_1", sid_sent)
        await asyncio.sleep(0.05)

        # 验证遇暂停后：保留 sent 历史不撤销，但句子被标记为 cancelled
        self.assertEqual(conn.get_proactive_status(sid_sent), "sent")
        self.assertEqual(len(conn.dialogue.dialogue), 1)
        self.assertTrue(conn.is_proactive_cancelled(sid_sent))

        # 恢复暂停状态（恢复为运行态）
        self.mgr.set_paused(False, self.master_source)
        # 恢复后即使再次尝试向 rate_controller 灌入该旧句音频帧，必须永久丢弃，绝不再调用 websocket.send 发送
        conn.websocket.send.reset_mock()
        flow_ctrl2 = {"packet_count": 2, "sequence": 2, "sentence_id": sid_sent}
        await _do_send_audio(conn, b"opus_leftover_frame_after_unpause", flow_ctrl2, sentence_id=sid_sent)
        self.assertFalse(conn.websocket.send.called)

        # 3. 场景三：旧句A 等待期间切入新主人句B -> 旧句取消分支绝不误停新主人句B
        self.mgr.set_paused(False, self.master_source)
        sid_B = "master_turn_B"
        recorded_sid_A = None

        tts_messages_sent = []
        async def _record_tts(c, state, text=None):
            nonlocal recorded_sid_A
            tts_messages_sent.append((state, text))
            if state == "start":
                # 记录旧句A生成的 sentence_id，并立即切入主人新回合B
                recorded_sid_A = conn.sentence_id
                conn.sentence_id = sid_B
                conn.client_is_speaking = True
                conn.is_proactive_speaking = False

        conn.llm.client.chat.completions.create.return_value = MagicMock(choices=[mock_choice])

        with patch("time.localtime", return_value=fake_time_struct):
            with patch("core.handle.sendAudioHandle.send_tts_message", side_effect=_record_tts):
                await conn.proactive_speak()

                # 验证：旧句 A 仅清理自身状态，标记为 aborted
                self.assertIsNotNone(recorded_sid_A)
                self.assertEqual(conn.get_proactive_status(recorded_sid_A), "aborted")
                self.assertNotIn(recorded_sid_A, conn._pending_proactive_texts)

                # 关键验证：主人新回合 B 的 speaking 标志绝不被置为 False！
                self.assertTrue(conn.client_is_speaking)
                # 关键验证：绝不向新回合发送 stop 消息误停主人新播报！
                stop_states = [s for s, t in tts_messages_sent if s == "stop"]
                self.assertEqual(len(stop_states), 0)

        # 4. 场景四：旧主动句 A 在后台合成产生 LAST 包，到达 sendAudioMessage 时连接已切入主人回合 B
        # 验证：旧句 LAST 包绝对禁止向主人回合 B 发送 stop 消息，且禁止将 client_is_speaking 置为 False
        from core.handle.sendAudioHandle import sendAudioMessage, SentenceType
        conn.sentence_id = sid_B
        conn.client_is_speaking = True
        tts_stop_sent = []
        async def _check_stop_tts(c, state, text=None, sentence_id=None):
            if state == "stop":
                tts_stop_sent.append(sentence_id)

        with patch("core.handle.sendAudioHandle.send_tts_message", side_effect=_check_stop_tts):
            await sendAudioMessage(conn, SentenceType.LAST, [b"leftover_frame_A"], "旧句A收尾", sentence_id=recorded_sid_A)
            # 验证：旧句 A 的 LAST 包绝不能触发向连接发送 stop
            self.assertEqual(len(tts_stop_sent), 0)
            self.assertTrue(conn.client_is_speaking)
            self.assertTrue(conn.is_proactive_cancelled(recorded_sid_A))

    def test_19_dns_resolution_deadline_and_budget_constraint(self):
        """[P2 负向用例] DNS解析阻塞与正文读取受总预算严格约束，遇慢DNS或慢正文流在预算内超时返回"""
        from core.utils.web_article_fetcher import check_safe_url_target, fetch_web_article

        def _slow_getaddrinfo(*args, **kwargs):
            time.sleep(0.15)  # 模拟 150ms 慢 DNS
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]

        with patch("socket.getaddrinfo", side_effect=_slow_getaddrinfo):
            # 给予 20ms (0.02s) 预算
            t0 = time.monotonic()
            safe, err, ip = check_safe_url_target("http://example.com/page", timeout=0.03)
            elapsed = time.monotonic() - t0

            # 必须在超时预算内返回，绝不能耗时数百毫秒
            self.assertFalse(safe)
            self.assertIn("超时", err)
            self.assertLess(elapsed, 0.30)

            # 通过 fetch_web_article 端到端校验超时
            t0 = time.monotonic()
            res = fetch_web_article("http://example.com/page", timeout=0.03)
            elapsed = time.monotonic() - t0
            self.assertEqual(res["status"], "error")
            self.assertIn("超时", res["error"])
            self.assertLess(elapsed, 0.30)

        # 测试慢正文流式读取累计突破预算：持续收到数据但累计耗时突破预算时严格超时截断
        class SlowStreamingResponse:
            def __init__(self):
                self.headers = MagicMock()
                self.headers.get_content_type.return_value = "text/html"
                self.headers.get_content_charset.return_value = "utf-8"
                self.read_count = 0

            def geturl(self):
                return "https://example.com/slow_article"

            def read(self, amt=None):
                self.read_count += 1
                time.sleep(0.04)  # 每次读取 40ms
                return b"<div>Slow stream content chunk</div>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = SlowStreamingResponse()
                t0 = time.monotonic()
                res = fetch_web_article("https://example.com/slow_article", timeout=0.06)
                elapsed = time.monotonic() - t0

                # 预算为 60ms，持续收到数据累计耗时超过 60ms 时必须立即触发超时截断并返回 error
                self.assertEqual(res["status"], "error")
                self.assertIn("超时", res["error"])
                self.assertLess(elapsed, 0.30)

        # 测试 40ms 紧凑预算下的持续慢灌水流：每次读取 15ms，多次累计超过 40ms 必须立即超时返回，实际耗时远低于 200ms
        class SlowTrickleStreamingResponse:
            def __init__(self):
                self.headers = MagicMock()
                self.headers.get_content_type.return_value = "text/html"
                self.headers.get_content_charset.return_value = "utf-8"
                self.read_count = 0

            def geturl(self):
                return "https://example.com/trickle_article"

            def read(self, amt=None):
                self.read_count += 1
                time.sleep(0.015)  # 每次读取 15ms
                return b"<div>trickle chunk</div>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = SlowTrickleStreamingResponse()
                t0 = time.monotonic()
                res = fetch_web_article("https://example.com/trickle_article", timeout=0.04)
                elapsed = time.monotonic() - t0

                self.assertEqual(res["status"], "error")
                self.assertIn("超时", res["error"])
                self.assertLess(elapsed, 0.30)

    def test_20_single_host_header_generation(self):
        """[P2 负向用例] HTTP与HTTPS请求通过urllib真实opener绝不生成两条Host标头，正确处理HTTP443与IPv6"""
        import io
        import urllib.request
        from core.utils.web_article_fetcher import SafeHTTPHandler, SafeHTTPSHandler, format_host_header

        sent_http_packets = []

        class MockSocketHTTP:
            def close(self): pass
            def sendall(self, b): sent_http_packets.append(b)
            def settimeout(self, t): pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")

        # 1. 验证 HTTP Handler
        opener_http = urllib.request.build_opener(SafeHTTPHandler)
        req_http = urllib.request.Request("http://example.com/test_host")
        req_http._pinned_ip = "93.184.216.34"
        req_http._deadline = time.monotonic() + 5.0

        with patch("socket.create_connection", return_value=MockSocketHTTP()):
            opener_http.open(req_http, timeout=5.0)

        raw_http_headers = b"".join(sent_http_packets).decode("latin1")
        self.assertEqual(raw_http_headers.count("Host:"), 1)
        self.assertIn("Host: example.com\r\n", raw_http_headers)

        # 2. 验证 HTTPS Handler (带非标准端口 8443)
        sent_https_packets = []

        class MockSocketHTTPS:
            def close(self): pass
            def sendall(self, b): sent_https_packets.append(b)
            def settimeout(self, t): pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")

        opener_https = urllib.request.build_opener(SafeHTTPSHandler)
        req_https = urllib.request.Request("https://example.com:8443/test_host")
        req_https._pinned_ip = "93.184.216.34"
        req_https._deadline = time.monotonic() + 5.0

        with patch("socket.create_connection", return_value=MockSocketHTTPS()):
            with patch("ssl.SSLContext.wrap_socket", side_effect=lambda s, server_hostname: s):
                opener_https.open(req_https, timeout=5.0)

        raw_https_headers = b"".join(sent_https_packets).decode("latin1")
        self.assertEqual(raw_https_headers.count("Host:"), 1)
        self.assertIn("Host: example.com:8443\r\n", raw_https_headers)

        # 3. 验证 HTTP 443 端口绝不省略端口号，HTTP 80 正确省略
        self.assertEqual(format_host_header("example.com", 443, is_ssl=False), "example.com:443")
        self.assertEqual(format_host_header("example.com", 80, is_ssl=False), "example.com")
        self.assertEqual(format_host_header("example.com", 443, is_ssl=True), "example.com")
        self.assertEqual(format_host_header("example.com", 80, is_ssl=True), "example.com:80")

        # 4. 验证 IPv6 地址完整保留且加方括号，冒号不被拆坏
        self.assertEqual(format_host_header("2001:db8::1", 80, is_ssl=False), "[2001:db8::1]")
        self.assertEqual(format_host_header("[2001:db8::1]", 80, is_ssl=False), "[2001:db8::1]")
        self.assertEqual(format_host_header("2001:db8::1", 443, is_ssl=False), "[2001:db8::1]:443")
        self.assertEqual(format_host_header("2001:db8::1", 443, is_ssl=True), "[2001:db8::1]")
        self.assertEqual(format_host_header("2001:db8::1", 8443, is_ssl=True), "[2001:db8::1]:8443")

        # 5. 端到端验证 HTTP 请求发往 443 端口时的 Host wire 标头格式
        sent_http_443_packets = []
        class MockSocketHTTP443:
            def close(self): pass
            def sendall(self, b): sent_http_443_packets.append(b)
            def settimeout(self, t): pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")

        opener_http_443 = urllib.request.build_opener(SafeHTTPHandler)
        req_http_443 = urllib.request.Request("http://example.com:443/test_host")
        req_http_443._pinned_ip = "93.184.216.34"
        req_http_443._deadline = time.monotonic() + 5.0

        with patch("socket.create_connection", return_value=MockSocketHTTP443()):
            opener_http_443.open(req_http_443, timeout=5.0)

        raw_headers_443 = b"".join(sent_http_443_packets).decode("latin1")
        self.assertEqual(raw_headers_443.count("Host:"), 1)
        self.assertIn("Host: example.com:443\r\n", raw_headers_443)

        # 6. 端到端验证 HTTP IPv6 wire 标头格式带方括号且冒号不被破坏
        sent_http_ipv6_packets = []
        class MockSocketHTTPIPv6:
            def close(self): pass
            def sendall(self, b): sent_http_ipv6_packets.append(b)
            def settimeout(self, t): pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")

        opener_http_ipv6 = urllib.request.build_opener(SafeHTTPHandler)
        req_http_ipv6 = urllib.request.Request("http://[2606:4700:4700::1111]/test_ipv6")
        req_http_ipv6._pinned_ip = "2606:4700:4700::1111"
        req_http_ipv6._deadline = time.monotonic() + 5.0

        with patch("socket.create_connection", return_value=MockSocketHTTPIPv6()):
            opener_http_ipv6.open(req_http_ipv6, timeout=5.0)

        raw_headers_ipv6 = b"".join(sent_http_ipv6_packets).decode("latin1")
        self.assertEqual(raw_headers_ipv6.count("Host:"), 1)
        self.assertIn("Host: [2606:4700:4700::1111]\r\n", raw_headers_ipv6)

        # 7. 端到端验证 HTTPS 80 端口 wire 标头绝不省略 :80
        sent_https_80_packets = []
        class MockSocketHTTPS80:
            def close(self): pass
            def sendall(self, b): sent_https_80_packets.append(b)
            def settimeout(self, t): pass
            def makefile(self, mode):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")

        opener_https_80 = urllib.request.build_opener(SafeHTTPSHandler)
        req_https_80 = urllib.request.Request("https://example.com:80/test_https_80")
        req_https_80._pinned_ip = "93.184.216.34"
        req_https_80._deadline = time.monotonic() + 5.0

        with patch("socket.create_connection", return_value=MockSocketHTTPS80()):
            with patch("ssl.SSLContext.wrap_socket", side_effect=lambda s, server_hostname: s):
                opener_https_80.open(req_https_80, timeout=5.0)

        raw_headers_https_80 = b"".join(sent_https_80_packets).decode("latin1")
        self.assertEqual(raw_headers_https_80.count("Host:"), 1)
        self.assertIn("Host: example.com:80\r\n", raw_headers_https_80)

    def test_21_restore_default_voice_failure_stops_sync(self):
        """[P2 负向用例] 状态管理器返回 None 时，restore_default 立即返回失败且绝不下发设备同步"""
        from plugins_func.functions.manage_voice import select_voice

        # 模拟系统暂停，普通权限无法恢复默认音色 (返回 None)
        self.mgr.set_paused(True, self.master_source)

        mock_conn = MagicMock()
        mock_conn.current_source_snapshot = self.auto_source  # 非 Master

        with patch("plugins_func.functions.manage_voice._sync_device_voice_profile") as mock_sync:
            resp = select_voice(mock_conn, action="restore_default")
            self.assertEqual(resp.action, Action.REQLLM)
            self.assertIn("失败", resp.result)
            self.assertNotIn("已恢复为默认音色: None", resp.result)
            # 必须停止下发设备同步
            self.assertFalse(mock_sync.called)

    async def test_22_voice_receipt_strict_contract_and_query_fallback(self):
        """[P1 负向用例] 回执严格按冻结契约核验：拒绝 target 猜测与任意文本包含，查态降级与未知档案拦截"""
        from plugins_func.functions.manage_voice import (
            _to_device_profile,
            _verify_device_profile_response,
            _sync_device_voice_profile,
            reinject_device_voice_profile,
        )

        # 1. 验证 _to_device_profile 拒绝模糊包含：unknown_xiaohe、not yunzhou 等一律返回 None
        self.assertIsNone(_to_device_profile("unknown_xiaohe"))
        self.assertIsNone(_to_device_profile("not yunzhou"))
        self.assertIsNone(_to_device_profile("xiaohe_extra"))
        self.assertIsNone(_to_device_profile("not_yunzhou_here"))
        self.assertEqual(_to_device_profile("xiaohe"), "xiaohe")
        self.assertEqual(_to_device_profile("zh_female_xiaohe_uranus_bigtts"), "xiaohe")
        self.assertEqual(_to_device_profile("小何"), "xiaohe")
        self.assertEqual(_to_device_profile("yunzhou"), "yunzhou")
        self.assertEqual(_to_device_profile("zh_male_m191_uranus_bigtts"), "yunzhou")
        self.assertEqual(_to_device_profile("云舟"), "yunzhou")
        self.assertEqual(_to_device_profile("m191"), "yunzhou")

        # 2. 验证 {"success": True, "target": "yunzhou"} 无查态环境时必须被拒绝，绝不能靠 target 猜测成功
        ok, err = _verify_device_profile_response("yunzhou", {"success": True, "target": "yunzhou"})
        self.assertFalse(ok)
        self.assertIn("未证明实际生效档案", err)

        # 3. 验证纯文本包含 "unknown_xiaohe" 与 "not yunzhou" 必须拒绝，绝不能靠文本包含通过
        ok_str1, err_str1 = _verify_device_profile_response("xiaohe", "unknown_xiaohe")
        self.assertFalse(ok_str1)
        self.assertIn("未证明实际生效档案", err_str1)

        ok_str2, err_str2 = _verify_device_profile_response("yunzhou", "not yunzhou")
        self.assertFalse(ok_str2)
        self.assertIn("未证明实际生效档案", err_str2)

        # 4. 字典中携带未知档案或非白名单档案值时，明确报告未知/不符合白名单契约
        ok_d1, err_d1 = _verify_device_profile_response("xiaohe", {"profile": "unknown_xiaohe"})
        self.assertFalse(ok_d1)
        self.assertIn("不符合白名单契约", err_d1)

        ok_d2, err_d2 = _verify_device_profile_response("yunzhou", {"actual": "not yunzhou"})
        self.assertFalse(ok_d2)
        self.assertIn("不符合白名单契约", err_d2)

        ok_d3, err_d3 = _verify_device_profile_response("yunzhou", {"profile": "none"})
        self.assertFalse(ok_d3)
        self.assertIn("不符合白名单契约", err_d3)

        # 5. 显式实际生效字段 (actual_profile, current_profile, 嵌套 result/data) 与 JSON 标量字符串严格接受
        ok_act1, _ = _verify_device_profile_response("yunzhou", {"actual_profile": "yunzhou"})
        self.assertTrue(ok_act1)
        ok_act2, _ = _verify_device_profile_response("yunzhou", {"current_profile": "yunzhou"})
        self.assertTrue(ok_act2)
        ok_act3, _ = _verify_device_profile_response("yunzhou", {"result": {"actual": "yunzhou"}})
        self.assertTrue(ok_act3)
        ok_json_str, _ = _verify_device_profile_response("yunzhou", '"yunzhou"')
        self.assertTrue(ok_json_str)

        # 6. 回执为 {"success": True, "target": "yunzhou"} 时，若有查态工具支持，必须触发查态并在状态符合时通过，不符时失败
        mock_conn = MagicMock()
        mock_mcp = MagicMock()
        mock_loop = asyncio.get_running_loop()
        mock_conn.mcp_client = mock_mcp
        mock_conn.loop = mock_loop
        mock_mcp.has_tool = MagicMock(side_effect=lambda name: name == "self.get_voice_profile")

        import concurrent.futures
        def _make_fut(val):
            f = concurrent.futures.Future()
            f.set_result(val)
            return f

        # 查态返回 yunzhou -> 核验通过
        def _threadsafe_query_yunzhou(coro, loop):
            coro.close()
            return _make_fut({"voice_profile": "yunzhou"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_query_yunzhou):
            ok_q, err_q = _verify_device_profile_response(
                "yunzhou", {"success": True, "target": "yunzhou"},
                conn=mock_conn, mcp=mock_mcp, loop=mock_loop
            )
            self.assertTrue(ok_q)
            self.assertIsNone(err_q)

        # 查态返回 xiaohe -> 核验失败（与目标不符）
        def _threadsafe_query_xiaohe(coro, loop):
            coro.close()
            return _make_fut({"voice_profile": "xiaohe"})

        with patch("asyncio.run_coroutine_threadsafe", side_effect=_threadsafe_query_xiaohe):
            ok_q_mismatch, err_q_mismatch = _verify_device_profile_response(
                "yunzhou", {"success": True, "target": "yunzhou"},
                conn=mock_conn, mcp=mock_mcp, loop=mock_loop
            )
            self.assertFalse(ok_q_mismatch)
            self.assertIn("不符", err_q_mismatch)

    async def test_23_rate_controller_pause_sentence_cancel_and_wait_deadlock_prevention(self):
        """[P1 负向用例] 真实流控器预入帧后暂停/取消：余帧清理、排空事件置位并唤醒等待者，防止永久阻塞"""
        from core.utils.audioRateController import AudioRateController

        rc = AudioRateController(frame_duration=20)
        sent_packets = []
        async def mock_send(packet, sid=None):
            sent_packets.append((packet, sid))

        rc.start_sending(mock_send)

        # 1. 模拟复现场景：预入3帧后发生暂停/停止
        sid1 = "sentence_pause_test_1"
        rc.add_audio(b"frame_1", sid1)
        rc.add_audio(b"frame_2", sid1)
        rc.add_audio(b"frame_3", sid1)

        self.assertFalse(rc.queue_empty_event.is_set())
        self.assertEqual(len(rc.queue), 3)

        # 句级取消/停止发送
        rc.stop_sending(sentence_id=sid1)

        # 关键验证：余帧已清理，队列为空，queue_empty_event 必须立即为 True
        self.assertEqual(len(rc.queue), 0)
        self.assertTrue(rc.queue_empty_event.is_set())

        # 关键验证：等待排空事件绝不永久死锁，0.1秒内必须完成
        try:
            await asyncio.wait_for(rc.queue_empty_event.wait(), timeout=0.1)
        except asyncio.TimeoutError:
            self.fail("stop_sending 后 queue_empty_event 未置位，导致等待者永久阻塞！")

        # 2. 模拟跨回合数据隔离：队列中同时存在句A与句B，取消句A时保留句B且句B正常发出
        rc2 = AudioRateController(frame_duration=10)
        b_packets = []
        async def mock_send_b(packet, sid=None):
            b_packets.append(packet)

        rc2.start_sending(mock_send_b)
        rc2.add_audio(b"frame_A1", "sid_A")
        rc2.add_audio(b"frame_A2", "sid_A")
        rc2.add_audio(b"frame_B1", "sid_B")
        rc2.add_audio(b"frame_B2", "sid_B")

        # 取消句A
        rc2.cancel_sentence("sid_A")

        # 句A等待者立即被唤醒
        await asyncio.wait_for(rc2.wait_for_sentence("sid_A"), timeout=0.1)

        # 句B余帧仍然保留在队列中或正在发送
        await asyncio.wait_for(rc2.queue_empty_event.wait(), timeout=0.5)
        self.assertEqual(b_packets, [b"frame_B1", b"frame_B2"])
        rc2.stop_sending()

        # 3. 模拟并发竞争攻击：发送中途取消句A，验证句A余帧绝不发出、句B首帧绝不丢失，且后续句C复用发送正常
        rc3 = AudioRateController(frame_duration=50)
        c_packets = []
        async def mock_send_c(packet, sid=None):
            c_packets.append((packet, sid))

        rc3.start_sending(mock_send_c)
        rc3.add_audio(b"frame_A1", "sid_A")
        rc3.add_audio(b"frame_A2", "sid_A")
        rc3.add_audio(b"frame_B1", "sid_B")
        rc3.add_audio(b"frame_B2", "sid_B")

        # 等待 frame_A1 发送，此时 check_queue 正在等待发送 frame_A2
        await asyncio.sleep(0.01)
        rc3.cancel_sentence("sid_A")

        # 等待句B发送完毕
        await rc3.wait_for_sentence("sid_B", timeout=0.5)
        self.assertNotIn((b"frame_A2", "sid_A"), c_packets)
        self.assertIn((b"frame_B1", "sid_B"), c_packets)
        self.assertIn((b"frame_B2", "sid_B"), c_packets)

        # 验证发送任务未被杀死，后续追加新回合句C帧可正常发出
        rc3.add_audio(b"frame_C1", "sid_C")
        await rc3.wait_for_sentence("sid_C", timeout=0.5)
        self.assertIn((b"frame_C1", "sid_C"), c_packets)
        rc3.stop_sending()

    def test_24_web_article_fetcher_buffered_reader_stream_timeout_regression(self):
        """[P2 负向用例] 真实 HTTPResponse / BufferedReader 缓冲流读取：严格遵守总超时与 read1 边界"""
        import io
        import http.client
        import socket
        from core.utils.web_article_fetcher import fetch_web_article

        class MockSlowSocket:
            def __init__(self):
                self._timeout = 1.0

            def settimeout(self, t):
                self._timeout = t

            def gettimeout(self):
                return self._timeout

            def makefile(self, *args, **kwargs):
                return io.BufferedReader(SlowTrickleRaw(self))

        class SlowTrickleRaw(io.RawIOBase):
            def __init__(self, sock):
                self.sock = sock
                self._sock = sock

            def readable(self):
                return True

            def readinto(self, b):
                to = self.sock.gettimeout() or 0.05
                # 模拟慢网络：每次 readinto 耗时 25ms
                delay = 0.025
                if delay > to:
                    time.sleep(to)
                    raise socket.timeout("底层 socket 接收超时")
                time.sleep(delay)
                chunk_data = b"<div>Slow stream slice</div>"
                n = len(chunk_data)
                b[0:n] = chunk_data
                return n

        import urllib.response
        sock = MockSlowSocket()
        real_resp = http.client.HTTPResponse(sock)
        real_resp.length = 500000
        real_resp.chunked = False
        real_resp.headers = MagicMock()
        real_resp.headers.get_content_type.return_value = "text/html"
        real_resp.headers.get_content_charset.return_value = "utf-8"
        wrapped_resp = urllib.response.addinfourl(real_resp, real_resp.headers, "https://example.com/buffered_slow_stream")

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = wrapped_resp
                t0 = time.monotonic()
                # 预算 40ms：旧实现因 BufferedReader.read(8192) 内部累积会耗时 227ms+，新实现必须在约 40-70ms 内超时返回
                res = fetch_web_article("https://example.com/buffered_slow_stream", timeout=0.04)
                elapsed = time.monotonic() - t0

                self.assertEqual(res["status"], "error")
                self.assertIn("超时", res["error"])
                self.assertLess(elapsed, 0.12)

        # 验证 chunked 模式流式解码 read1 正常工作
        raw_chunked_data = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: text/html\r\n\r\n7\r\nchunked\r\n0\r\n\r\n"
        class MockChunkedSocket(io.BytesIO):
            def makefile(self, *args, **kwargs):
                return self
        chunked_sock = MockChunkedSocket(raw_chunked_data)
        chunked_resp = http.client.HTTPResponse(chunked_sock)
        chunked_resp.begin()
        wrapped_chunked = urllib.response.addinfourl(chunked_resp, chunked_resp.headers, "https://example.com/chunked")

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = wrapped_chunked
                res_chunked = fetch_web_article("https://example.com/chunked")
                self.assertEqual(res_chunked["status"], "success")
                self.assertEqual(res_chunked["content"], "chunked")

    async def test_25_rate_controller_sentence_in_flight_and_epoch_isolation_negative(self):
        """[P1 负向用例] 真实音频流控器：在途音频未完成绝不提前唤醒等待者，旧发送器迟到收尾绝不篡改新句状态"""
        from core.utils.audioRateController import AudioRateController
        from core.handle.sendAudioHandle import sendAudioMessage, SentenceType

        # 1. 验证 Path 1 (单元级别): 最后一帧出队在途期间，wait_for_sentence 绝不提前返回
        rc1 = AudioRateController(frame_duration=20)
        send_started = asyncio.Event()
        release_send = asyncio.Event()
        event_timeline = []

        async def slow_send_callback(packet, sid=None):
            event_timeline.append(("send_start", sid))
            send_started.set()
            await release_send.wait()
            event_timeline.append(("send_end", sid))

        rc1.start_sending(slow_send_callback)
        sid_1 = "sentence_in_flight_test"
        rc1.add_audio(b"final_frame", sid_1)

        await send_started.wait()
        self.assertEqual(len(rc1.queue), 0, "最后一帧必须已出队")

        wait_task = asyncio.create_task(rc1.wait_for_sentence(sid_1))
        await asyncio.sleep(0.01)
        self.assertFalse(wait_task.done(), "最后一帧在途发送期间，wait_for_sentence 绝不能提前返回！")

        # 模拟在途发送完成，此时 wait_for_sentence 才允许返回
        release_send.set()
        await asyncio.wait_for(wait_task, timeout=0.1)
        self.assertTrue(wait_task.done())
        event_timeline.append(("wait_done", sid_1))
        self.assertEqual(event_timeline, [("send_start", sid_1), ("send_end", sid_1), ("wait_done", sid_1)])
        rc1.stop_sending()

        # 1b. 验证 Path 1 (端到端真实发送方法): 隔离复现 stop 绝不抢先于 audio，主动句绝不误判为 aborted
        conn_proactive = MagicMock()
        conn_proactive.session_id = "test_proactive_sess"
        proactive_sid = "sid_proactive_in_flight_wo3"
        conn_proactive.sentence_id = proactive_sid
        conn_proactive.calling = False
        conn_proactive.close_after_chat = False
        conn_proactive.client_abort = False
        conn_proactive.conn_from_mqtt_gateway = False
        conn_proactive.config = {"tts_audio_send_delay": 0, "enable_stop_tts_notify": False}
        conn_proactive.proactive_sentence_ids = {proactive_sid}
        conn_proactive.tts = MagicMock()
        conn_proactive.tts.tts_audio_first_sentence = False

        status_store = {proactive_sid: "pending"}
        conn_proactive.get_proactive_status = lambda sid: status_store.get(sid)
        conn_proactive.set_proactive_status = lambda sid, s: status_store.__setitem__(sid, s)
        conn_proactive.on_proactive_audio_sent = lambda sid: status_store.__setitem__(sid, "active")
        conn_proactive.is_proactive_cancelled = lambda sid: False
        conn_proactive.clearSpeakStatus = MagicMock()

        ws_sent_timeline = []
        async def mock_ws_send_wire(msg):
            if isinstance(msg, bytes):
                ws_sent_timeline.append(("audio_frame", msg))
            else:
                ws_sent_timeline.append(("json_msg", json.loads(msg)))

        conn_proactive.websocket = MagicMock()
        conn_proactive.websocket.send = AsyncMock(side_effect=mock_ws_send_wire)

        rc_proactive = AudioRateController(frame_duration=20)
        conn_proactive.audio_rate_controller = rc_proactive
        conn_proactive.audio_flow_control = {"sentence_id": proactive_sid, "packet_count": 0, "sequence": 0}

        async def simulated_wire_send(packet, sid=None):
            # 模拟在途底层网络延迟 (35ms)，期间 sendAudioMessage 的收尾逻辑正在等待完成
            await asyncio.sleep(0.035)
            await conn_proactive.websocket.send(packet)
            if sid and hasattr(conn_proactive, "on_proactive_audio_sent"):
                conn_proactive.on_proactive_audio_sent(sid)

        rc_proactive.start_sending(simulated_wire_send)

        # 触发完整真实发送方法 sendAudioMessage 作为 LAST 句
        await sendAudioMessage(conn_proactive, SentenceType.LAST, [b"opus_proactive_packet"], "老大累了就歇会儿吧", sentence_id=proactive_sid)

        # 核心断言 1: 音频必须先于 stop 发出，顺序绝不能错乱为 stop -> audio
        self.assertEqual(len(ws_sent_timeline), 2)
        self.assertEqual(ws_sent_timeline[0][0], "audio_frame", "音频帧必须先于 stop 消息发出！")
        self.assertEqual(ws_sent_timeline[1][0], "json_msg", "stop 消息必须在音频发送完成之后才发出！")
        self.assertEqual(ws_sent_timeline[1][1]["type"], "tts")
        self.assertEqual(ws_sent_timeline[1][1]["state"], "stop")

        # 核心断言 2: 主动句状态必须为 active（发送成功），绝不能被提前收尾误判为 aborted！
        self.assertEqual(status_store.get(proactive_sid), "active")
        rc_proactive.stop_sending()

        # 2. 验证 Path 2: 旧发送器迟到收尾绝不置位新代次句级事件
        rc2 = AudioRateController(frame_duration=50)
        rc2.start_sending(lambda *args: asyncio.sleep(0.01))
        rc2.add_audio(b"A1", "sid_A")
        await asyncio.sleep(0.005)  # 让 task A 进入 check_queue 执行
        old_task_a = rc2.pending_send_task
        old_task_a.cancel()  # 取消旧发送器 A

        # 启动新代次发送器 B 并排入 B1, B2
        b_send_started = asyncio.Event()
        b_release_send = asyncio.Event()

        async def slow_send_b(packet, sid=None):
            b_send_started.set()
            await b_release_send.wait()

        rc2.start_sending(slow_send_b)
        rc2.add_audio(b"frame_B1", "sid_B")
        rc2.add_audio(b"frame_B2", "sid_B")

        # 让出事件循环，触发 old_task_a 的 CancelledError 处理和 finally 收尾
        await asyncio.sleep(0.02)

        # 关键断言：旧 A 的 finally 绝不能将正在发送中的 B 标为完成！
        self.assertFalse(rc2._sentence_events["sid_B"].is_set(), "旧发送器 A 的 finally 绝不能将新句 B 置位为完成！")
        self.assertFalse(rc2.queue_empty_event.is_set(), "新代次仍有帧在途或排队时，queue_empty_event 绝不能被旧发送器置位！")

        # 释放 B 发送并等待其正常完成
        b_release_send.set()
        await asyncio.wait_for(rc2.wait_for_sentence("sid_B"), timeout=0.5)
        self.assertTrue(rc2._sentence_events["sid_B"].is_set())
        rc2.stop_sending()

        # 2b. 验证 Path 2 (新发送器接管预入队句子代次): 在 start_sending 前入队的帧正确绑定到新发送器代次
        rc3 = AudioRateController(frame_duration=20)
        rc3.add_audio(b"pre_queued_frame", "sid_pre_queued")
        rc3.start_sending(lambda *args: asyncio.sleep(0.01))
        # 确认代次已更新接管
        self.assertEqual(rc3._sentence_epochs.get("sid_pre_queued"), rc3._epoch)
        await asyncio.wait_for(rc3.wait_for_sentence("sid_pre_queued"), timeout=0.2)
        self.assertTrue(rc3._sentence_events["sid_pre_queued"].is_set())
        rc3.stop_sending()

    def test_26_web_article_fetcher_chunked_metadata_deadline_negative(self):
        """[P2 负向用例] 真实 chunked 缓冲读取：块长度行、扩展及 trailer 等内部阻塞读取严格遵守总期限"""
        import io
        import http.client
        import socket
        import urllib.response
        import threading
        from core.utils.web_article_fetcher import fetch_web_article

        class MockSlowChunkedSocket:
            def __init__(self, data, delay=0.025):
                self._timeout = 1.0
                self.data = data
                self.delay = delay
                self.raw = None

            def settimeout(self, t):
                self._timeout = t

            def gettimeout(self):
                return self._timeout

            def makefile(self, *args, **kwargs):
                self.raw = SlowRaw(self, self.data, self.delay)
                return io.BufferedReader(self.raw)

        class SlowRaw(io.RawIOBase):
            def __init__(self, sock, data, delay):
                self.sock = sock
                self._sock = sock
                self.data = data
                self.delay = delay
                self.idx = 0

            def readable(self):
                return True

            def readinto(self, b):
                if self.idx >= len(self.data):
                    return 0
                to = self.sock.gettimeout() or 0.05
                if self.delay > to:
                    time.sleep(to)
                    raise socket.timeout("底层 socket 接收超时")
                time.sleep(self.delay)
                b[0] = self.data[self.idx]
                self.idx += 1
                return 1

        # 1. 块长度与扩展行 (chunk size line + extension) 慢滴读取：严格遵守总预算 (40ms)
        data_ext = b"7;ext=very_slow_chunk_extension_line\r\nchunked\r\n0\r\n\r\n"
        sock_ext = MockSlowChunkedSocket(data_ext, delay=0.025)
        resp_ext = http.client.HTTPResponse(sock_ext)
        resp_ext.chunked = True
        resp_ext.chunk_left = None
        resp_ext.length = None
        resp_ext.headers = MagicMock()
        resp_ext.headers.get_content_type.return_value = "text/html"
        resp_ext.headers.get_content_charset.return_value = "utf-8"
        resp_ext.headers.get_all.return_value = []
        resp_ext.headers.get.return_value = ""
        wrapped_ext = urllib.response.addinfourl(resp_ext, resp_ext.headers, "https://example.com/slow_chunk_ext")

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = wrapped_ext
                t0 = time.monotonic()
                res = fetch_web_article("https://example.com/slow_chunk_ext", timeout=0.04)
                elapsed = time.monotonic() - t0

                self.assertEqual(res["status"], "error")
                self.assertIn("超时", res["error"])
                self.assertLess(elapsed, 0.30, f"块长度行慢滴耗时过长: {elapsed}s")

        # 2. Trailer 尾部慢滴读取：严格遵守总预算 (40ms)
        data_trailer = b"7\r\nchunked\r\n0\r\ntrailer: very_slow_trailer_header\r\n\r\n"
        sock_trailer = MockSlowChunkedSocket(data_trailer, delay=0.025)
        resp_trailer = http.client.HTTPResponse(sock_trailer)
        resp_trailer.chunked = True
        resp_trailer.chunk_left = None
        resp_trailer.length = None
        resp_trailer.headers = MagicMock()
        resp_trailer.headers.get_content_type.return_value = "text/html"
        resp_trailer.headers.get_content_charset.return_value = "utf-8"
        resp_trailer.headers.get_all.return_value = []
        resp_trailer.headers.get.return_value = ""
        wrapped_trailer = urllib.response.addinfourl(resp_trailer, resp_trailer.headers, "https://example.com/slow_trailer")

        with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "93.184.216.34")):
            with patch("urllib.request.build_opener") as mock_opener:
                mock_opener.return_value.open.return_value = wrapped_trailer
                t0 = time.monotonic()
                res = fetch_web_article("https://example.com/slow_trailer", timeout=0.04)
                elapsed = time.monotonic() - t0

                self.assertEqual(res["status"], "error")
                self.assertIn("超时", res["error"])
                self.assertLess(elapsed, 0.30, f"Trailer慢滴耗时过长: {elapsed}s")

        # 3. 真实操作系统 TCP Socket 连接验证：验证 C 描述符与原生底层缓冲严格遵守 40ms 期限
        real_tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        real_tcp_server.bind(("127.0.0.1", 0))
        real_tcp_server.listen(1)
        port = real_tcp_server.getsockname()[1]

        def run_real_slow_tcp_server():
            try:
                client, _ = real_tcp_server.accept()
                client.recv(1024)
                client.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\n\r\n")
                raw_stream = b"7;ext=very_slow_chunk_extension_line\r\nchunked\r\n0\r\ntrailer: slow_header\r\n\r\n"
                for byte in raw_stream:
                    time.sleep(0.02)
                    try:
                        client.sendall(bytes([byte]))
                    except Exception:
                        break
                client.close()
            except Exception:
                pass

        server_thread = threading.Thread(target=run_real_slow_tcp_server)
        server_thread.daemon = True
        server_thread.start()

        try:
            with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "127.0.0.1")), \
                 patch("core.utils.web_article_fetcher.is_ip_private_or_restricted", return_value=False):
                t0 = time.monotonic()
                res_real = fetch_web_article(f"http://127.0.0.1:{port}/real_slow_chunk", timeout=0.04)
                elapsed_real = time.monotonic() - t0

                self.assertEqual(res_real["status"], "error")
                self.assertIn("超时", res_real["error"])
                self.assertEqual(res_real["error"], "读取网页超时 (超过0.04秒)")
                self.assertLess(elapsed_real, 0.30, f"真实 TCP Socket 慢滴耗时过长: {elapsed_real}s")
        finally:
            real_tcp_server.close()
            server_thread.join(timeout=0.5)

        # 4. 真实操作系统 TCP Socket 连接验证慢 HTTP 状态行：在 HTTPResponse.begin() 前建立底层期限约束，严格遵守 40ms 预算
        server_slow_status = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_slow_status.bind(("127.0.0.1", 0))
        server_slow_status.listen(1)
        port_status = server_slow_status.getsockname()[1]

        def run_real_slow_status_server():
            try:
                client, _ = server_slow_status.accept()
                client.recv(1024)
                status_stream = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\nhello"
                for byte in status_stream:
                    time.sleep(0.02)
                    try:
                        client.sendall(bytes([byte]))
                    except Exception:
                        break
                client.close()
            except Exception:
                pass

        status_thread = threading.Thread(target=run_real_slow_status_server)
        status_thread.daemon = True
        status_thread.start()

        try:
            with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "127.0.0.1")), \
                 patch("core.utils.web_article_fetcher.is_ip_private_or_restricted", return_value=False):
                t0 = time.monotonic()
                res_status = fetch_web_article(f"http://127.0.0.1:{port_status}/real_slow_status", timeout=0.04)
                elapsed_status = time.monotonic() - t0

                self.assertEqual(res_status["status"], "error")
                self.assertIn("超时", res_status["error"])
                self.assertEqual(res_status["error"], "读取网页超时 (超过0.04秒)")
                self.assertLess(elapsed_status, 0.30, f"慢 HTTP 状态行耗时过长: {elapsed_status}s")
        finally:
            server_slow_status.close()
            status_thread.join(timeout=0.5)

        # 5. 真实操作系统 TCP Socket 连接验证慢 HTTP 响应头：在 HTTPResponse.begin() 前建立底层期限约束，严格遵守 40ms 预算
        server_slow_headers = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_slow_headers.bind(("127.0.0.1", 0))
        server_slow_headers.listen(1)
        port_headers = server_slow_headers.getsockname()[1]

        def run_real_slow_headers_server():
            try:
                client, _ = server_slow_headers.accept()
                client.recv(1024)
                client.sendall(b"HTTP/1.1 200 OK\r\n")
                headers_stream = b"Content-Type: text/html\r\nCustom-Slow-Header: test_slow_header\r\n\r\nhello"
                for byte in headers_stream:
                    time.sleep(0.02)
                    try:
                        client.sendall(bytes([byte]))
                    except Exception:
                        break
                client.close()
            except Exception:
                pass

        headers_thread = threading.Thread(target=run_real_slow_headers_server)
        headers_thread.daemon = True
        headers_thread.start()

        try:
            with patch("core.utils.web_article_fetcher.check_safe_url_target", return_value=(True, "", "127.0.0.1")), \
                 patch("core.utils.web_article_fetcher.is_ip_private_or_restricted", return_value=False):
                t0 = time.monotonic()
                res_headers = fetch_web_article(f"http://127.0.0.1:{port_headers}/real_slow_headers", timeout=0.04)
                elapsed_headers = time.monotonic() - t0

                self.assertEqual(res_headers["status"], "error")
                self.assertIn("超时", res_headers["error"])
                self.assertEqual(res_headers["error"], "读取网页超时 (超过0.04秒)")
                self.assertLess(elapsed_headers, 0.30, f"慢 HTTP 响应头耗时过长: {elapsed_headers}s")
        finally:
            server_slow_headers.close()
            headers_thread.join(timeout=0.5)

if __name__ == "__main__":
    unittest.main()
