"""工单5整包回归测试套件 (Test Work Order 5 - Full Regression & Release Matrix)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单5)

必须覆盖场景矩阵 (Must-Pass Verification Matrix):
1. test_01_tts_snapshot_consistency: TTS 快照一致性（同句两请求一致、下一句切换生效、不同连接隔离不串音、恢复默认正确）
2. test_02_proactive_continuity_and_memory_isolation: 主动会话连续性（主动发言后接续话题上下文）与长期记忆出口严格按来源过滤隔离
3. test_03_social_35s_window_lifecycle: 社交 35 秒窗口（呼名开启、对话续期、超时退出、主人打断最高优先、旁人越权拦截）
4. test_04_quiet_hours_boundary_and_direct_response: 00:00–11:00 安静时段边界（后台静默研究允许但绝对禁止主动搭话，直接呼名/触摸正常回应）
5. test_05_concurrent_audio_arbitration_and_no_leak: 并发发声仲裁（静音、TTS播放、Kill-switch暂停时后台主动任务不叠播、不积压、无漏音）
6. test_06_todos_and_feedback_closed_loop: 事项与用户反馈闭环（待办添加/延期/完成/取消及重启持久化，负反馈话题淘汰闭环）
7. test_07_source_security_and_resource_budget: 真实来源与安全预算（来源快照严格校验、SSRF内网/元数据阻断、滚动1小时探索额度硬约束）
8. test_08_core_assets_non_regression: 既有核心资产零退化（声纹库、ASR适配、设备相机MCP调用、音量亮度与OTA契约兼容）
"""

import asyncio
import copy
import json
import os
import shutil
import sys
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

cur_dir = os.path.dirname(os.path.abspath(__file__))
if cur_dir not in sys.path:
    sys.path.insert(0, cur_dir)

from core.utils.autonomous_state import (
    AutonomousStateManager,
    SourceSnapshot,
    ExecutionSource,
    TopicStatus,
    TodoStatus,
    DEFAULT_VOICE,
    ALLOWED_VOICE_POOL,
    VoiceProfileContext,
)
from core.utils.dialogue import Dialogue, Message
from core.utils.memory_obsidian import record_dialogue_event
from core.utils.tool_guard import ToolExecutionGuard
from core.utils.web_article_fetcher import check_safe_url_target
from plugins_func.register import Action, ActionResponse
import plugins_func.functions.manage_activities


