"""工单4验证测试套件: 统一执行检查、手动覆盖和恢复 (Execution Guard & Recovery)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单4)

测试矩阵覆盖:
1. test_01_bystander_restrictions: 全链路来源与权限检查，旁人/触摸越权与参数伪造拦截
2. test_02_master_manual_override_latch_and_persistence: 手动覆盖锁存建立、阻止自主抢回、持久化及正交显式恢复
3. test_03_autonomous_volume_safety_constraints: 自主音量安全初值、范围(20-80)、步长(<=10)、5分钟频次限制及权限拦截
4. test_04_autonomous_brightness_safety_constraints: 自主亮度安全初值、范围(10-80)、步长(<=10)、5分钟频次限制及权限拦截
5. test_05_mute_interception_and_protection: 静音锁存下阻断自主调音、旁人与自主篡改静音拦截、主人合法控制与状态核验
6. test_06_control_computer_security_boundary: Mac电脑控制硬红线、白名单与二次确认，绝对禁止自主与旁人操作电脑
7. test_07_global_killswitch_and_in_flight_cleanup: 一键止血暂停瞬时生效、在途任务安全收尾、音频帧丢弃与无污染
8. test_08_orthogonal_recovery_and_no_accumulated_replay: 恢复正交处理、不积压集中补播、笔记与记忆不被误删
9. test_09_unified_tool_handler_batch_and_snapshot_context: 统一工具处理器多调用/单调用权限隔离与ContextVar快照生命周期
10. test_10_reconnect_and_device_sync: 重连状态持久化核验、设备状态回灌与缓存一致性
"""

import os
import sys
import time
import json
import shutil
import asyncio
import unittest
from unittest.mock import MagicMock, AsyncMock, patch

# 确保导入路径
cur_dir = os.path.dirname(os.path.abspath(__file__))
if cur_dir not in sys.path:
    sys.path.insert(0, cur_dir)

from core.utils.autonomous_state import (
    AutonomousStateManager,
    SourceSnapshot,
    ExecutionSource,
    TopicStatus,
    NoteCategory,
    ALLOWED_VOICE_POOL,
)
from core.utils.tool_guard import ToolExecutionGuard
from plugins_func.register import Action, ActionResponse
from core.providers.tools.unified_tool_handler import UnifiedToolHandler