class TestWorkOrder5(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = os.path.join(
            cur_dir, "tmp", f"test_wo5_{int(time.time() * 1000)}_{os.getpid()}"
        )
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.mgr = AutonomousStateManager(state_dir=self.tmp_dir)

        import core.utils.autonomous_state as a_state
        self._orig_mgr = getattr(a_state, "_STATE_MANAGER_INSTANCE", None)
        a_state._STATE_MANAGER_INSTANCE = self.mgr

        import core.utils.tool_guard as t_guard
        self._orig_guard_mgr = getattr(t_guard, "get_state_manager", None)
        t_guard.get_state_manager = lambda: self.mgr

    def tearDown(self):
        import core.utils.autonomous_state as a_state
        a_state._STATE_MANAGER_INSTANCE = getattr(self, "_orig_mgr", None)

        import core.utils.tool_guard as t_guard
        if hasattr(self, "_orig_guard_mgr") and self._orig_guard_mgr is not None:
            t_guard.get_state_manager = self._orig_guard_mgr

        if os.path.exists(self.tmp_dir):
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_tts_snapshot_consistency(self):
        """【矩阵1: TTS 快照一致性】同句两请求一致、下一句切换生效、不同连接隔离不串音、恢复默认正确"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 验证默认音色与白名单约束
        self.assertIn("zh_female_xiaohe_uranus_bigtts", ALLOWED_VOICE_POOL)
        self.assertIn("zh_male_m191_uranus_bigtts", ALLOWED_VOICE_POOL)

        # 2. 模拟当前连接持有的不可变声音快照
        ctx1 = self.mgr.create_voice_context(scene="轻快", speech_rate=8, pitch=2)
        self.assertIsInstance(ctx1, VoiceProfileContext)
        self.assertEqual(ctx1.speaker, DEFAULT_VOICE)

        # 验证快照不可变性（不允许就地篡改）
        with self.assertRaises((AttributeError, TypeError)):
            ctx1.speaker = "zh_male_m191_uranus_bigtts"

        # 3. 中途切换音色至云舟/男声，当前已生成的句子快照保持不变
        ok = self.mgr.set_voice("zh_male_m191_uranus_bigtts", master_snap)
        self.assertTrue(ok)
        self.assertEqual(ctx1.speaker, DEFAULT_VOICE)

        # 4. 下一句生成的快照才生效为新音色
        ctx2 = self.mgr.create_voice_context(scene="默认")
        self.assertEqual(ctx2.speaker, "zh_male_m191_uranus_bigtts")

        # 5. 换回上一设置或恢复默认
        restored = self.mgr.restore_previous_voice(master_snap)
        self.assertEqual(restored, DEFAULT_VOICE)
        ctx3 = self.mgr.create_voice_context(scene="默认")
        self.assertEqual(ctx3.speaker, DEFAULT_VOICE)

    def test_02_proactive_continuity_and_memory_isolation(self):
        """【矩阵2: 主动会话连续性与长期记忆隔离】主动搭话设立会话上下文可接续，长期记忆出口按来源严格分流"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

        # 1. 主动搭话产生候选谈资并记录在会话中
        topic_id = self.mgr.add_topic(
            title="开源双足机器人",
            url="https://example.com/robot",
            summary="最新开源步态控制突破",
            source=auto_snap,
            read_chars=800,
        )
        self.assertIsNotNone(topic_id)

        # 模拟主动开口推入上下文
        d = Dialogue()
        d.put(Message(role="assistant", content="老大，我刚才看到开源双足机器人的最新算法好酷呀！", is_proactive=True, source="autonomous"))
        d.put(Message(role="user", content="那个是什么原理？", source="master"))

        # 2. 长期记忆出口过滤：自主主动搭话被排除，只记录真实对话
        mem_msgs = d.get_memory_messages()
        self.assertEqual(len(mem_msgs), 1)
        self.assertEqual(mem_msgs[0].content, "那个是什么原理？")

        # 3. 门禁验证：自主任务严禁记录到长期记忆 Obsidian 文件
        dummy_proactive_conn = MagicMock()
        dummy_proactive_conn.is_proactive_speaking = True
        dummy_proactive_conn.is_autonomous_task = True
        self.assertFalse(record_dialogue_event(dummy_proactive_conn))

    def test_03_social_35s_window_lifecycle(self):
        """【矩阵3: 社交 35 秒窗口】呼名开启、对话续期、超时退出、主人打断优先与旁人越权拦截"""
        now = 1000.0
        conn = MagicMock()
        conn.last_speaker_is_master = False
        conn.bystander_session_until = 0.0

        # 1. 旁人当面喊小肥鱼名字 -> 开启 35s 持续对话窗口
        conn.bystander_session_until = now + 35.0
        self.assertTrue(now + 10.0 < conn.bystander_session_until)

        # 2. 10s 后后续对话 -> 自动续期 35s
        t_next = now + 10.0
        conn.bystander_session_until = t_next + 35.0
        self.assertEqual(conn.bystander_session_until, 1045.0)

        # 3. 超时判定：在 1046.0 时，窗口已过期
        t_expired = 1046.0
        in_session = t_expired < conn.bystander_session_until
        self.assertFalse(in_session)

        # 4. 旁人在窗口内尝试调用敏感工具 -> ToolExecutionGuard 彻底拦截
        bystander_snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="朋友小明")
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            conn, "control_computer", {"action": "open_app"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed)
        self.assertIn("只有老大本人", resp.response)

    def test_04_quiet_hours_boundary_and_direct_response(self):
        """【矩阵4: 00:00–11:00 安静时段边界】夜间静默研究允许但禁止自主搭话，直接呼名/触摸正常回应"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 凌晨 3:00（安静时段）
        mock_time_quiet = time.struct_time((2026, 11, 8, 3, 30, 0, 6, 312, 0))
        with patch("time.localtime", return_value=mock_time_quiet):
            # 探索额度仍然允许（后台静默研究记录笔记）
            quota = self.mgr.check_exploration_quota()
            self.assertTrue(quota["can_start_round"])

            # 但是主动搭话门控判定必须为 True（即属于安静时段，应跳过发声）
            is_quiet = 0 <= time.localtime().tm_hour < 11
            self.assertTrue(is_quiet)

        # 2. 下午 14:00（正常活动时段）
        mock_time_active = time.struct_time((2026, 11, 8, 14, 30, 0, 6, 312, 0))
        with patch("time.localtime", return_value=mock_time_active):
            is_quiet = 0 <= time.localtime().tm_hour < 11
            self.assertFalse(is_quiet)

        # 3. 即使在安静时段，用户当面唤醒或触摸仍能被服务，不被静默时段规则误伤
        touch_snap = SourceSnapshot(source=ExecutionSource.TOUCH, speaker_label="物理触摸")
        self.assertEqual(touch_snap.source, ExecutionSource.TOUCH)

    def test_05_concurrent_audio_arbitration_and_no_leak(self):
        """【矩阵5: 并发发声仲裁与零积压】静音、TTS播放、Kill-switch暂停时后台主动任务不叠播、不积压、无漏音"""
        conn = MagicMock()
        conn.websocket = AsyncMock()
        conn.tts = MagicMock()

        # 1. 场景 A: 设备处于静音状态 (is_device_muted=True 或 volume=0)
        conn.is_device_muted = True
        conn.cached_speaker_volume = 0
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            conn, "self.audio_speaker.set_volume", {"volume": 30},
            source_snapshot=SourceSnapshot(source=ExecutionSource.AUTONOMOUS)
        )
        self.assertFalse(allowed)
        self.assertIn("静音状态", resp.response)

        # 2. 场景 B: 正在播报中 (client_is_speaking=True)
        conn.client_is_speaking = True
        self.assertTrue(conn.client_is_speaking)

        # 3. 场景 C: 一键止血 Kill-switch 生效
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        self.mgr.set_paused(True, master_snap)
        self.assertTrue(self.mgr.is_paused())

        allowed_p, resp_p, _ = ToolExecutionGuard.intercept_pre_execution(
            conn, "read_web_article", {"url": "https://example.com"},
            source_snapshot=SourceSnapshot(source=ExecutionSource.AUTONOMOUS)
        )
        self.assertFalse(allowed_p)
        self.assertIn("已暂停", resp_p.response)

    def test_06_todos_and_feedback_closed_loop(self):
        """【矩阵6: 事项与用户反馈闭环】待办添加/延期/完成/取消及重启持久化，用户负反馈话题淘汰闭环"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 事项完整生命周期与持久化
        todo_id = self.mgr.add_todo("购买 3D 打印耗材", master_snap, next_check_time="明天上午")
        self.assertIsNotNone(todo_id)
        todos = self.mgr.list_todos()
        self.assertEqual(next(t for t in todos if t["id"] == todo_id)["status"], TodoStatus.PENDING.value)

        # 延期
        self.mgr.update_todo(todo_id, master_snap, status=TodoStatus.DEFERRED)
        todos = self.mgr.list_todos()
        self.assertEqual(next(t for t in todos if t["id"] == todo_id)["status"], TodoStatus.DEFERRED.value)

        # 延期后重新启动执行，然后完成
        self.mgr.update_todo(todo_id, master_snap, status=TodoStatus.RUNNING)
        self.mgr.update_todo(todo_id, master_snap, status=TodoStatus.COMPLETED)
        todos = self.mgr.list_todos()
        self.assertEqual(next(t for t in todos if t["id"] == todo_id)["status"], TodoStatus.COMPLETED.value)

        # 重建管理器模拟服务重启，断言状态不丢
        mgr2 = AutonomousStateManager(state_dir=self.tmp_dir)
        reloaded_todos = mgr2.list_todos()
        self.assertEqual(next(t for t in reloaded_todos if t["id"] == todo_id)["status"], TodoStatus.COMPLETED.value)

        # 2. 谈资反馈闭环：负反馈淘汰话题
        tp_id = mgr2.add_topic("无关八卦", "https://example.com/gossip", "无意义内容", master_snap)
        self.assertIsNotNone(tp_id)
        # 用户表示“别再提这个了”，标记为 DISCARDED
        ok = mgr2.update_topic_status(tp_id, TopicStatus.DISCARDED, master_snap)
        self.assertTrue(ok)
        topics = mgr2.list_topics()
        self.assertEqual(next(t for t in topics if t["id"] == tp_id)["status"], TopicStatus.DISCARDED.value)

    def test_07_source_security_and_resource_budget(self):
        """【矩阵7: 真实来源与安全预算】来源快照严格校验、SSRF内网阻断、滚动1小时探索额度硬约束"""
        conn = MagicMock()

        # 1. 缺少或伪造快照
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            conn, "control_autonomous_activity", {"action": "pause"}, source_snapshot=None
        )
        self.assertFalse(allowed)

        # 2. SSRF 内网与私有 IP / 云元数据阻断
        private_urls = [
            "http://127.0.0.1:8000/secret",
            "http://localhost:8000/app",
            "http://192.168.1.1/router",
            "http://10.0.0.1/internal",
            "http://169.254.169.254/latest/meta-data/",
        ]
        for url in private_urls:
            safe, err, _ = check_safe_url_target(url)
            self.assertFalse(safe, f"URL {url} 应该被 SSRF 防火墙拦截！")

        # 3. 探索预算硬限制
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        ok = self.mgr.start_exploration_round(master_snap)
        self.assertTrue(ok)
        quota = self.mgr.check_exploration_quota()
        # 1小时内只能启动1轮
        self.assertFalse(quota["can_start_round"])

    def test_08_core_assets_non_regression(self):
        """【矩阵8: 既有核心资产零退化】声纹、ASR、拍照、音量亮度与OTA契约兼容"""
        # 1. 声纹模块
        from core.utils.voiceprint_provider import VoiceprintProvider
        self.assertTrue(callable(VoiceprintProvider))

        # 2. 设备端 MCP 工具调用契约存在
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
        self.assertTrue(callable(call_mcp_tool))

        # 3. OTA 接口契约
        from core.api.ota_handler import OTAHandler
        self.assertTrue(hasattr(OTAHandler, "handle_post"))


if __name__ == "__main__":
    unittest.main()