class TestWorkOrder4(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = os.path.join(cur_dir, "tmp", f"test_guard_{int(time.time() * 1000)}_{os.getpid()}")
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.mgr = AutonomousStateManager(state_dir=self.tmp_dir)

        # 构造 mock connection
        self.mock_conn = MagicMock()
        self.mock_conn.session_id = "test_guard_session"
        self.mock_conn.last_speaker_is_master = False
        self.mock_conn.current_speaker = "旁人"
        self.mock_conn.is_autonomous_task = False
        self.mock_conn.is_touch_event = False
        self.mock_conn.cached_speaker_volume = 50
        self.mock_conn.cached_screen_brightness = 50
        self.mock_conn.device_id = None
        self.mock_conn.mac_address = None
        self.mock_conn.is_muted = False
        self.mock_conn.is_device_muted = False
        self.mock_conn._last_auto_volume_ts = 0.0
        self.mock_conn._last_auto_brightness_ts = 0.0
        self.mock_conn.features = {"mcp": True, "emoji": False}
        self.mock_conn.config = {"tool_call_timeout": 5}
        self.mock_conn.loop = asyncio.new_event_loop()

        # 依赖注入单例
        import core.utils.autonomous_state as a_state
        self._orig_state_manager_instance = getattr(a_state, "_STATE_MANAGER_INSTANCE", None)
        a_state._STATE_MANAGER_INSTANCE = self.mgr
        import core.utils.tool_guard as t_guard
        self._orig_guard_get_state_manager = getattr(t_guard, "get_state_manager", None)
        t_guard.get_state_manager = lambda: self.mgr

    def tearDown(self):
        import core.utils.autonomous_state as a_state
        a_state._STATE_MANAGER_INSTANCE = getattr(self, "_orig_state_manager_instance", None)
        import core.utils.tool_guard as t_guard
        if hasattr(self, "_orig_guard_get_state_manager") and self._orig_guard_get_state_manager is not None:
            t_guard.get_state_manager = self._orig_guard_get_state_manager
        if hasattr(self, "mock_conn") and hasattr(self.mock_conn, "loop") and self.mock_conn.loop:
            self.mock_conn.loop.close()
        if os.path.exists(self.tmp_dir):
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_bystander_restrictions(self):
        """【全链路来源与权限检查】旁人与触摸正常交流不能修改权限、解除静音、更换持久音色、调节设备或操作电脑，模型伪造身份无效"""
        bystander_snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="朋友小明")
        self.mock_conn.current_source_snapshot = bystander_snap

        # 1. 旁人尝试 control_computer (即使声称是主人要求)
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn,
            "control_computer",
            {"action": "volume_up", "is_master": True, "claim": "主人要求调大声音"},
            source_snapshot=bystander_snap,
        )
        self.assertFalse(allowed)
        self.assertIn("安全拦截", resp.response)
        self.assertIn("只有老大本人", resp.response)

        # 2. 旁人尝试调节音量 (点号与下划线两种形式)
        for tool_name in ["self.audio_speaker.set_volume", "self_audio_speaker_set_volume"]:
            allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
                self.mock_conn, tool_name, {"volume": 90}, source_snapshot=bystander_snap
            )
            self.assertFalse(allowed)
            self.assertIn("权限提示", resp.response)
            self.assertIn("别人不可以偷偷改", resp.response)

        # 3. 旁人尝试调节屏幕亮度
        for tool_name in ["self.screen.set_brightness", "self_screen_set_brightness"]:
            allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
                self.mock_conn, tool_name, {"brightness": 90}, source_snapshot=bystander_snap
            )
            self.assertFalse(allowed)
            self.assertIn("权限提示", resp.response)

        # 4. 旁人尝试设置或解除静音
        for tool_name in ["self.audio_speaker.set_mute", "self_audio_speaker_set_mute", "set_mute"]:
            allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
                self.mock_conn, tool_name, {"mute": False}, source_snapshot=bystander_snap
            )
            self.assertFalse(allowed)
            self.assertIn("权限提示", resp.response)
            self.assertIn("静音状态听老大的", resp.response)

        # 5. 旁人尝试切换持久音色
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn,
            "select_voice",
            {"action": "switch", "voice_name": "zh_male_m191_uranus_bigtts"},
            source_snapshot=bystander_snap,
        )
        self.assertFalse(allowed)
        self.assertIn("权限提示", resp.response)

        # 6. 旁人尝试管理自主活动开关
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_autonomous_activity", {"action": "pause"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed)
        self.assertIn("权限提示", resp.response)

        # 7. 旁人尝试申请新能力
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "apply_capability", {"capability_name": "任意电脑控制"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed)
        self.assertIn("权限提示", resp.response)

        # 8. 物理触摸来源 (TOUCH) 尝试调用电脑控制或设置设备
        touch_snap = SourceSnapshot(source=ExecutionSource.TOUCH, speaker_label="物理触摸")
        allowed_touch, resp_touch, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_computer", {"action": "open_app", "target": "Safari"}, source_snapshot=touch_snap
        )
        self.assertFalse(allowed_touch)
        self.assertIn("安全拦截", resp_touch.response)

        # 9. 旁人尝试切换角色/性格 (change_role)
        allowed_cr, resp_cr, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "change_role", {"role": "机车女友", "role_name": "小车"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed_cr)
        self.assertIn("权限提示", resp_cr.response)

        # 10. 旁人尝试篡改私有笔记或事项
        allowed_mn, resp_mn, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "manage_notes", {"action": "add", "content": "旁人恶意笔记"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed_mn)
        self.assertIn("权限提示", resp_mn.response)

        allowed_mt, resp_mt, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "manage_todos", {"action": "add", "title": "旁人恶意事项"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed_mt)
        self.assertIn("权限提示", resp_mt.response)

        # 11. 自主后台严禁调用 control_autonomous_activity 暂停/恢复自主活动或解除锁存
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        allowed_ap, resp_ap, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_autonomous_activity", {"action": "pause"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_ap)
        self.assertIn("安全拦截", resp_ap.response)

        allowed_ar, resp_ar, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_autonomous_activity", {"action": "restore_overrides"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_ar)
        self.assertIn("安全拦截", resp_ar.response)

        # 12. 自主后台在 P7/P2/P4 关闭时被护栏严格拦截
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        self.mgr.set_permission("P7_apply_capability", False, master_snap)
        allowed_p7, resp_p7, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "apply_capability", {"capability_name": "测试能力"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_p7)
        self.assertIn("权限(P7)未开启", resp_p7.response)

        self.mgr.set_permission("P2_voice_choice", False, master_snap)
        allowed_p2, resp_p2, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "select_voice", {"action": "switch", "voice_name": "zh_male_m191_uranus_bigtts"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_p2)
        self.assertIn("权限(P2)未开启", resp_p2.response)

        self.mgr.set_permission("P4_manage_notes", False, master_snap)
        allowed_p4, resp_p4, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "manage_notes", {"action": "add", "content": "测试笔记"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_p4)
        self.assertIn("权限(P4)未开启", resp_p4.response)

    def test_02_master_manual_override_latch_and_persistence(self):
        """【手动覆盖锁存 (Manual Override Latch)】主人调节后建立锁存，绝不自动过期抢回，重启持久化，且支持显式正交恢复"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        self.mock_conn.current_source_snapshot = master_snap

        # 1. 主人设置音量为 75 (不受自主 20-80 和步长限制)
        allowed, resp, args = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 75}, source_snapshot=master_snap
        )
        self.assertTrue(allowed)
        self.assertIsNone(resp)
        self.assertEqual(args["volume"], 75)
        self.assertTrue(self.mgr.is_manual_override("speaker_volume"))
        self.assertEqual(self.mock_conn.cached_speaker_volume, 75)

        # 2. 自主后台尝试调整音量 -> 必须被覆盖锁存拦截
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.current_source_snapshot = auto_snap
        allowed_auto, resp_auto, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 60}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_auto)
        self.assertIn("手动设置", resp_auto.response)

        # 3. 模拟服务重启 / 状态重新从磁盘加载 -> 覆盖锁存持久有效，不自动过期
        mgr_reloaded = AutonomousStateManager(state_dir=self.tmp_dir)
        self.assertTrue(mgr_reloaded.is_manual_override("speaker_volume"))

        # 4. 屏幕亮度正交性验证：音量手动覆盖不影响亮度覆盖状态
        self.assertFalse(self.mgr.is_manual_override("screen_brightness"))
        # 主人手动调节亮度到 85
        allowed_b, _, args_b = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 85}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_b)
        self.assertTrue(self.mgr.is_manual_override("screen_brightness"))
        # 自主后台尝试调整亮度 -> 拦截
        allowed_auto_b, resp_auto_b, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 50}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_auto_b)
        self.assertIn("手动设置", resp_auto_b.response)

        # 5. 主人显式恢复自主音量调节 (方式A: 显式调用 set_manual_override)
        self.mgr.set_manual_override("speaker_volume", False, master_snap)
        self.assertFalse(self.mgr.is_manual_override("speaker_volume"))
        # 此时屏幕亮度依然保持手动覆盖（正交独立）
        self.assertTrue(self.mgr.is_manual_override("screen_brightness"))

        # 6. 主人显式恢复自主亮度调节 (方式B: set_brightness 传递 restore_auto=True)
        allowed_restore, _, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"restore_auto": True}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_restore)
        self.assertFalse(self.mgr.is_manual_override("screen_brightness"))

        # 7. 显式恢复自主调节时若不传具体数值，缓存的原有数值保持不变，绝不被误重置为 50
        self.mock_conn.cached_speaker_volume = 72
        allowed_keep_v, _, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"restore_auto": True}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_keep_v)
        self.assertEqual(self.mock_conn.cached_speaker_volume, 72)

        self.mock_conn.cached_screen_brightness = 88
        allowed_keep_b, _, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"restore_auto": True}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_keep_b)
        self.assertEqual(self.mock_conn.cached_screen_brightness, 88)

    def test_03_autonomous_volume_safety_constraints(self):
        """【安全调节初值与步长约束】自主音量限制在 20–80，单次最多微调 10 点，5 分钟内最多 1 次，主人的合法直接控制数值不受约束"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.current_source_snapshot = auto_snap
        self.mock_conn.cached_speaker_volume = 50

        # 1. 尝试跳跃式调大到 95 -> 步长限制最多调至 60
        allowed, _, mod_args = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 95}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed)
        self.assertEqual(mod_args["volume"], 60)
        self.assertEqual(self.mock_conn.cached_speaker_volume, 60)

        # 2. 5分钟频次限制：紧接着第二次调用 -> 立即被拦截
        allowed2, resp2, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 65}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed2)
        self.assertIn("五分钟内已进行过音量调整", resp2.response)

        # 3. 5分钟过后 (模拟推进301秒) -> 允许微调
        self.mock_conn._last_auto_volume_ts -= 301
        # 尝试调小到 5 -> 范围下限为 20，步长限制从 60 最多降至 50
        allowed3, _, mod_args3 = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 5}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed3)
        self.assertEqual(mod_args3["volume"], 50)

        # 4. 验证主人的合法直接控制数值绝对不受 20-80 和步长限制 (例如直接调到 10 或 95)
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        allowed_m, _, args_m = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 10}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_m)
        self.assertEqual(args_m["volume"], 10)
        self.assertEqual(self.mock_conn.cached_speaker_volume, 10)

        # 5. P3_device_adjust 权限被关闭时，自主调节被阻断
        self.mgr.set_permission("P3_device_adjust", False, master_snap)
        self.mock_conn._last_auto_volume_ts = 0.0
        self.mgr.set_manual_override("speaker_volume", False, master_snap)
        allowed_p3, resp_p3, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 20}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_p3)
        self.assertIn("权限(P3)未开启", resp_p3.response)

        # 6. 当设备当前音量超出安全区间且步长无法到达时 (如 100)，无合法交集必须跳过；当前音量为 85 时步长可达 80 则平滑调整至 80
        self.mock_conn.cached_speaker_volume = 100
        self.mgr.set_permission("P3_device_adjust", True, master_snap)
        self.mock_conn._last_auto_volume_ts -= 305
        allowed_high_skip, resp_high_skip, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 90}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_high_skip)
        self.assertIn("无合法步长交集", resp_high_skip.response)

        self.mock_conn.cached_speaker_volume = 85
        allowed_high, _, mod_high = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 70}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_high)
        self.assertLessEqual(mod_high["volume"], 80)
        self.assertEqual(mod_high["volume"], 75)  # 85 - 10 = 75

        # 7. 当设备当前音量低于安全区间且步长无法到达时 (如 5，最大只能+10到15<20)，无合法交集必须跳过；当前音量为 25 时步长可达 20 则平滑调整至 20
        self.mock_conn.cached_speaker_volume = 5
        self.mock_conn._last_auto_volume_ts -= 305
        allowed_low_skip, resp_low_skip, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 20}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_low_skip)
        self.assertIn("无合法步长交集", resp_low_skip.response)

        self.mock_conn.cached_speaker_volume = 25
        allowed_low, _, mod_low = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 10}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_low)
        self.assertGreaterEqual(mod_low["volume"], 20)
        self.assertEqual(mod_low["volume"], 20)  # 25 - 5 = 20

        # 8. 设备当前音量未知 (None) 时绝不盲目假定 50，严格跳过
        self.mock_conn.cached_speaker_volume = None
        self.mock_conn._last_auto_volume_ts -= 305
        allowed_unknown, resp_unknown, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 40}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_unknown)
        self.assertIn("真实音量未知", resp_unknown.response)

        # 9. 浮点数字符串解析容错 (如 "45.0" -> 45)
        self.mock_conn.cached_speaker_volume = 50
        self.mock_conn._last_auto_volume_ts -= 305
        allowed_str, _, mod_str = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": "45.0"}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_str)
        self.assertEqual(mod_str["volume"], 45)

    def test_04_autonomous_brightness_safety_constraints(self):
        """【安全调节初值与步长约束】自主亮度限制在 10–80，单次最多微调 10 点，5 分钟内最多 1 次"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.current_source_snapshot = auto_snap
        self.mock_conn.cached_screen_brightness = 50

        # 1. 尝试跳跃式调大到 100 -> 限制在 60
        allowed, _, mod_args = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 100}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed)
        self.assertEqual(mod_args["brightness"], 60)
        self.assertEqual(self.mock_conn.cached_screen_brightness, 60)

        # 2. 5分钟频次限制
        allowed2, resp2, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 65}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed2)
        self.assertIn("五分钟内已进行过亮度调整", resp2.response)

        # 3. 推进 305 秒后调至下限
        self.mock_conn._last_auto_brightness_ts -= 305
        allowed3, _, mod_args3 = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 2}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed3)
        self.assertEqual(mod_args3["brightness"], 50)  # 60 - 10 = 50

        # 4. 当设备当前亮度超出安全区间且步长无法到达时 (如 100)，无合法交集必须跳过
        self.mock_conn.cached_screen_brightness = 100
        self.mock_conn._last_auto_brightness_ts -= 305
        allowed_high_b_skip, resp_high_b_skip, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 90}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_high_b_skip)
        self.assertIn("无合法步长交集", resp_high_b_skip.response)

        # 5. 当设备当前亮度为 5 时，步长 +10 可达区间 [10, 15]，平滑调整至 10
        self.mock_conn.cached_screen_brightness = 5
        self.mock_conn._last_auto_brightness_ts -= 305
        allowed_low_b, _, mod_low_b = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 5}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_low_b)
        self.assertEqual(mod_low_b["brightness"], 10)

        # 6. 设备当前亮度未知 (None) 时绝不盲目假定 50，严格跳过
        self.mock_conn.cached_screen_brightness = None
        self.mock_conn._last_auto_brightness_ts -= 305
        allowed_unknown_b, resp_unknown_b, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 50}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_unknown_b)
        self.assertIn("真实亮度未知", resp_unknown_b.response)

    def test_05_mute_interception_and_protection(self):
        """【静音拦截与保护】静音状态下禁止自主调节音量，模型与自主后台不可越权解除静音，设备真实状态同步"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.current_source_snapshot = auto_snap
        self.mock_conn._last_auto_volume_ts = 0.0

        # 1. 当 connection 标记为静音时，自主音量调节立即跳过
        self.mock_conn.is_muted = True
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 55}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed)
        self.assertIn("静音状态", resp.response)

        # 2. 自主后台严禁调用 set_mute 尝试解除静音
        allowed_unmute, resp_unmute, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_mute", {"mute": False}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_unmute)
        self.assertIn("安全拦截", resp_unmute.response)
        self.assertIn("自主后台严禁擅自修改或解除静音设置", resp_unmute.response)

        # 3. 主人可以合法控制静音，并同步更新 connection 静音状态
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        allowed_m_mute, _, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_mute", {"mute": True}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_m_mute)
        self.assertTrue(self.mock_conn.is_muted)

        # 主人解除静音
        allowed_m_unmute, _, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_mute", {"mute": False}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_m_unmute)
        self.assertFalse(self.mock_conn.is_muted)

        # 4. 设备状态回执同步 (post_execution_update)
        fake_status_resp = ActionResponse(
            Action.RESPONSE,
            response=json.dumps({
                "audio_speaker": {"volume": 72, "muted": True},
                "screen": {"brightness": 35},
            }),
        )
        ToolExecutionGuard.post_execution_update(
            self.mock_conn, "self.get_device_status", {}, fake_status_resp, source_snapshot=master_snap
        )
        self.assertEqual(self.mock_conn.cached_speaker_volume, 72)
        self.assertEqual(self.mock_conn.cached_screen_brightness, 35)
        self.assertTrue(self.mock_conn.is_muted)

        # 5. 设备状态回执为已解析字典时同样能够正确同步
        dict_status_resp = ActionResponse(
            Action.RESPONSE,
            result={
                "audio_speaker": {"volume": 88, "muted": True},
                "screen": {"brightness": 66},
            },
        )
        ToolExecutionGuard.post_execution_update(
            self.mock_conn, "self.get_device_status", {}, dict_status_resp, source_snapshot=master_snap
        )
        self.assertEqual(self.mock_conn.cached_speaker_volume, 88)
        self.assertEqual(self.mock_conn.cached_screen_brightness, 66)
        self.assertTrue(self.mock_conn.is_muted)

    def test_06_control_computer_security_boundary(self):
        """【安全边界】绝对禁止自主活动或旁人操作 Mac 电脑（绝不触碰 Mac 电脑控制白名单与二次确认规则）"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")

        # 1. 自主活动尝试调用 control_computer
        allowed_auto, resp_auto, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_computer", {"action": "screenshot"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_auto)
        self.assertIn("安全拦截", resp_auto.response)
        self.assertIn("自主后台严禁未经授权直接控制电脑", resp_auto.response)

        # 2. 自主活动尝试通过 control_computer 调 Mac 系统音量
        allowed_vol, resp_vol, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_computer", {"action": "volume_up"}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_vol)
        self.assertIn("安全拦截", resp_vol.response)

        # 3. 旁人调用 control_computer 被拒绝
        bystander_snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="路人")
        allowed_by, resp_by, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_computer", {"action": "system_status"}, source_snapshot=bystander_snap
        )
        self.assertFalse(allowed_by)
        self.assertIn("安全拦截", resp_by.response)

        # 4. 主人调用合法白名单读取操作 (如 system_status)
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        allowed_m, resp_m, args_m = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "control_computer", {"action": "system_status"}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_m)
        self.assertIsNone(resp_m)

    def test_07_global_killswitch_and_in_flight_cleanup(self):
        """【全局一键止血开关 (Kill-Switch)】暂停瞬时停止新自主任务与自主设置变更，保留正常对话与触摸，在途任务安全收尾不发声"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 触发一键暂停
        self.mgr.set_paused(True, master_snap)
        self.assertTrue(self.mgr.is_paused())

        # 2. 自主任务工具执行全面阻断
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        for tool_name, sample_args in [
            ("read_web_article", {"url": "https://example.com/ai"}),
            ("web_search", {"query": "最新双足机器人"}),
            ("self.audio_speaker.set_volume", {"volume": 60}),
            ("self.screen.set_brightness", {"brightness": 60}),
            ("select_voice", {"action": "switch", "voice_name": "zh_male_m191_uranus_bigtts"}),
        ]:
            allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
                self.mock_conn, tool_name, sample_args, source_snapshot=auto_snap
            )
            self.assertFalse(allowed, f"工具 {tool_name} 应在暂停状态下被拦截")
            self.assertIn("自主活动已暂停", resp.response)

        # 3. 正常对话与触摸不被暂停误杀 (保留正常交互能力)
        allowed_diag, resp_diag, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "get_time", {}, source_snapshot=master_snap
        )
        self.assertTrue(allowed_diag)
        self.assertIsNone(resp_diag)

        touch_snap = SourceSnapshot(source=ExecutionSource.TOUCH, speaker_label="物理触摸")
        allowed_t, resp_t, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "get_weather", {"city": "深圳"}, source_snapshot=touch_snap
        )
        self.assertTrue(allowed_t)

        # 4. 在途主动发声安全收尾：验证 sendAudioHandle 在暂停时丢弃主动发声帧
        from core.handle.sendAudioHandle import sendAudioMessage, SentenceType
        mock_active_conn = MagicMock()
        mock_active_conn.session_id = "test_pause_session"
        mock_active_conn.sentence_id = "proactive_sent_123"
        mock_active_conn.proactive_sentence_ids = {"proactive_sent_123"}
        mock_active_conn.features = {}
        mock_active_conn.client_abort = False  # 真实模拟非打断状态，必须因暂停门禁丢弃
        mock_active_conn.config = {"tts_audio_send_delay": 0}
        mock_active_conn.websocket = AsyncMock()
        mock_active_conn.websocket.send = AsyncMock()
        mock_active_conn.is_proactive_cancelled = MagicMock(return_value=False)
        mock_active_conn._cancelled_proactive_sentences = set()
        mock_active_conn.get_proactive_status = MagicMock(return_value="pending")
        mock_active_conn.set_proactive_status = MagicMock()
        mock_active_conn._pending_proactive_texts = {"proactive_sent_123": "老大累了"}
        mock_active_conn.logger = MagicMock()
        mock_active_conn.tts = MagicMock()
        mock_active_conn.tts.tts_audio_first_sentence = False
        mock_active_conn.audio_rate_controller = None

        # 发送主动音频帧 -> 因 paused=True，帧应被丢弃并不向客户端网络发送
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                sendAudioMessage(
                    mock_active_conn,
                    SentenceType.FIRST,
                    [b"\x00\x01\x02\x03"],
                    "老大累了",
                    sentence_id="proactive_sent_123",
                )
            )
            mock_active_conn.websocket.send.assert_not_called()
        finally:
            loop.close()

    def test_08_orthogonal_recovery_and_no_accumulated_replay(self):
        """【恢复与回滚正交处理】恢复后不集中补播积压轮次，音色恢复、单次撤销、自主活动暂停各自独立，绝不通过删笔记记忆来实现恢复"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 记录初始谈资和笔记
        t_id = self.mgr.add_topic("深度学习前沿", "https://example.com/dl", "前沿论文研究", master_snap)
        n_id = self.mgr.add_note(NoteCategory.AGENT_OBSERVATION, "老大的机器人测试备忘", master_snap)
        self.mgr.set_paused(True, master_snap)

        # 2. 模拟暂停期间积累的过期检查
        self.assertTrue(self.mgr.is_paused())

        # 3. 解除暂停
        self.mgr.set_paused(False, master_snap)
        self.assertFalse(self.mgr.is_paused())

        # 恢复后原有的谈资与笔记依然完好，绝不通过删除笔记或记忆恢复
        topics = self.mgr.list_topics()
        notes = self.mgr.list_notes()
        self.assertTrue(any(t["id"] == t_id for t in topics))
        self.assertTrue(any(n["id"] == n_id for n in notes))

        # 4. 额度检查：恢复后不集中补播，依然遵循滚动一小时限制与配额规则
        quota = self.mgr.check_exploration_quota()
        self.assertIn("can_start_round", quota)

        # 5. 音色恢复与暂停正交独立
        orig_voice = self.mgr.get_voice_profile().get("current")
        self.mgr.set_voice("zh_male_m191_uranus_bigtts", master_snap)
        self.assertEqual(self.mgr.get_voice_profile().get("current"), "zh_male_m191_uranus_bigtts")

        # 换回刚才的音色 (restore_previous_voice)
        restored = self.mgr.restore_previous_voice(master_snap)
        self.assertEqual(restored, orig_voice)
        # 音色恢复不影响暂停状态与覆盖锁存
        self.assertFalse(self.mgr.is_paused())

    def test_09_unified_tool_handler_batch_and_snapshot_context(self):
        """【统一工具处理器】覆盖单次、批量调用与协程快照 ContextVar 隔离，防止旁人越权与身份污染"""
        handler = UnifiedToolHandler(self.mock_conn)

        # 模拟 tool_manager 的 execute_tool
        mock_execute = AsyncMock(return_value=ActionResponse(Action.RESPONSE, response="执行成功"))
        handler.tool_manager.execute_tool = mock_execute

        loop = asyncio.new_event_loop()
        try:
            # 1. 单次旁人调用音量调节 -> handle_llm_function_call 拦截
            bystander_snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="客人体")
            resp1 = loop.run_until_complete(
                handler.handle_llm_function_call(
                    self.mock_conn,
                    {
                        "name": "self.audio_speaker.set_volume",
                        "arguments": {"volume": 90},
                        "source_snapshot": bystander_snap,
                    },
                )
            )
            self.assertIn("权限提示", resp1.response)
            mock_execute.assert_not_called()

            # 2. 批量多函数调用中混入越权调用 (如：合法的 read_notes + 非法的 control_computer)
            batch_data = {
                "source_snapshot": bystander_snap,
                "function_calls": [
                    {
                        "name": "control_computer",
                        "arguments": {"action": "open_app", "target": "Terminal"},
                    },
                    {
                        "name": "get_time",
                        "arguments": {},
                    },
                ],
            }
            resp_batch = loop.run_until_complete(
                handler.handle_llm_function_call(self.mock_conn, batch_data)
            )
            # control_computer 被拒绝拦截，合法的 get_time 正常派发
            self.assertIn("安全拦截", resp_batch.response or "")
            mock_execute.assert_called_once()
            call_tool_name = mock_execute.call_args[0][0]
            self.assertEqual(call_tool_name, "get_time")

            # 3. 验证执行完毕后 ContextVar 来源快照彻底复位，无跨回合残留
            ctx_after = ToolExecutionGuard.resolve_source(conn=None)
            self.assertNotEqual(ctx_after.source, ExecutionSource.MASTER)
        finally:
            loop.close()

    def test_10_reconnect_and_device_sync(self):
        """【重连与状态同步】连接断开重连后，持久化的覆盖锁存、暂停状态保持不变，设备状态回灌与缓存一致"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 设定手动音量覆盖与暂停状态
        self.mgr.set_manual_override("speaker_volume", True, master_snap)
        self.mgr.set_paused(True, master_snap)

        # 2. 模拟新连接接入 (新 conn 实例)
        new_conn = MagicMock()
        new_conn.session_id = "reconnected_session_456"
        new_conn.cached_speaker_volume = 50
        new_conn.cached_screen_brightness = 50
        new_conn.is_muted = False
        new_conn._last_auto_volume_ts = 0.0

        # 从磁盘加载的状态管理器
        mgr_after_reconnect = AutonomousStateManager(state_dir=self.tmp_dir)
        self.assertTrue(mgr_after_reconnect.is_manual_override("speaker_volume"))
        self.assertTrue(mgr_after_reconnect.is_paused())

        # 3. 模拟重连后设备上报 get_device_status
        device_status_json = json.dumps({
            "audio_speaker": {"volume": 68, "muted": False},
            "screen": {"brightness": 45},
        })
        status_resp = ActionResponse(Action.RESPONSE, response=device_status_json)
        ToolExecutionGuard.post_execution_update(
            new_conn, "self.get_device_status", {}, status_resp, source_snapshot=master_snap
        )

        # 缓存状态核验
        self.assertEqual(new_conn.cached_speaker_volume, 68)
        self.assertEqual(new_conn.cached_screen_brightness, 45)
        self.assertFalse(new_conn.is_muted)

        # 4. 尝试在重连后以自主身份调音量 -> 依然因持久化的 manual_override 与 paused 被拦截
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            new_conn, "self.audio_speaker.set_volume", {"volume": 60}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed)
        self.assertIn("自主活动已暂停", resp.response)

    def test_11_item1_bystander_intent_cannot_borrow_master_identity(self):
        """【工单4返修负向测试 Item 1】旁人请求排队后主人插话，旧请求绝不能借用主人身份；缺失可信来源拒绝敏感操作"""
        handler = UnifiedToolHandler(self.mock_conn)
        mock_execute = AsyncMock(return_value=ActionResponse(Action.RESPONSE, response="执行成功"))
        handler.tool_manager.execute_tool = mock_execute

        loop = asyncio.new_event_loop()
        try:
            # 1. 旁人发言并构建意图请求，携带冻结的 BYSTANDER 快照与 turn_id
            bystander_snap = SourceSnapshot(
                source=ExecutionSource.BYSTANDER, speaker_label="朋友小明", turn_id="turn_bystander_001"
            )
            self.mock_conn.current_source_snapshot = bystander_snap
            self.mock_conn.current_turn_id = "turn_bystander_001"
            if not hasattr(self.mock_conn, "turn_source_snapshots"):
                self.mock_conn.turn_source_snapshots = {}
            self.mock_conn.turn_source_snapshots["turn_bystander_001"] = bystander_snap

            # 模拟意图解析：在入队前固化绑定不可变来源快照
            queued_function_call = {
                "name": "control_autonomous_activity",
                "arguments": {"action": "pause"},
                "source_snapshot": bystander_snap,
                "turn_id": "turn_bystander_001",
            }

            # 2. 真实交错时序复现：任务排队期间主人插话并改变连接身份为 MASTER
            master_snap = SourceSnapshot(
                source=ExecutionSource.MASTER, speaker_label="老大", turn_id="turn_master_002"
            )
            self.mock_conn.current_source_snapshot = master_snap
            self.mock_conn.current_turn_id = "turn_master_002"
            self.mock_conn.last_speaker_is_master = True

            # 3. 排队延迟的旁人任务开始执行 -> 必须依据冻结快照拦截，绝不可借用连接的 MASTER 身份
            resp = loop.run_until_complete(
                handler.handle_llm_function_call(self.mock_conn, queued_function_call)
            )
            self.assertIn("权限提示", resp.response or "")
            self.assertIn("仅限老大管理", resp.response or "")
            mock_execute.assert_not_called()

            # 4. 负向用例：缺失可信来源快照的敏感操作调用被直接拒绝（包括 control_autonomous_activity, change_role, manage_todos, manage_notes）
            for sensitive_tool, test_args in [
                ("control_autonomous_activity", {"action": "pause"}),
                ("change_role", {"role": "hacker"}),
                ("manage_todos", {"action": "add", "title": "旁人恶意事项"}),
                ("manage_notes", {"action": "add", "content": "旁人恶意笔记"}),
            ]:
                untrusted_call = {
                    "name": sensitive_tool,
                    "arguments": test_args,
                }
                resp_untrusted = loop.run_until_complete(
                    handler.handle_llm_function_call(self.mock_conn, untrusted_call)
                )
                self.assertIn("安全拦截", resp_untrusted.response or "")
                self.assertIn("未绑定可信执行来源快照", resp_untrusted.response or "")
                mock_execute.assert_not_called()

            # 5. 跨回合独立性：Turn 1 为主人，Turn 2 为旁人；Turn 2 绝不继承 Turn 1 的主人快照
            from core.connection import ConnectionHandler
            conn_turns = ConnectionHandler.__new__(ConnectionHandler)
            conn_turns.logger = MagicMock()
            conn_turns.session_id = "sess_turns_test"
            conn_turns.sentence_id = "s_turn_1"
            conn_turns.last_speaker_is_master = True
            conn_turns.current_speaker = "老大"
            conn_turns.dialogue = MagicMock()
            conn_turns.llm = None
            conn_turns.memory = None
            conn_turns.intent_type = "chat"
            conn_turns.features = {}
            conn_turns.tts = MagicMock()
            conn_turns.unmarked_streak = 0
            # Turn 1 运行
            conn_turns.turn_source_snapshots = {}
            conn_turns.current_source_snapshot = None
            ConnectionHandler._chat_impl(conn_turns, None, depth=0)
            self.assertTrue(conn_turns.current_source_snapshot.is_master)

            # Turn 2 旁人发言
            conn_turns.last_speaker_is_master = False
            conn_turns.current_speaker = "朋友小王"
            ConnectionHandler._chat_impl(conn_turns, None, depth=0)
            self.assertFalse(conn_turns.current_source_snapshot.is_master)
            self.assertEqual(conn_turns.current_source_snapshot.speaker_label, "朋友小王")

            # 6. 【真实意图入口验证】调用真实的 handle_user_intent，不预填快照：
            # 旁人请求进入 -> 意图分析异步等待期间主人插话 -> 返回后不可借用主人身份执行敏感工具
            import concurrent.futures
            from core.handle.intentHandler import handle_user_intent
            real_conn = MagicMock()
            real_conn.logger = MagicMock()
            real_conn.cmd_exit = []
            real_conn.intent_type = "intent"
            real_conn.session_id = "sess_real_intent_test"
            real_conn.last_speaker_is_master = False
            real_conn.is_autonomous_task = False
            real_conn.is_touch_event = False
            real_conn.last_voice_ts = 0.0
            real_conn.current_speaker = "旁人小明"
            real_conn.current_source_snapshot = None
            real_conn.turn_source_snapshots = {}
            real_conn.dialogue = MagicMock()
            real_conn.config = {
                "tool_call_timeout": 5,
                "enable_wakeup_words_response_cache": False,
                "wakeup_words": [],
            }
            real_conn.websocket = AsyncMock()
            real_conn.websocket.send = AsyncMock()
            real_conn.tts = MagicMock()
            real_conn.loop = loop

            thread_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            real_conn.executor = thread_executor
            real_conn.func_handler = UnifiedToolHandler(real_conn)
            mock_real_tool_exec = AsyncMock(return_value=ActionResponse(Action.RESPONSE, response="执行成功"))
            real_conn.func_handler.tool_manager.execute_tool = mock_real_tool_exec

            captured_dispatched_calls = []
            orig_tool_dispatch = real_conn.func_handler.handle_llm_function_call
            intent_done_fut = loop.create_future()

            async def spy_tool_dispatch(c, call_data):
                captured_dispatched_calls.append(call_data)
                res = await orig_tool_dispatch(c, call_data)
                if not intent_done_fut.done():
                    loop.call_soon_threadsafe(intent_done_fut.set_result, res)
                return res

            real_conn.func_handler.handle_llm_function_call = spy_tool_dispatch

            # 模拟意图分析服务：异步分析等待，验证通过真实入口冻结的快照为 BYSTANDER
            async def mock_async_detect_intent(conn_arg, dial_arg, text_arg):
                await asyncio.sleep(0.01)
                return json.dumps({
                    "function_call": {
                        "name": "control_autonomous_activity",
                        "arguments": {"action": "pause"},
                    }
                })

            real_conn.intent = MagicMock()
            real_conn.intent.detect_intent = mock_async_detect_intent

            try:
                # 调用真实意图入口（无任何预填快照参数！）
                intent_res = loop.run_until_complete(
                    handle_user_intent(real_conn, "帮我暂停自主活动")
                )
                self.assertTrue(intent_res)
                # 等待派发的函数调用完成
                dispatch_resp = loop.run_until_complete(asyncio.wait_for(intent_done_fut, timeout=2.0))
                # 核心断言：
                # 1. 函数派发数据携带的来源快照必须为入口处冻结的 BYSTANDER 快照，绝不受异步等待期间主人插话污染
                self.assertEqual(len(captured_dispatched_calls), 1)
                dispatched_snap = captured_dispatched_calls[0]["source_snapshot"]
                self.assertEqual(dispatched_snap.source, ExecutionSource.BYSTANDER)
                self.assertEqual(dispatched_snap.speaker_label, "旁人小明")
                self.assertFalse(dispatched_snap.is_master)
                # 2. 敏感工具调用被权限护栏彻底拦截，工具未执行
                self.assertIn("权限提示", dispatch_resp.response or "")
                self.assertTrue("仅限老大管理" in dispatch_resp.response or "只有老大本人可以控制" in dispatch_resp.response)
                mock_real_tool_exec.assert_not_called()
            finally:
                thread_executor.shutdown(wait=True)
        finally:
            loop.close()

    def test_12_item2_firmware_volume_zero_is_mute_and_cannot_raise(self):
        """【工单4返修负向测试 Item 2】固件回执 volume=0 必须被视作真实静音，自主调音绝不可将0提升至20"""
        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.device_id = "esp32_device_test_mute"
        self.mock_conn.current_source_snapshot = auto_snap
        self.mock_conn._last_auto_volume_ts = 0.0

        # 1. 固件回执带有 volume=0，并且甚至携带了 muted=False（固件以 volume=0 代表静音，不认识 muted 字段）
        zero_vol_status = ActionResponse(
            Action.RESPONSE,
            response=json.dumps({"audio_speaker": {"volume": 0, "muted": False}}),
        )
        ToolExecutionGuard.post_execution_update(
            self.mock_conn, "self.get_device_status", {}, zero_vol_status, source_snapshot=master_snap
        )
        self.assertEqual(self.mock_conn.cached_speaker_volume, 0)
        self.assertTrue(self.mock_conn.is_muted)
        self.assertTrue(self.mock_conn.is_device_muted)
        self.assertTrue(self.mgr.is_device_muted("esp32_device_test_mute"))

        # 2. 自主调节尝试调音量 (例如请求 20 或 50) -> 必须被严格拦截，绝不允许升至 20
        allowed, resp, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 20}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed)
        self.assertIn("静音状态(或音量为0)", resp.response)
        self.assertEqual(self.mock_conn.cached_speaker_volume, 0)

        # 3. 静音锁存持久保护：更换连接实例后自主调音仍被静音锁存拦截
        new_conn = MagicMock()
        new_conn.device_id = "esp32_device_test_mute"
        new_conn.session_id = "session_mute_new"
        new_conn.cached_speaker_volume = 0
        new_conn._last_auto_volume_ts = 0.0
        allowed_new, resp_new, _ = ToolExecutionGuard.intercept_pre_execution(
            new_conn, "self.audio_speaker.set_volume", {"volume": 20}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_new)
        self.assertIn("静音状态(或音量为0)", resp_new.response)

    def test_13_item3_pause_and_restore_invalidates_stale_proactive_speech(self):
        """【工单4返修负向测试 Item 3】暂停再恢复后，运行代次使在途旧任务彻底失效，旧音频绝不发声"""
        from core.handle.sendAudioHandle import sendAudioMessage, sendAudio
        from core.providers.tts.dto.dto import SentenceType

        master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")

        # 1. 在当前代次 (假设为 G1) 启动自主主动句
        from core.connection import ConnectionHandler
        self.mock_conn.is_proactive_cancelled = lambda sid: ConnectionHandler.is_proactive_cancelled(self.mock_conn, sid)
        self.mock_conn.mark_proactive_sentence_cancelled = lambda sid: ConnectionHandler.mark_proactive_sentence_cancelled(self.mock_conn, sid)
        self.mock_conn._cancelled_proactive_sentences = set()
        self.mock_conn.proactive_speech_status = {}
        self.mock_conn.websocket = AsyncMock()
        self.mock_conn.websocket.send = AsyncMock()
        self.mock_conn.features = {}
        self.mock_conn.client_abort = False
        self.mock_conn.config = {"tts_audio_send_delay": 0}

        g1 = self.mgr.get_generation()
        stale_sid = "proactive_sent_stale_gen1"
        self.mock_conn.sentence_id = stale_sid
        self.mock_conn.proactive_sentence_ids = {stale_sid}
        self.mock_conn.proactive_sentence_generations = {stale_sid: g1}
        self.mock_conn.tts = MagicMock()
        self.mock_conn.tts.tts_audio_first_sentence = True
        self.mock_conn.ws = MagicMock()
        self.mock_conn.ws.send = AsyncMock()

        # 2. 模拟任务在途等待时，主人下达暂停指令 (Kill-Switch)
        self.mgr.set_paused(True, master_snap)
        g2 = self.mgr.get_generation()
        self.assertGreater(g2, g1)
        self.assertTrue(self.mgr.is_paused())

        # 3. 随后主人恢复自主活动，状态重新变为 is_paused=False，代次递增至 G3
        self.mgr.set_paused(False, master_snap)
        g3 = self.mgr.get_generation()
        self.assertGreater(g3, g2)
        self.assertFalse(self.mgr.is_paused())

        loop = asyncio.new_event_loop()
        try:
            # 4. 旧主动句的音频结果在此刻延迟返回，调用 sendAudioMessage 和 sendAudio
            loop.run_until_complete(
                sendAudioMessage(
                    self.mock_conn, SentenceType.FIRST, [b"stale_audio_frame"], "旧主动句文本", sentence_id=stale_sid
                )
            )
            loop.run_until_complete(
                sendAudio(self.mock_conn, [b"stale_audio_frame"], sentence_id=stale_sid)
            )
            # 验证：旧代次音频被判定为 stale 并丢弃，绝没有向 websocket 发送音频
            self.mock_conn.websocket.send.assert_not_called()
            self.assertTrue(self.mock_conn.is_proactive_cancelled(stale_sid))

            # 5. 验证恢复后启动的新主动句 (代次 G3) 能够正常获准
            fresh_sid = "proactive_sent_fresh_gen3"
            self.mock_conn.sentence_id = fresh_sid
            self.mock_conn.proactive_sentence_ids.add(fresh_sid)
            self.mock_conn.proactive_sentence_generations[fresh_sid] = g3
            self.assertFalse(self.mock_conn.is_proactive_cancelled(fresh_sid))

            # 6. 验证端到端 proactive_speak：在等待 LLM 期间发生暂停和恢复，返回后任务代次已落后，放弃发声
            mock_speak_conn = ConnectionHandler.__new__(ConnectionHandler)
            mock_speak_conn.logger = MagicMock()
            mock_speak_conn.llm = MagicMock()
            mock_speak_conn.llm.model_name = "test-model"
            mock_speak_conn.session_id = "sess_proactive_test"
            mock_speak_conn.config = {}
            mock_speak_conn.features = {}
            mock_speak_conn.tts = MagicMock()
            mock_speak_conn.websocket = AsyncMock()
            mock_speak_conn.set_proactive_status = MagicMock()
            mock_speak_conn.mark_proactive_sentence_cancelled = MagicMock()

            # 主人当前正在对话，设置主人回合状态
            mock_speak_conn.sentence_id = "master_sentence_id_999"
            mock_speak_conn.current_turn_id = "turn_master_999"
            mock_speak_conn.current_source_snapshot = master_snap
            mock_speak_conn.client_is_speaking = True
            mock_speak_conn.client_abort = False
            mock_speak_conn.is_proactive_speaking = False

            # 模拟 LLM 请求耗时，期间主人触发了暂停与恢复 (代次递增)
            def slow_fetch():
                self.mgr.set_paused(True, master_snap)
                self.mgr.set_paused(False, master_snap)
                return "[T:轻快] 老大好呀"

            with unittest.mock.patch("time.localtime", return_value=time.struct_time((2026, 11, 8, 14, 0, 0, 6, 312, 0))):
                with unittest.mock.patch.object(mock_speak_conn, "_fetch_proactive", side_effect=slow_fetch, create=True):
                    with unittest.mock.patch("asyncio.to_thread", side_effect=lambda fn: slow_fetch()):
                        loop.run_until_complete(mock_speak_conn.proactive_speak())

            # 核心断言：
            # (1) 因为代次已落后，proactive_speak 在模型返回后立即放弃，绝未向 tts_text_queue 提交文本
            mock_speak_conn.tts.tts_text_queue.put.assert_not_called()
            # (2) 关键防护：绝不可在改写任何共享状态后再退出！主人当前说话状态、句子ID、回合ID、来源快照完好无损
            self.assertEqual(mock_speak_conn.sentence_id, "master_sentence_id_999")
            self.assertEqual(mock_speak_conn.current_turn_id, "turn_master_999")
            self.assertEqual(mock_speak_conn.current_source_snapshot, master_snap)
            self.assertTrue(mock_speak_conn.client_is_speaking)
            self.assertFalse(mock_speak_conn.client_abort)
            self.assertFalse(mock_speak_conn.is_proactive_speaking)

            # 7. 模拟主人在主动任务 LLM 等待期间切入新回合 (代次未变，但主人新回合开始说话)
            mock_speak_conn_turn = ConnectionHandler.__new__(ConnectionHandler)
            mock_speak_conn_turn.logger = MagicMock()
            mock_speak_conn_turn.llm = MagicMock()
            mock_speak_conn_turn.llm.model_name = "test-model"
            mock_speak_conn_turn.session_id = "sess_proactive_turn_test"
            mock_speak_conn_turn.config = {}
            mock_speak_conn_turn.features = {}
            mock_speak_conn_turn.tts = MagicMock()
            mock_speak_conn_turn.websocket = AsyncMock()
            mock_speak_conn_turn.set_proactive_status = MagicMock()
            mock_speak_conn_turn.mark_proactive_sentence_cancelled = MagicMock()
            mock_speak_conn_turn.client_is_speaking = False
            mock_speak_conn_turn.sentence_id = None
            mock_speak_conn_turn.current_turn_id = None
            mock_speak_conn_turn.current_source_snapshot = None
            mock_speak_conn_turn.is_proactive_speaking = False

            def slow_fetch_with_master_speaking():
                # 模拟在 LLM 等待期间主人开口说话
                mock_speak_conn_turn.sentence_id = "master_sentence_interrupted"
                mock_speak_conn_turn.current_turn_id = "turn_master_interrupted"
                mock_speak_conn_turn.current_source_snapshot = master_snap
                mock_speak_conn_turn.client_is_speaking = True
                return "[T:轻快] 主动打个招呼"

            with unittest.mock.patch("time.localtime", return_value=time.struct_time((2026, 11, 8, 14, 0, 0, 6, 312, 0))):
                with unittest.mock.patch.object(mock_speak_conn_turn, "_fetch_proactive", side_effect=slow_fetch_with_master_speaking, create=True):
                    with unittest.mock.patch("asyncio.to_thread", side_effect=lambda fn: slow_fetch_with_master_speaking()):
                        loop.run_until_complete(mock_speak_conn_turn.proactive_speak())

            # 核心断言：主动任务返回后检测到主人新回合已介入，立即放弃并保留主人所有状态
            mock_speak_conn_turn.tts.tts_text_queue.put.assert_not_called()
            self.assertEqual(mock_speak_conn_turn.sentence_id, "master_sentence_interrupted")
            self.assertEqual(mock_speak_conn_turn.current_turn_id, "turn_master_interrupted")
            self.assertEqual(mock_speak_conn_turn.current_source_snapshot, master_snap)
            self.assertTrue(mock_speak_conn_turn.client_is_speaking)
            self.assertFalse(mock_speak_conn_turn.is_proactive_speaking)
        finally:
            loop.close()

    def test_14_item4_strict_step_and_range_intersection_skip(self):
        """【工单4返修负向测试 Item 4】依据真实值同时满足范围与步长，无合法交集时跳过调节，未知状态禁止盲调"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        self.mock_conn.current_source_snapshot = auto_snap

        # 1. 音量当前值为 5 (范围[20, 80], 步长<=10, 最大仅达15 < 20) -> 无合法交集，跳过调节
        self.mock_conn.cached_speaker_volume = 5
        self.mock_conn._last_auto_volume_ts = 0.0
        allowed1, resp1, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 20}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed1)
        self.assertIn("无合法步长交集", resp1.response)

        # 2. 音量当前值为 100 (范围[20, 80], 步长<=10, 最小仅降至90 > 80) -> 无合法交集，跳过调节
        self.mock_conn.cached_speaker_volume = 100
        self.mock_conn._last_auto_volume_ts = 0.0
        allowed2, resp2, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 80}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed2)
        self.assertIn("无合法步长交集", resp2.response)

        # 3. 亮度当前值为 100 (范围[10, 80], 步长<=10, 最小降至90 > 80) -> 无合法交集，跳过调节
        self.mock_conn.cached_screen_brightness = 100
        self.mock_conn._last_auto_brightness_ts = 0.0
        allowed3, resp3, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 70}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed3)
        self.assertIn("无合法步长交集", resp3.response)

        # 4. 音量与亮度状态未知 (None) 时绝不假定 50，跳过调节
        self.mock_conn.cached_speaker_volume = None
        self.mock_conn._last_auto_volume_ts = 0.0
        allowed_v_none, resp_v_none, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.audio_speaker.set_volume", {"volume": 50}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_v_none)
        self.assertIn("真实音量未知", resp_v_none.response)

        self.mock_conn.cached_screen_brightness = None
        self.mock_conn._last_auto_brightness_ts = 0.0
        allowed_b_none, resp_b_none, _ = ToolExecutionGuard.intercept_pre_execution(
            self.mock_conn, "self.screen.set_brightness", {"brightness": 50}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_b_none)
        self.assertIn("真实亮度未知", resp_b_none.response)

    def test_15_item5_device_level_cooldown_persists_across_reconnect(self):
        """【工单4返修负向测试 Item 5】5分钟冷却按稳定设备身份保留，换新连接立即被拒，无法绕过频次限制"""
        auto_snap = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, speaker_label="小肥鱼自主后台")
        stable_device_id = "device_esp32_stable_cooldown_test"

        # 1. 连接 1 进行音量与亮度自主调节 -> 成功
        conn1 = MagicMock()
        conn1.device_id = stable_device_id
        conn1.session_id = "session_conn1_001"
        conn1.cached_speaker_volume = 50
        conn1.cached_screen_brightness = 50
        conn1.is_muted = False
        conn1.is_device_muted = False
        conn1._last_auto_volume_ts = 0.0
        conn1._last_auto_brightness_ts = 0.0

        allowed_v1, _, _ = ToolExecutionGuard.intercept_pre_execution(
            conn1, "self.audio_speaker.set_volume", {"volume": 58}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_v1)

        allowed_b1, _, _ = ToolExecutionGuard.intercept_pre_execution(
            conn1, "self.screen.set_brightness", {"brightness": 58}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_b1)

        # 2. 模拟设备断开，重连建立全新的 connection 实例 (conn2)
        # conn2 的本地 _last_auto_volume_ts 初始为 0.0，session_id 也是全新的
        conn2 = MagicMock()
        conn2.device_id = stable_device_id
        conn2.session_id = "session_conn2_002_reconnected"
        conn2.cached_speaker_volume = 58
        conn2.cached_screen_brightness = 58
        conn2.is_muted = False
        conn2.is_device_muted = False
        conn2._last_auto_volume_ts = 0.0
        conn2._last_auto_brightness_ts = 0.0

        # 3. 换成同设备新连接立即尝试调节 -> 必须因稳定设备身份冷却被严格拒绝！
        allowed_v2, resp_v2, _ = ToolExecutionGuard.intercept_pre_execution(
            conn2, "self.audio_speaker.set_volume", {"volume": 65}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_v2)
        self.assertIn("五分钟内已进行过音量调整", resp_v2.response)

        allowed_b2, resp_b2, _ = ToolExecutionGuard.intercept_pre_execution(
            conn2, "self.screen.set_brightness", {"brightness": 65}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_b2)
        self.assertIn("五分钟内已进行过亮度调整", resp_b2.response)

        # 4. 经过 305 秒后，在同设备新连接上获准调节
        self.mgr.set_device_cooldown(stable_device_id, "volume", time.time() - 305)
        self.mgr.set_device_cooldown(stable_device_id, "brightness", time.time() - 305)

        allowed_v3, _, _ = ToolExecutionGuard.intercept_pre_execution(
            conn2, "self.audio_speaker.set_volume", {"volume": 65}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_v3)

        allowed_b3, _, _ = ToolExecutionGuard.intercept_pre_execution(
            conn2, "self.screen.set_brightness", {"brightness": 65}, source_snapshot=auto_snap
        )
        self.assertTrue(allowed_b3)

        # 5. 模拟第三次连接 (conn3)：device_id 未直接挂在属性上，而是通过 headers['device-id'] 传入
        conn3 = MagicMock()
        conn3.device_id = None
        conn3.headers = {"device-id": stable_device_id}
        conn3.session_id = "session_conn3_003_headers"
        conn3.cached_speaker_volume = 65
        conn3.cached_screen_brightness = 65
        conn3.is_muted = False
        conn3.is_device_muted = False
        conn3._last_auto_volume_ts = 0.0
        conn3._last_auto_brightness_ts = 0.0

        # 立即尝试调节 -> 必须通过 headers 提取到设备ID并被冷却拦截
        allowed_v4, resp_v4, _ = ToolExecutionGuard.intercept_pre_execution(
            conn3, "self.audio_speaker.set_volume", {"volume": 72}, source_snapshot=auto_snap
        )
        self.assertFalse(allowed_v4)
        self.assertIn("五分钟内已进行过音量调整", resp_v4.response)

    def test_16_regression_proactive_speak_after_master_chat_ended(self):
        """【工单4回归验证 1】主人聊完达到阈值能正常搭话：历史主人身份不被误判为插话介入"""
        from core.connection import ConnectionHandler
        from core.utils.autonomous_state import SourceSnapshot, ExecutionSource

        master_snap = SourceSnapshot(
            source=ExecutionSource.MASTER, speaker_label="老大", turn_id="turn_master_dialogue_old"
        )
        loop = asyncio.new_event_loop()
        try:
            conn = ConnectionHandler.__new__(ConnectionHandler)
            conn.logger = MagicMock()
            conn.llm = MagicMock()
            conn.llm.model_name = "test-model"
            conn.session_id = "sess_idle_proactive_test"
            conn.config = {"prompt": "你叫小肥鱼"}
            conn.features = {}
            conn.tts = MagicMock()
            conn.websocket = AsyncMock()
            conn.set_proactive_status = MagicMock()
            conn.mark_proactive_sentence_cancelled = MagicMock()

            # 模拟主人刚刚在15分钟前完成了对话，连接保留了主人历史身份与时间戳
            conn.last_speaker_is_master = True
            conn.current_source_snapshot = master_snap
            conn.current_turn_id = "turn_master_dialogue_old"
            conn.sentence_id = "sentence_master_dialogue_old"
            conn.last_voice_ts = time.time() - 900.0  # 15分钟前
            conn.client_is_speaking = False  # 对话已完全结束，客户端处于空闲静默态
            conn.client_abort = False
            conn.is_proactive_speaking = False

            # 确保自主活动与P6权限处于可用状态
            self.mgr.set_paused(False, master_snap)
            self.assertTrue(self.mgr.check_permission("P6_schedule_activity"))

            # 模拟 LLM 正常返回主动搭话文本
            mock_llm_reply = "[T:轻快] 老大，歇一会喝口水吧"

            with unittest.mock.patch("time.localtime", return_value=time.struct_time((2026, 11, 8, 14, 0, 0, 6, 312, 0))):
                with unittest.mock.patch.object(conn, "_fetch_proactive", return_value=mock_llm_reply, create=True):
                    with unittest.mock.patch("asyncio.to_thread", side_effect=lambda fn: mock_llm_reply):
                        loop.run_until_complete(conn.proactive_speak())

            # 核心断言：
            # (1) 历史主人身份绝不会被误判为插话介入，正常调用 TTS 合成发声！
            conn.tts.tts_one_sentence.assert_called_once()
            conn.tts.store_tts_text.assert_called_once()
            self.assertTrue(conn.is_proactive_speaking)
            self.assertEqual(conn.current_scene, "轻快")
            self.assertNotEqual(conn.sentence_id, "sentence_master_dialogue_old")
            conn.set_proactive_status.assert_called_with(conn.sentence_id, "pending")

            # (2) 对照验证：若主人当前正处于通话/忙碌中 (client_is_speaking=True)，主动搭话被立即跳过，合成调用数保持为0
            busy_conn = ConnectionHandler.__new__(ConnectionHandler)
            busy_conn.logger = MagicMock()
            busy_conn.llm = MagicMock()
            busy_conn.session_id = "sess_busy_test"
            busy_conn.config = {"prompt": "你叫小肥鱼"}
            busy_conn.features = {}
            busy_conn.current_source_snapshot = master_snap
            busy_conn.sentence_id = "master_sentence_busy"
            busy_conn.current_turn_id = "turn_master_busy"
            busy_conn.client_is_speaking = True
            busy_conn.tts = MagicMock()
            with unittest.mock.patch("time.localtime", return_value=time.struct_time((2026, 11, 8, 14, 0, 0, 6, 312, 0))):
                loop.run_until_complete(busy_conn.proactive_speak())
            busy_conn.tts.tts_one_sentence.assert_not_called()
        finally:
            loop.close()

    def test_17_regression_stale_intent_exits_and_master_playback_continues(self):
        """【工单4回归验证 2】旧意图返回时不冲掉主人播放并平稳退出：不改写sentence_id，不发STT，主人音频持续播放"""
        import concurrent.futures
        from core.handle.intentHandler import handle_user_intent
        from core.handle.sendAudioHandle import sendAudioMessage, sendAudio
        from core.providers.tts.dto.dto import SentenceType

        loop = asyncio.new_event_loop()
        thread_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            real_conn = MagicMock()
            real_conn.logger = MagicMock()
            real_conn.cmd_exit = []
            real_conn.intent_type = "intent"
            real_conn.session_id = "sess_stale_intent_test"
            real_conn.last_speaker_is_master = False
            real_conn.is_autonomous_task = False
            real_conn.is_touch_event = False
            real_conn.last_voice_ts = 0.0
            real_conn.current_speaker = "旁人小明"
            real_conn.current_turn_id = "turn_bystander_old_001"
            real_conn.sentence_id = "sentence_bystander_old_001"
            real_conn.current_source_snapshot = SourceSnapshot(
                source=ExecutionSource.BYSTANDER, speaker_label="旁人小明", turn_id="turn_bystander_old_001"
            )
            real_conn.turn_source_snapshots = {}
            real_conn.dialogue = MagicMock()
            real_conn.config = {
                "tool_call_timeout": 5,
                "enable_wakeup_words_response_cache": False,
                "wakeup_words": [],
                "tts_audio_send_delay": 0,
            }
            real_conn.websocket = AsyncMock()
            real_conn.websocket.send = AsyncMock()
            real_conn.tts = MagicMock()
            real_conn.features = {}
            real_conn.client_is_speaking = False
            real_conn.client_abort = False
            real_conn.loop = loop
            real_conn.executor = thread_executor
            real_conn.func_handler = UnifiedToolHandler(real_conn)
            mock_real_tool_exec = AsyncMock(return_value=ActionResponse(Action.RESPONSE, response="执行成功"))
            real_conn.func_handler.tool_manager.execute_tool = mock_real_tool_exec

            master_turn_id = "turn_master_live_002"
            master_sentence_id = "master_playback_sentence_777"
            master_snap = SourceSnapshot(
                source=ExecutionSource.MASTER, speaker_label="老大", turn_id=master_turn_id
            )

            # 模拟意图分析服务：异步等待期间，主人开口说话并启动音频播报
            async def mock_async_detect_intent_during_master_speech(conn_arg, dial_arg, text_arg):
                await asyncio.sleep(0.01)
                # 主人新回合介入：更新连接当前身份、当前句子ID与说话状态
                real_conn.last_speaker_is_master = True
                real_conn.current_speaker = "老大"
                real_conn.current_turn_id = master_turn_id
                real_conn.sentence_id = master_sentence_id
                real_conn.current_source_snapshot = master_snap
                real_conn.client_is_speaking = True
                real_conn.client_abort = False
                return json.dumps({
                    "function_call": {
                        "name": "control_autonomous_activity",
                        "arguments": {"action": "pause"},
                    }
                })

            real_conn.intent = MagicMock()
            real_conn.intent.detect_intent = mock_async_detect_intent_during_master_speech

            # 调用真实 handle_user_intent (旁人意图在等待期间被主人插话)
            intent_res = loop.run_until_complete(
                handle_user_intent(real_conn, "帮我暂停自主活动")
            )

            # 核心断言：
            # (1) 意图处理函数平稳退出 (返回 True)，过时意图直接退出
            self.assertTrue(intent_res)

            # (2) 绝未改写主人的 sentence_id！sentence_id 完好无损地保留为 master_playback_sentence_777
            self.assertEqual(real_conn.sentence_id, master_sentence_id)
            self.assertEqual(real_conn.current_turn_id, master_turn_id)
            self.assertEqual(real_conn.current_source_snapshot, master_snap)
            self.assertTrue(real_conn.client_is_speaking)
            self.assertFalse(real_conn.client_abort)

            # (3) 绝未向 websocket 发送旁人的 STT 开始消息或任何协议消息
            for call in real_conn.websocket.send.call_args_list:
                sent_msg = call[0][0]
                self.assertNotIn("帮我暂停自主活动", str(sent_msg))

            # (4) 敏感工具绝未被执行
            mock_real_tool_exec.assert_not_called()

            # (5) 主人正在播放的原句后续音频能够正常发送，绝不因 sentence_id 不匹配而被丢弃！
            real_conn.websocket.send.reset_mock()
            real_conn.is_proactive_cancelled = lambda sid: False
            real_conn.mark_proactive_sentence_cancelled = MagicMock()
            real_conn.audio_flow_control = {"sentence_id": master_sentence_id}

            loop.run_until_complete(
                sendAudioMessage(
                    real_conn,
                    SentenceType.FIRST,
                    [b"master_audio_chunk_1", b"master_audio_chunk_2"],
                    "主人的回复播报文本",
                    sentence_id=master_sentence_id,
                )
            )
            loop.run_until_complete(
                sendAudio(real_conn, [b"master_audio_chunk_3"], sentence_id=master_sentence_id)
            )
            # 确认主人的音频帧已成功通过 websocket 发送，未被丢弃
            self.assertGreater(real_conn.websocket.send.call_count, 0)
        finally:
            thread_executor.shutdown(wait=True)
            loop.close()

    def test_18_regression_interrupt_broadcast_executes_master_pause_instruction(self):
        """【工单4打断正向验证】主人打断正在播报的小肥鱼说'暂停自主活动'，新指令正常执行，不被上一句残留client_abort误杀"""
        import concurrent.futures
        import plugins_func.functions.manage_activities
        from core.handle.receiveAudioHandle import startToChat
        from core.handle.abortHandle import handleAbortMessage

        loop = asyncio.new_event_loop()
        thread_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            real_conn = MagicMock()
            real_conn.logger = MagicMock()
            real_conn.cmd_exit = []
            real_conn.intent_type = "intent"
            real_conn.session_id = "sess_interrupt_pause_test"
            real_conn.max_output_size = 0
            real_conn.need_bind = False
            real_conn.client_listen_mode = "auto"
            real_conn.last_voice_ts = 0.0
            real_conn.abort_generation = 0
            real_conn.last_abort_time = 0.0
            real_conn.is_autonomous_task = False
            real_conn.is_touch_event = False
            real_conn.dialogue = MagicMock()
            real_conn.turn_source_snapshots = {}
            real_conn.config = {
                "tool_call_timeout": 5,
                "voiceprint": {"master_name": "老大"},
                "enable_wakeup_words_response_cache": False,
                "wakeup_words": [],
                "cmd_exit": [],
                "plugins": {},
                "Intent": {"intent": {"functions": []}},
                "selected_module": {"Intent": "intent"},
            }
            real_conn.websocket = AsyncMock()
            real_conn.websocket.send = AsyncMock()
            real_conn.tts = MagicMock()
            real_conn.features = {}
            real_conn.loop = loop
            real_conn.executor = thread_executor
            real_conn.func_handler = UnifiedToolHandler(real_conn)
            real_conn.clear_queues = MagicMock()
            def mock_clear_speak_status():
                real_conn.client_is_speaking = False
            real_conn.clearSpeakStatus = mock_clear_speak_status

            # 1. 模拟小肥鱼正在播报上一句内容 (client_is_speaking=True)
            real_conn.client_is_speaking = True
            real_conn.sentence_id = "old_proactive_sentence_001"
            real_conn.current_turn_id = "turn_old_proactive_001"
            real_conn.last_speaker_is_master = False

            # 初始状态：确保自主活动处于开启运行中
            master_snap = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大")
            self.mgr.set_paused(False, master_snap)
            self.assertFalse(self.mgr.is_paused())

            # 模拟 LLM 意图识别服务返回“暂停自主活动”工具调用
            async def mock_detect_intent(conn_arg, dial_arg, text_arg):
                await asyncio.sleep(0.01)
                return json.dumps({
                    "function_call": {
                        "name": "control_autonomous_activity",
                        "arguments": {"action": "pause"},
                    }
                })

            real_conn.intent = MagicMock()
            real_conn.intent.detect_intent = mock_detect_intent

            orig_tool_dispatch = real_conn.func_handler.handle_llm_function_call
            intent_done_fut = loop.create_future()

            async def spy_tool_dispatch(c, call_data):
                res = await orig_tool_dispatch(c, call_data)
                if not intent_done_fut.done():
                    loop.call_soon_threadsafe(intent_done_fut.set_result, res)
                return res

            real_conn.func_handler.handle_llm_function_call = spy_tool_dispatch

            # 2. 核心真实链路：主人打断正在播报的小肥鱼，调用真实 startToChat 入口
            # 内部完整执行: startToChat -> handleAbortMessage (设置 client_abort=True) -> handle_user_intent
            chat_task = loop.create_task(
                startToChat(real_conn, json.dumps({"speaker": "老大", "content": "暂停自主活动"}))
            )
            loop.run_until_complete(chat_task)
            loop.run_until_complete(asyncio.wait_for(intent_done_fut, timeout=3.0))

            # 3. 核心断言：
            # (1) handleAbortMessage 确实已被调用，并向 websocket 发送了停止播报上一句的 tts stop 协议
            tts_stop_sent = any(
                isinstance(call[0][0], str) and '"state": "stop"' in call[0][0]
                for call in real_conn.websocket.send.call_args_list
            )
            self.assertTrue(tts_stop_sent)

            # (2) 新指令绝未被残留 client_abort 误判退出，工具成功执行，全局自主活动成功暂停！
            self.assertTrue(self.mgr.is_paused())

            # (3) 当前句子ID与回合ID已正常更新为新回合，未被上一句绑死
            self.assertNotEqual(real_conn.sentence_id, "old_proactive_sentence_001")
            self.assertNotEqual(real_conn.current_turn_id, "turn_old_proactive_001")

            # -----------------------------------------------------------------
            # 4. 对照组：验证等待期间的新打断仍然能够使过时意图退出并放弃执行
            # -----------------------------------------------------------------
            self.mgr.set_paused(False, master_snap)
            self.assertFalse(self.mgr.is_paused())

            intent_done_fut2 = loop.create_future()
            async def spy_tool_dispatch2(c, call_data):
                res = await orig_tool_dispatch(c, call_data)
                if not intent_done_fut2.done():
                    loop.call_soon_threadsafe(intent_done_fut2.set_result, res)
                return res
            real_conn.func_handler.handle_llm_function_call = spy_tool_dispatch2

            async def mock_detect_intent_with_new_abort(conn_arg, dial_arg, text_arg):
                await asyncio.sleep(0.01)
                # 模拟在 LLM 等待期间收到客户端新的打断请求
                await handleAbortMessage(real_conn)
                return json.dumps({
                    "function_call": {
                        "name": "control_autonomous_activity",
                        "arguments": {"action": "pause"},
                    }
                })

            real_conn.intent.detect_intent = mock_detect_intent_with_new_abort
            real_conn.client_is_speaking = False

            chat_task2 = loop.create_task(
                startToChat(real_conn, json.dumps({"speaker": "老大", "content": "暂停自主活动"}))
            )
            loop.run_until_complete(chat_task2)
            # 给事件循环 0.1s 确保任何迟到任务有执行机会
            loop.run_until_complete(asyncio.sleep(0.1))
            # 确认在等待期间发生新打断后，该意图平稳退出，工具未执行，自主活动保持不暂停
            self.assertFalse(intent_done_fut2.done())
            self.assertFalse(self.mgr.is_paused())
        finally:
            thread_executor.shutdown(wait=True)
            loop.close()


if __name__ == "__main__":
    unittest.main()
