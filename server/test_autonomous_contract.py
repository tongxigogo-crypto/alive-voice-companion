"""小肥鱼单版升级工单1验收与全负向防御测试套件 (Test Autonomous Contract - Hardened)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单1返修与硬化)

包含测试范围:
1. test_01_initial_state_and_defaults: 初始契约与默认值
2. test_02_kill_switch_and_source_authority: 一键止血开关与来源防越权
3. test_03_voice_profile_atomic_switch_and_restore: 音色原子切换与恢复
4. test_04_manual_override_latch: 主人手动覆盖锁存 (防抢回)
5. test_05_negative_snapshot_immutability: P1 来源快照不可变性与回合ID测试 (属性篡改拦截)
6. test_06_negative_fail_closed_on_corruption: P1 状态文件损坏 Fail-Closed 熔断与现场保护测试
7. test_07_negative_voice_whitelist_deep_copy: P1 音色白名单浅拷贝污染防御测试
8. test_08_negative_pause_blocks_all_autonomous_writes: P1 暂停态全面阻断自主写操作与额度消耗测试
9. test_09_negative_todo_state_machine_transitions: P2 事项状态机合法跃迁、规格对齐与迁移测试
10. test_10_negative_topic_id_uniqueness_under_pruning: P2 谈资池同秒并发与裁剪后 ID 绝对唯一性测试
11. test_11_negative_user_fact_separation: P2 用户事实严格分流与私有库拒绝写入测试
12. test_12_negative_long_term_memory_full_leak_prevention: P1 长期记忆全出口封堵与独立过滤网关测试
13. test_13_negative_unplayed_proactive_rollback: P2 真实主动开口生命周期：握手失败、入队失败与异步合成失败验证
14. test_14_negative_write_failure_preserves_original: P1 持久化失败事务性回退测试 (拒绝幽灵操作与内存污染)
15. test_15_negative_topic_ttl_expiration: P2 谈资 TTL 过期验证
16. test_16_negative_reset_corrupted_state_rejected_when_healthy: 契约：健康状态下拒绝调用重置以防误清空数据
17. test_17_negative_topic_state_machine_transitions: 契约：谈资五状态合法跃迁与终态反跳拦截测试
18. test_18_negative_empty_json_or_incomplete_state_fails_closed: P1 状态文件内容为 {} 或缺失关键权限时严格熔断防重新放权
19. test_19_negative_concurrency_race_condition_defense: P1 并发临界区原子检查 (同一锁内完成校验与提交)
20. test_20_round_context_and_snapshot_inheritance: P1 回合ID与来源快照不可变继承与传递测试
"""

import asyncio
import copy
import json
import os
import queue
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from core.utils.autonomous_state import (
    AutonomousStateManager,
    DEFAULT_PERMISSIONS,
    DEFAULT_VOICE,
    ALLOWED_VOICE_POOL,
    ExecutionSource,
    NoteCategory,
    SourceSnapshot,
    TodoStatus,
    TopicStatus,
)
from core.utils.dialogue import Dialogue, Message
from core.utils.memory_obsidian import record_dialogue_event


class TestAutonomousContractHardened(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="xfy-test-state-")
        self.mgr = AutonomousStateManager(state_dir=self.test_dir)
        self.master_source = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大", turn_id="turn_m1")
        self.bystander_source = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="朋友A", turn_id="turn_b1")
        self.auto_source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS, session_id="cron_task", turn_id="turn_a1")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # -------------------------------------------------------------
    # 基础正向测试
    # -------------------------------------------------------------

    def test_01_initial_state_and_defaults(self):
        """测试初始状态与契约默认值"""
        self.assertFalse(self.mgr.is_paused())
        perms = self.mgr.get_all_permissions()
        for k in DEFAULT_PERMISSIONS:
            self.assertTrue(perms.get(k))

        vp = self.mgr.get_voice_profile()
        self.assertEqual(vp["current"], DEFAULT_VOICE)
        self.assertIsNone(vp["previous"])
        self.assertEqual(vp["default"], DEFAULT_VOICE)
        self.assertTrue(os.path.exists(self.mgr.state_file))

    def test_02_kill_switch_and_source_authority(self):
        """测试一键止血开关与来源防越权"""
        # 旁人尝试暂停：必须拒绝
        self.assertFalse(self.mgr.set_paused(True, self.bystander_source))
        self.assertFalse(self.mgr.is_paused())

        # 主人暂停：成功生效
        self.assertTrue(self.mgr.set_paused(True, self.master_source))
        self.assertTrue(self.mgr.is_paused())

        # 暂停状态下，所有权限校验强制返回 False
        self.assertFalse(self.mgr.check_permission("P1_speaking_style"))
        self.assertFalse(self.mgr.check_permission("P5_explore_public"))

        # 主人恢复
        self.mgr.set_paused(False, self.master_source)
        self.assertFalse(self.mgr.is_paused())
        self.assertTrue(self.mgr.check_permission("P1_speaking_style"))

    def test_03_voice_profile_atomic_switch_and_restore(self):
        """测试音色切换、恢复上一设置与恢复默认"""
        alt_voice = "zh_male_m191_uranus_bigtts"
        invalid_voice = "zh_fake_voice_unauthorized"

        # 尝试切换非法音色：必须被拒绝
        self.assertFalse(self.mgr.set_voice(invalid_voice, self.master_source))
        self.assertEqual(self.mgr.get_voice_profile()["current"], DEFAULT_VOICE)

        # 正常切换为备选音色
        self.assertTrue(self.mgr.set_voice(alt_voice, self.master_source))
        vp = self.mgr.get_voice_profile()
        self.assertEqual(vp["current"], alt_voice)
        self.assertEqual(vp["previous"], DEFAULT_VOICE)

        # 恢复上一设置
        restored = self.mgr.restore_previous_voice(self.master_source)
        self.assertEqual(restored, DEFAULT_VOICE)
        vp = self.mgr.get_voice_profile()
        self.assertEqual(vp["current"], DEFAULT_VOICE)
        self.assertEqual(vp["previous"], alt_voice)

        # 再次切换并测试恢复默认
        self.mgr.set_voice(alt_voice, self.master_source)
        def_restored = self.mgr.restore_default_voice(self.master_source)
        self.assertEqual(def_restored, DEFAULT_VOICE)
        self.assertEqual(self.mgr.get_voice_profile()["current"], DEFAULT_VOICE)

    def test_04_manual_override_latch(self):
        """测试主人手动覆盖锁存 (防自动抢回)"""
        # 旁人尝试修改手动覆盖：拒绝
        self.assertFalse(self.mgr.set_manual_override("speaker_volume", True, self.bystander_source))
        self.assertFalse(self.mgr.is_manual_override("speaker_volume"))

        # 主人手动调节音量后建立锁存
        self.assertTrue(self.mgr.set_manual_override("speaker_volume", True, self.master_source))
        self.assertTrue(self.mgr.is_manual_override("speaker_volume"))

        # 明确解除锁存
        self.assertTrue(self.mgr.set_manual_override("speaker_volume", False, self.master_source))
        self.assertFalse(self.mgr.is_manual_override("speaker_volume"))

    # -------------------------------------------------------------
    # P1/P2 负向与防御专项测试
    # -------------------------------------------------------------

    def test_05_negative_snapshot_immutability(self):
        """[P1] 来源快照必须绝对不可变，禁止任何调用方篡改 source、turn_id 或伪造 is_master"""
        snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="旁人张三", turn_id="turn_abc")
        self.assertFalse(snap.is_master)
        self.assertEqual(snap.turn_id, "turn_abc")

        # 尝试原地篡改 source 属性：必须抛出 AttributeError
        with self.assertRaises(AttributeError):
            snap._source = ExecutionSource.MASTER

        with self.assertRaises(AttributeError):
            snap.source = ExecutionSource.MASTER

        # 尝试设置 is_master 属性：必须抛出 AttributeError
        with self.assertRaises(AttributeError):
            snap.is_master = True

        # 尝试篡改 turn_id 属性：必须抛出 AttributeError
        with self.assertRaises(AttributeError):
            snap.turn_id = "turn_hacked"

        # 尝试删除属性：必须抛出 AttributeError
        with self.assertRaises(AttributeError):
            del snap._source

        # 检查内部 metadata 深拷贝防外部原地篡改
        meta = {"role": "guest"}
        snap2 = SourceSnapshot(source=ExecutionSource.BYSTANDER, metadata=meta)
        meta["role"] = "admin"
        self.assertEqual(snap2.metadata["role"], "guest")

    def test_06_negative_fail_closed_on_corruption(self):
        """[P1] 状态文件语法损坏时严格遵循 Fail-Closed 防御：保留原件与备份，全面暂停并收回所有权限"""
        self.mgr.set_paused(False, self.master_source)
        self.mgr.add_todo("重要事项1", self.master_source)
        self.assertTrue(self.mgr.check_permission("P5_explore_public"))

        # 模拟写入故障截断
        with open(self.mgr.state_file, "w", encoding="utf-8") as f:
            f.write('{"is_paused": false, "permissions": {"P5_explore_public": true}, "todos": [{"id": 1, "title": "trunc')

        mgr_corrupt = AutonomousStateManager(state_dir=self.test_dir)

        self.assertTrue(mgr_corrupt.is_corrupted())
        self.assertTrue(mgr_corrupt.is_paused())
        self.assertFalse(mgr_corrupt.check_permission("P5_explore_public"))
        self.assertFalse(mgr_corrupt.check_permission("P1_speaking_style"))
        self.assertIsNone(mgr_corrupt.add_todo("自主事项", self.auto_source))
        self.assertFalse(mgr_corrupt.set_voice("zh_male_m191_uranus_bigtts", self.auto_source))

        bak_files = [f for f in os.listdir(self.test_dir) if "autonomous_state.json.corrupted." in f]
        self.assertGreaterEqual(len(bak_files), 1)

        self.assertTrue(mgr_corrupt.reset_corrupted_state(self.master_source))
        self.assertFalse(mgr_corrupt.is_corrupted())
        self.assertFalse(mgr_corrupt.is_paused())

    def test_07_negative_voice_whitelist_deep_copy(self):
        """[P1] 读取接口必须返回深拷贝，外部修改返回字典绝不能污染执行端白名单"""
        vp = self.mgr.get_voice_profile()
        self.assertIn("zh_female_xiaohe_uranus_bigtts", vp["allowed_pool"])

        vp["allowed_pool"].append("malicious_hacked_voice")
        vp["allowed_pool"].clear()

        vp2 = self.mgr.get_voice_profile()
        self.assertEqual(tuple(vp2["allowed_pool"]), ALLOWED_VOICE_POOL)
        self.assertNotIn("malicious_hacked_voice", vp2["allowed_pool"])
        self.assertFalse(self.mgr.set_voice("malicious_hacked_voice", self.master_source))

    def test_08_negative_pause_blocks_all_autonomous_writes(self):
        """[P1] 暂停状态下，所有自主来源的写操作、音色切换、事项添加与额度消耗必须全面阻断"""
        self.mgr.set_paused(True, self.master_source)
        self.assertTrue(self.mgr.is_paused())

        self.assertIsNone(self.mgr.restore_default_voice(self.auto_source))
        self.assertIsNone(self.mgr.restore_previous_voice(self.auto_source))
        self.assertFalse(self.mgr.set_voice("zh_male_m191_uranus_bigtts", self.auto_source))
        self.assertIsNone(self.mgr.add_todo("自主偷跑事项", self.auto_source))
        self.assertIsNone(self.mgr.add_topic("偷跑谈资", "https://example.com/test", "摘要", self.auto_source))
        self.assertIsNone(self.mgr.add_note(NoteCategory.AGENT_OBSERVATION, "偷跑观察", self.auto_source))
        self.assertFalse(self.mgr.start_exploration_round(self.auto_source))
        self.assertFalse(self.mgr.consume_exploration_quota(is_search=True, source=self.auto_source))
        self.assertFalse(self.mgr.consume_exploration_quota(is_read=True, source=self.auto_source))

        self.assertIsNotNone(self.mgr.add_todo("主人紧急事项", self.master_source))
        self.assertEqual(len(self.mgr.list_todos()), 1)

    def test_09_negative_todo_state_machine_transitions(self):
        """[P2] 事项状态转移必须校验合法性，终态(completed/cancelled)禁止逆向反跳，对齐规格 running 与旧值迁移"""
        todo_id = self.mgr.add_todo("测试事项状态转移", self.master_source)
        self.assertIsNotNone(todo_id)

        # 规格标准值 running
        self.assertTrue(self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.RUNNING))
        t = self.mgr.list_todos(status=TodoStatus.RUNNING)[0]
        self.assertEqual(t["status"], "running")

        # 别名 in_progress 兼容支持
        self.assertTrue(self.mgr.update_todo(todo_id, self.master_source, status="in_progress"))
        t2 = self.mgr.list_todos(status=TodoStatus.RUNNING)[0]
        self.assertEqual(t2["status"], "running")

        # 延期
        self.assertTrue(self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.POSTPONED))
        t3 = self.mgr.list_todos(status=TodoStatus.POSTPONED)[0]
        self.assertEqual(t3["status"], "deferred")

        # 重新回到 running
        self.assertTrue(self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.RUNNING))

        # 非法状态字符串
        with self.assertRaises(ValueError):
            self.mgr.update_todo(todo_id, self.master_source, status="not_a_real_status")

        # 流转至终态 COMPLETED
        self.assertTrue(self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.COMPLETED))

        # 终态禁止反跳
        with self.assertRaises(ValueError):
            self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.RUNNING)
        with self.assertRaises(ValueError):
            self.mgr.update_todo(todo_id, self.master_source, status=TodoStatus.PENDING)

    def test_10_negative_topic_id_uniqueness_under_pruning(self):
        """[P2] 谈资达到 100 条修剪上限后，同一秒批量添加必须保证 ID 绝对全局唯一，无任何碰撞"""
        added_ids = []
        for i in range(120):
            tid = self.mgr.add_topic(
                title=f"高频谈资 {i}",
                url=f"https://example.com/unique_article_{i}",
                summary=f"内容摘要 {i}",
                source=self.auto_source,
            )
            self.assertIsNotNone(tid)
            added_ids.append(tid)

        current_topics = self.mgr.list_topics(include_expired=True)
        self.assertEqual(len(current_topics), 100)
        retained_ids = [t["id"] for t in current_topics]
        self.assertEqual(len(set(retained_ids)), 100)
        self.assertEqual(len(set(added_ids)), 120)

    def test_11_negative_user_fact_separation(self):
        """[P2] 用户事实走现有记忆机制，私有状态库严禁建立或写入 user_facts"""
        with self.assertRaises(ValueError) as ctx:
            self.mgr.add_note("user_fact", "老大喜欢吃香蕉", self.master_source)
        self.assertIn("用户事实由现有记忆库管理", str(ctx.exception))

        nid1 = self.mgr.add_note(NoteCategory.AGENT_OBSERVATION, "推测老大今天心情轻快", self.auto_source)
        nid2 = self.mgr.add_note(NoteCategory.AGENT_TODO, "思考下轮动作", self.auto_source)
        self.assertIsNotNone(nid1)
        self.assertIsNotNone(nid2)

        notes_dict = self.mgr.list_notes()
        for note in notes_dict:
            self.assertNotEqual(note.get("category"), "user_fact")

    def test_12_negative_long_term_memory_full_leak_prevention(self):
        """[P1] 长期记忆出口全面封堵：使用明确初始化对象分别验证各个独立过滤入口，杜绝 Mock 假阳性"""
        class DummyConn:
            def __init__(self):
                self.session_id = "test_mem_sess_12"
                self.sentence_id = "sent_123"
                self.is_proactive_speaking = False
                self.is_autonomous_task = False
                self.proactive_sentence_ids = set()
                self.turn_user_meta = {}
                self.dialogue = Dialogue()
                self.tts = MagicMock()
                self.tts._sentence_text_map = {}
                self.config = {}

        # 门禁 1: is_proactive_speaking=True 必须被拦截
        c1 = DummyConn()
        c1.is_proactive_speaking = True
        self.assertFalse(record_dialogue_event(c1))

        # 门禁 2: is_autonomous_task=True 必须被拦截 (即使 is_proactive_speaking 为 False)
        c2 = DummyConn()
        c2.is_proactive_speaking = False
        c2.is_autonomous_task = True
        self.assertFalse(record_dialogue_event(c2))

        # 门禁 3: proactive_sentence_ids 包含该句ID必须被拦截 (即使两个布尔标志全为 False)
        c3 = DummyConn()
        c3.is_proactive_speaking = False
        c3.is_autonomous_task = False
        c3.proactive_sentence_ids = {"sent_123"}
        self.assertFalse(record_dialogue_event(c3))

        # 门禁 4: turn_user_meta 中标记 is_proactive=True 必须被拦截
        c4 = DummyConn()
        c4.is_proactive_speaking = False
        c4.is_autonomous_task = False
        c4.turn_user_meta = {"sent_123": {"is_proactive": True}}
        self.assertFalse(record_dialogue_event(c4))

        # 门禁 5: turn_user_meta 中标记 source='autonomous' 必须被拦截
        c5 = DummyConn()
        c5.is_proactive_speaking = False
        c5.is_autonomous_task = False
        c5.turn_user_meta = {"sent_123": {"source": "autonomous"}}
        self.assertFalse(record_dialogue_event(c5))

        # 门禁 6: dialogue 消息对象本身带有 is_proactive=True 或 source='autonomous'
        c6 = DummyConn()
        c6.is_proactive_speaking = False
        c6.is_autonomous_task = False
        c6.dialogue.put(Message(role="assistant", content="偷跑内容", uniq_id="sent_123", is_proactive=True))
        self.assertFalse(record_dialogue_event(c6))

        # 门禁 7: dialogue.get_memory_messages 彻底排除主动发言与自主来源
        d = Dialogue()
        d.put(Message(role="user", content="老大正常发言", source="master"))
        d.put(Message(role="assistant", content="自主主动搭话", source="autonomous", is_proactive=True))
        mem_msgs = d.get_memory_messages()
        self.assertEqual(len(mem_msgs), 1)
        self.assertEqual(mem_msgs[0].content, "老大正常发言")

        # 门禁 8: 正向验证 - 正常的主人对话必须成功推入记录队列 (正向非假阳性验证)
        c7 = DummyConn()
        c7.session_id = "test_mem_sess_ok"
        c7.sentence_id = "sent_ok_777"
        c7.is_proactive_speaking = False
        c7.is_autonomous_task = False
        c7.last_user_text = "老大问今天几号"
        c7.current_speaker = "老大"
        c7.turn_user_meta = {"sent_ok_777": {"user_text": "老大问今天几号", "speaker": "老大", "source": "master"}}
        c7.dialogue.put(Message(role="user", content="老大问今天几号", source="master"))
        c7.dialogue.put(Message(role="assistant", content="今天是2026年11月7日", uniq_id="sent_ok_777", source="master"))
        c7.tts.get_tts_text = MagicMock(return_value="今天是2026年11月7日")
        self.assertTrue(record_dialogue_event(c7))

    def test_13_negative_unplayed_proactive_rollback(self):
        """[P2] 真实主动开口生命周期验证：注入握手失败、入队失败与异步后台合成失败，检查真实历史状态"""
        async def _run_test():
            from core.connection import ConnectionHandler

            class FakeLLM:
                model_name = "test_model"
                class client:
                    class chat:
                        class completions:
                            @staticmethod
                            def create(**kwargs):
                                mock_res = MagicMock()
                                mock_res.choices = [MagicMock()]
                                mock_res.choices[0].message.content = "[T:轻快] 老大累了就歇会儿吧"
                                return mock_res

            conn = ConnectionHandler(
                config={"prompt": "你叫小肥鱼", "exit_commands": []},
                _vad=MagicMock(),
                _asr=MagicMock(),
                _llm=FakeLLM(),
                _memory=MagicMock(),
                _intent=MagicMock(),
            )
            conn.websocket = AsyncMock()
            conn.dialogue = Dialogue()
            conn.tts = MagicMock()
            conn.tts.tts_text_queue = queue.Queue()
            conn.tts.store_tts_text = MagicMock()
            conn.tts.tts_one_sentence = MagicMock()

            # -------------------------------------------------------------
            # 子场景 1: 协议握手失败 (send_tts_message 抛异常)
            # -------------------------------------------------------------
            with patch("core.handle.sendAudioHandle.send_tts_message", side_effect=ConnectionResetError("模拟握手阶段网络断开")):
                with self.assertRaises(ConnectionResetError):
                    await conn.proactive_speak()

            # 验证握手失败：状态标记为 aborted，会话历史为 0 条
            self.assertEqual(conn.get_proactive_status(conn.sentence_id), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # -------------------------------------------------------------
            # 子场景 2: TTS 文本分句入队失败 (tts_one_sentence 抛异常)
            # -------------------------------------------------------------
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                conn.tts.tts_one_sentence.side_effect = RuntimeError("模拟TTS队列满或入队失败")
                with self.assertRaises(RuntimeError):
                    await conn.proactive_speak()

            # 验证入队失败：状态标记为 aborted，会话历史为 0 条
            self.assertEqual(conn.get_proactive_status(conn.sentence_id), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # -------------------------------------------------------------
            # 子场景 3: 异步后台合成报错 (入队成功但后台合成抛错通知 on_tts_failure)
            # -------------------------------------------------------------
            conn.tts.tts_one_sentence.side_effect = None
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            cur_sid = conn.sentence_id
            # 刚完成入队时，必须处于 pending (待发送) 状态，会话历史仍为 0 条！
            self.assertEqual(conn.get_proactive_status(cur_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 模拟后台 TTS 线程合成报错触发 on_tts_failure
            conn.on_tts_failure(cur_sid, RuntimeError("模拟后台TTS接口超时"))
            # 验证后台失败：状态转为 aborted，会话历史依旧为 0 条
            self.assertEqual(conn.get_proactive_status(cur_sid), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)
            self.assertFalse(conn.is_proactive_speaking)

            # -------------------------------------------------------------
            # 子场景 4: 后台合成 0 音频帧并到达收尾 (SentenceType.LAST with empty audios)
            # -------------------------------------------------------------
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            zero_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(zero_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 模拟底层网络收到 LAST 收尾包，但整个过程没有任何音频帧发出（执行真实 sendAudio 路径）
            from core.handle.sendAudioHandle import sendAudioMessage, SentenceType
            await sendAudioMessage(conn, SentenceType.LAST, [], None, zero_sid)

            # 验证 0 音频帧收尾：状态自动转为 aborted，dialogue 依然为 0 条！
            self.assertEqual(conn.get_proactive_status(zero_sid), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)
            self.assertFalse(conn.is_proactive_speaking)

            # -------------------------------------------------------------
            # 子场景 5: 真实发送音频帧 (首帧经底层网络真正发出后才正式登记进 dialogue 供追问)
            # -------------------------------------------------------------
            conn.websocket.send.reset_mock()
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            success_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(success_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 调用真实 sendAudio 路径发送首帧音频
            await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_frame_1"], "老大累了就歇会儿吧", success_sid)

            # 验证底层 websocket 真实收到了该音频包
            conn.websocket.send.assert_awaited_with(b"opus_frame_1")
            # 验证成功发出音频后：状态晋级为 sent，dialogue 正式收录该句
            self.assertEqual(conn.get_proactive_status(success_sid), "sent")
            self.assertEqual(len(conn.dialogue.dialogue), 1)
            msg = conn.dialogue.dialogue[0]
            self.assertEqual(msg.role, "assistant")
            self.assertEqual(msg.content, "老大累了就歇会儿吧")
            self.assertEqual(msg.uniq_id, success_sid)
            self.assertTrue(msg.is_proactive)
            self.assertEqual(msg.source, "autonomous")

            # -------------------------------------------------------------
            # 子场景 6: 打断后零发送不得登记历史 (发送前已打断)
            # -------------------------------------------------------------
            conn.dialogue.dialogue.clear()
            conn.websocket.send.reset_mock()
            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            abort_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(abort_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 模拟在音频帧发送前已收到打断信号
            conn.client_abort = True

            # 尝试调用真实发送路径发送音频
            await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_frame_abort"], "老大累了就歇会儿吧", abort_sid)

            # 验证实际网络音频发送为 0 次
            audio_sends = [call.args[0] for call in conn.websocket.send.call_args_list if isinstance(call.args[0], bytes)]
            self.assertEqual(len(audio_sends), 0)

            # 验证状态未晋级为 sent（已中止），且历史消息严格为 0 条
            self.assertNotEqual(conn.get_proactive_status(abort_sid), "sent")
            self.assertEqual(conn.get_proactive_status(abort_sid), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # -------------------------------------------------------------
            # 子场景 7: 流控入队不算送达，实际首帧发送后才登记
            # -------------------------------------------------------------
            conn.dialogue.dialogue.clear()
            conn.websocket.send.reset_mock()
            conn.client_abort = False
            # 开启自定义流控延迟模式（无预缓冲，所有音频必须入队）
            conn.config["tts_audio_send_delay"] = 50

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            queue_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(queue_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 发送音频，此时音频仅进入流控队列
            await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_frame_queue"], "老大累了就歇会儿吧", queue_sid)

            # 验证：音频仅进入流控队列，尚未实际网络发送
            audio_sends = [call.args[0] for call in conn.websocket.send.call_args_list if isinstance(call.args[0], bytes)]
            self.assertEqual(len(audio_sends), 0)
            # 此时状态依然为 pending，会话历史依然为 0 条！
            self.assertEqual(conn.get_proactive_status(queue_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 等待后台流控发送任务发出首帧
            await asyncio.wait_for(conn.audio_rate_controller.queue_empty_event.wait(), timeout=1.0)
            # 验证此时已实际网络发送
            audio_sends = [call.args[0] for call in conn.websocket.send.call_args_list if isinstance(call.args[0], bytes)]
            self.assertEqual(len(audio_sends), 1)
            # 实际首帧发送后才登记 sent 与进入会话历史
            self.assertEqual(conn.get_proactive_status(queue_sid), "sent")
            self.assertEqual(len(conn.dialogue.dialogue), 1)

            # -------------------------------------------------------------
            # 子场景 8: 网络发送失败正确中止
            # -------------------------------------------------------------
            conn.config["tts_audio_send_delay"] = 0
            if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
                conn.audio_rate_controller.reset()
            conn.dialogue.dialogue.clear()
            conn.client_abort = False

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            netfail_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(netfail_sid), "pending")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # 注入网络发送底层抛错
            conn.websocket.send = AsyncMock(side_effect=ConnectionResetError("模拟网络异常中断"))

            # 调用真实发送路径，底层抛出网络异常
            with self.assertRaises(ConnectionResetError):
                await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_frame_fail"], "老大累了就歇会儿吧", netfail_sid)

            # 验证网络失败后状态正确中止 (aborted)，且历史消息严格为 0 条
            self.assertEqual(conn.get_proactive_status(netfail_sid), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)

            # -------------------------------------------------------------
            # 子场景 9: 旧句迟到失败不影响新回合
            # -------------------------------------------------------------
            conn.websocket = AsyncMock()
            conn.dialogue.dialogue.clear()
            conn.client_abort = False

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            old_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(old_sid), "pending")

            # 此时用户开口，开启新的用户交互回合
            new_user_sid = "sid_new_user_turn_123"
            conn.sentence_id = new_user_sid
            conn.client_is_speaking = True
            conn.is_proactive_speaking = False

            # 旧句收到迟到的 TTS 失败回调
            conn.on_tts_failure(old_sid, RuntimeError("旧主动句迟到的TTS合成失败"))

            # 验证：旧句更新自己的状态为 aborted，清理自己的历史
            self.assertEqual(conn.get_proactive_status(old_sid), "aborted")
            self.assertEqual(len([m for m in conn.dialogue.dialogue if getattr(m, "uniq_id", None) == old_sid]), 0)

            # 关键验证：新回合的说话状态与 sentence_id 绝不受影响！
            self.assertTrue(conn.client_is_speaking, "新回合的 client_is_speaking 绝不能被旧句迟到失败清除！")
            self.assertEqual(conn.sentence_id, new_user_sid, "新回合的 sentence_id 绝不能被旧句改变！")

            # -------------------------------------------------------------
            # 子场景 10: 流控队列中积压旧句音频，新回合开启后出队被精准拦截丢弃
            # -------------------------------------------------------------
            conn.config["tts_audio_send_delay"] = 100
            if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
                conn.audio_rate_controller.reset()
            conn.dialogue.dialogue.clear()
            conn.websocket.send.reset_mock()
            conn.client_abort = False

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            old_queued_sid = conn.sentence_id
            self.assertEqual(conn.get_proactive_status(old_queued_sid), "pending")

            # 将音频加入流控队列（尚未实际网络发送）
            await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_stale_1"], "这是旧主动句", old_queued_sid)
            self.assertEqual(conn.get_proactive_status(old_queued_sid), "pending")

            # 此时用户介入，切入新回合
            intervening_turn_sid = "sid_user_turn_intervene_456"
            conn.sentence_id = intervening_turn_sid
            conn.client_is_speaking = True
            conn.is_proactive_speaking = False

            # 等待流控队列后台任务尝试发送
            await asyncio.wait_for(conn.audio_rate_controller.queue_empty_event.wait(), timeout=1.0)

            # 验证：后台发送循环识别到 sentence_id 已变，直接拦截丢弃，绝不发往网络！
            audio_sends = [call.args[0] for call in conn.websocket.send.call_args_list if isinstance(call.args[0], bytes)]
            self.assertEqual(len(audio_sends), 0)
            # 旧句状态收敛为 aborted，绝不污染新回合 dialogue
            self.assertEqual(conn.get_proactive_status(old_queued_sid), "aborted")
            self.assertEqual(len(conn.dialogue.dialogue), 0)
            self.assertTrue(conn.client_is_speaking, "新回合 client_is_speaking 完好保留")

            # -------------------------------------------------------------
            # 子场景 11: 首帧发送成功已登记 sent 之后，后续遇异常/打断不撤销已写入的历史
            # -------------------------------------------------------------
            conn.config["tts_audio_send_delay"] = 0
            if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
                conn.audio_rate_controller.reset()
            conn.dialogue.dialogue.clear()
            conn.websocket.send.reset_mock()
            conn.client_abort = False

            with patch("core.handle.sendAudioHandle.send_tts_message", new_callable=AsyncMock):
                await conn.proactive_speak()

            committed_sid = conn.sentence_id
            # 发送首帧，实际网络发送成功
            await sendAudioMessage(conn, SentenceType.FIRST, [b"opus_frame_committed"], "老大累了就歇会儿吧", committed_sid)
            self.assertEqual(conn.get_proactive_status(committed_sid), "sent")
            self.assertEqual(len(conn.dialogue.dialogue), 1)

            # 模拟后续网络异常或迟到打断回调
            conn.set_proactive_status(committed_sid, "aborted")
            # 终态保护：状态与 dialogue 历史绝对不被撤回！
            self.assertEqual(conn.get_proactive_status(committed_sid), "sent")
        # 固定时钟为 18:00，避免在安静时段 运行测试时提前返回跳过目标场景
        fake_time_struct = time.struct_time((2026, 11, 8, 18, 0, 0, 6, 312, 0))
        with patch("time.localtime", return_value=fake_time_struct):
            asyncio.run(_run_test())

    def test_14_negative_write_failure_preserves_original(self):
        """[P1] 持久化失败事务性回退测试：验证 os.replace 与 json.dump 失败时内存不被污染，下一次保存绝不带入幽灵数据"""
        # 1. 先保存一条初始正常事项
        self.mgr.add_todo("初始正常事项", self.master_source)
        with open(self.mgr.state_file, "r", encoding="utf-8") as f:
            original_content = f.read()

        # 2. 模拟 os.replace 失败
        with patch("os.replace", side_effect=OSError("模拟磁盘空间已满或原子替换中断")):
            with self.assertRaises(OSError):
                self.mgr.add_todo("幽灵事项_os_replace_fail", self.master_source)

        # 核心检查点 1：失败发生后，内存状态绝对未被修改，不含失败操作！
        mem_todos_after_fail = self.mgr.list_todos()
        self.assertEqual(len(mem_todos_after_fail), 1)
        self.assertEqual(mem_todos_after_fail[0]["title"], "初始正常事项")

        # 核心检查点 2：磁盘文件绝对完好无损
        with open(self.mgr.state_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), original_content)

        # 3. 之后进行一次正常保存
        self.mgr.add_todo("后续正常事项", self.master_source)

        # 核心检查点 3：内存与磁盘文件仅包含两次成功操作，绝对不带入失败的幽灵事项！
        mem_todos_final = self.mgr.list_todos()
        self.assertEqual(len(mem_todos_final), 2)
        titles = [t["title"] for t in mem_todos_final]
        self.assertEqual(titles, ["初始正常事项", "后续正常事项"])
        self.assertNotIn("幽灵事项_os_replace_fail", titles)

        with open(self.mgr.state_file, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
        disk_titles = [t["title"] for t in disk_data["todos"]]
        self.assertEqual(disk_titles, ["初始正常事项", "后续正常事项"])
        self.assertNotIn("幽灵事项_os_replace_fail", disk_titles)

        # 4. 模拟 json.dump 异常，同样验证内存与磁盘一致性
        with patch("json.dump", side_effect=IOError("模拟格式化序列化中断")):
            with self.assertRaises(IOError):
                self.mgr.add_todo("幽灵事项_dump_fail", self.master_source)

        self.assertEqual(len(self.mgr.list_todos()), 2)
        self.assertNotIn("幽灵事项_dump_fail", [t["title"] for t in self.mgr.list_todos()])

    def test_15_negative_topic_ttl_expiration(self):
        """[P2] 谈资 TTL 过期验证：推进时间后候选自动转为 EXPIRED，默认不返回"""
        tid = self.mgr.add_topic(
            title="将被时间淘汰的谈资",
            url="https://example.com/expired_news",
            summary="测试内容",
            source=self.auto_source,
            ttl_days=7,
        )
        self.assertIsNotNone(tid)

        with self.mgr._lock:
            draft = copy.deepcopy(self.mgr._data)
            for item in draft["topics"]:
                if item["id"] == tid:
                    item["expires_at"] = "2020-01-01T00:00:00"
            self.mgr._commit_data_locked(draft)

        active_topics = self.mgr.list_topics(include_expired=False)
        self.assertEqual(len(active_topics), 0)

        all_topics = self.mgr.list_topics(include_expired=True)
        self.assertEqual(len(all_topics), 1)
        self.assertEqual(all_topics[0]["status"], TopicStatus.EXPIRED.value)

    def test_16_negative_reset_corrupted_state_rejected_when_healthy(self):
        """[契约收尾] 健康状态下 reset_corrupted_state 必须拒绝调用，防止误清空数据与权限"""
        self.mgr.add_todo("重要生产待办", self.master_source)
        self.assertFalse(self.mgr.is_corrupted())

        # 在健康状态下尝试调用 reset_corrupted_state：必须返回 False
        res = self.mgr.reset_corrupted_state(self.master_source)
        self.assertFalse(res)

        # 验证事项未被清空
        self.assertEqual(len(self.mgr.list_todos()), 1)
        self.assertEqual(self.mgr.list_todos()[0]["title"], "重要生产待办")

    def test_17_negative_topic_state_machine_transitions(self):
        """[契约收尾] update_topic_status 必须校验状态机合法性，拒绝非法字符串与终态逆向跃迁"""
        tid = self.mgr.add_topic("状态机谈资", "https://example.com/topic_sm", "摘要", self.auto_source)
        self.assertIsNotNone(tid)

        # 1. 尝试传入非法状态字符串 -> 必须抛出 ValueError
        with self.assertRaises(ValueError):
            self.mgr.update_topic_status(tid, "invalid_topic_status", self.auto_source)

        # 2. 合法跃迁: candidate -> deferred
        self.assertTrue(self.mgr.update_topic_status(tid, TopicStatus.DEFERRED, self.auto_source))

        # 3. 合法跃迁: deferred -> shared (进入终态)
        self.assertTrue(self.mgr.update_topic_status(tid, TopicStatus.SHARED, self.auto_source, feedback="老大觉得不错"))
        t = self.mgr.list_topics()[0]
        self.assertEqual(t["status"], "shared")
        self.assertEqual(t["feedback"], "老大觉得不错")

        # 4. 终态逆向跃迁拦截: shared -> candidate 或 deferred -> 必须抛出 ValueError
        with self.assertRaises(ValueError):
            self.mgr.update_topic_status(tid, TopicStatus.CANDIDATE, self.auto_source)
        with self.assertRaises(ValueError):
            self.mgr.update_topic_status(tid, TopicStatus.DEFERRED, self.auto_source)

    def test_18_negative_empty_json_or_incomplete_state_fails_closed(self):
        """[P1] 将已有状态文件改为合法 JSON {} 或缺失关键权限时，严格触发 Fail-Closed，绝不自动放权，且防备份刷盘与常规写拒绝"""
        # 1. 破坏为合法空 JSON {}
        with open(self.mgr.state_file, "w", encoding="utf-8") as f:
            f.write("{}")

        mgr_empty = AutonomousStateManager(state_dir=self.test_dir)
        # 必须识别为损坏并 Fail-Closed
        self.assertTrue(mgr_empty.is_corrupted())
        self.assertTrue(mgr_empty.is_paused())
        self.assertFalse(mgr_empty.check_permission("P5_explore_public"))
        self.assertFalse(mgr_empty.check_permission("P1_speaking_style"))

        # 损坏熔断态下，任何常规写操作均应被拒绝 (Fail-Closed)
        self.assertIsNone(mgr_empty.add_todo("损坏时尝试写入", self.master_source))
        self.assertFalse(mgr_empty.set_voice("zh_male_m191_uranus_bigtts", self.master_source))
        self.assertFalse(mgr_empty.set_paused(False, self.master_source))

        # 防刷爆磁盘检验：多次读取查询，不得产生重复的 .corrupted.* 备份文件
        bak_before = [f for f in os.listdir(self.test_dir) if "corrupted" in f]
        for _ in range(5):
            mgr_empty.is_paused()
            mgr_empty.check_permission("P1_speaking_style")
        bak_after = [f for f in os.listdir(self.test_dir) if "corrupted" in f]
        self.assertEqual(len(bak_before), len(bak_after))
        self.assertEqual(len(bak_after), 1)

        # 2. 状态结构存在但 permissions 为空字典 {} (不完整状态)
        incomplete_state = {
            "version": "1.1",
            "is_paused": False,
            "permissions": {},  # 缺失所有权限定义
            "voice_profile": {"current": DEFAULT_VOICE, "allowed_pool": list(ALLOWED_VOICE_POOL)},
            "todos": [],
            "topics": [],
            "notes": {"agent_observations": [], "agent_todos": []},
        }
        with open(self.mgr.state_file, "w", encoding="utf-8") as f:
            json.dump(incomplete_state, f)

        mgr_incomplete = AutonomousStateManager(state_dir=self.test_dir)
        # 缺失的已有权限绝对不得自动补全为 True 放权！
        self.assertFalse(mgr_incomplete.check_permission("P5_explore_public"))
        self.assertFalse(mgr_incomplete.check_permission("P1_speaking_style"))

    def test_19_negative_concurrency_race_condition_defense(self):
        """[P1] 并发临界区防御：音色与自主操作在同一锁内完成校验与提交，主人暂停插队绝对无法被穿透"""
        mgr = self.mgr
        mgr.set_paused(False, self.master_source)
        mgr.set_voice(DEFAULT_VOICE, self.master_source)

        # 启动多线程竞争：线程1尝试以自主身份高频切换音色，线程2突然开启主人暂停
        stop_flag = threading.Event()
        autonomous_modified_after_pause = False

        def _autonomous_worker():
            nonlocal autonomous_modified_after_pause
            alt = "zh_male_m191_uranus_bigtts"
            while not stop_flag.is_set():
                res = mgr.set_voice(alt, self.auto_source)
                if res and mgr.is_paused():
                    autonomous_modified_after_pause = True
                time.sleep(0.001)

        def _master_pause_worker():
            time.sleep(0.01)
            mgr.set_paused(True, self.master_source)
            stop_flag.set()

        t1 = threading.Thread(target=_autonomous_worker)
        t2 = threading.Thread(target=_master_pause_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # 核心断言：暂停生效后，绝不存在任何自主操作在暂停状态下成功修改音色
        self.assertFalse(autonomous_modified_after_pause)

    def test_20_round_context_and_snapshot_inheritance(self):
        """[P1] 回合ID与来源快照不可变继承：验证递归工具调用继承独立回合快照与回合ID，无运行时 NameError"""
        from core.connection import ConnectionHandler
        from plugins_func.register import Action, ActionResponse

        conn = ConnectionHandler(
            config={"prompt": "测试", "exit_commands": [], "tool_call_timeout": 5},
            _vad=MagicMock(),
            _asr=MagicMock(),
            _llm=MagicMock(),
            _memory=MagicMock(),
            _intent=MagicMock(),
        )
        conn.tts = MagicMock()
        conn.tts.tts_text_queue = queue.Queue()
        conn.tts.store_tts_text = MagicMock()
        conn.tts.tts_one_sentence = MagicMock()
        conn.dialogue = Dialogue()
        conn.intent_type = "function_call"

        # 回合 1：旁人发言建立回合快照
        turn1_id = "turn_round_1"
        snap1 = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="客人小李", turn_id=turn1_id)
        conn.current_turn_id = turn1_id
        conn.current_source_snapshot = snap1
        conn.turn_source_snapshots[turn1_id] = snap1

        # 模拟回合 1 正在进行 chat 递归处理
        # 此时突发插话：回合 2 (老大说话) 刷新了 conn 属性
        turn2_id = "turn_round_2"
        snap2 = SourceSnapshot(source=ExecutionSource.MASTER, speaker_label="老大", turn_id=turn2_id)
        conn.current_turn_id = turn2_id
        conn.current_source_snapshot = snap2
        conn.turn_source_snapshots[turn2_id] = snap2

        # 检查回合 1 绑定的上下文查询依然准确返回旁人快照，未被回合 2 覆盖
        recovered_snap1 = conn.get_source_snapshot(turn1_id)
        self.assertFalse(recovered_snap1.is_master)
        self.assertEqual(recovered_snap1.speaker_label, "客人小李")
        self.assertEqual(recovered_snap1.turn_id, turn1_id)

        # 检查回合 2 查询返回老大快照
        recovered_snap2 = conn.get_source_snapshot(turn2_id)
        self.assertTrue(recovered_snap2.is_master)
        self.assertEqual(recovered_snap2.speaker_label, "老大")

        # 端到端工具调用链与 REQLLM 递归验证：确保 tool_call_data 固化快照且无 NameError
        import concurrent.futures
        conn.memory = None
        captured_tool_data = []

        def fake_tool_handler(c, data):
            captured_tool_data.append(dict(data))
            async def _inner():
                return ActionResponse(action=Action.REQLLM, result="查询结果：今天晴")
            return _inner()

        conn.func_handler = MagicMock()
        conn.func_handler.get_functions.return_value = []
        conn.func_handler.finish_init = True
        conn.func_handler.handle_llm_function_call = fake_tool_handler

        tool_call_item = MagicMock()
        tool_call_item.index = 0
        tool_call_item.id = "call_weather"
        tool_call_item.function.name = "get_weather"
        tool_call_item.function.arguments = "{}"

        resp1 = [("", [tool_call_item])]
        resp2 = [("今天晴空万里", None)]
        conn.llm.response_with_functions.side_effect = [resp1, resp2]

        test_turn_id = "turn_tool_test"
        test_snap = SourceSnapshot(source=ExecutionSource.BYSTANDER, speaker_label="测试员", turn_id=test_turn_id)

        mock_future = concurrent.futures.Future()
        mock_future.set_result(ActionResponse(action=Action.REQLLM, result="查询结果：今天晴"))

        def submit_fixture(coro, loop):
            # This stub supplies a pre-completed result instead of scheduling on a live loop.
            coro.close()
            return mock_future

        with patch("asyncio.run_coroutine_threadsafe", side_effect=submit_fixture):
            conn.chat("查一下天气", depth=0, turn_id=test_turn_id, source_snapshot=test_snap)

        # 验证会话历史收录了 user、assistant(tool_calls)、tool_result 与递归 assistant 回复
        self.assertEqual(len(conn.dialogue.dialogue), 4)
        self.assertEqual(conn.dialogue.dialogue[0].role, "user")
        self.assertEqual(conn.dialogue.dialogue[0].source, "bystander")
        self.assertEqual(conn.dialogue.dialogue[1].role, "assistant")
        self.assertIsNotNone(conn.dialogue.dialogue[1].tool_calls)
        self.assertEqual(conn.dialogue.dialogue[2].role, "tool")
        self.assertEqual(conn.dialogue.dialogue[2].content, "查询结果：今天晴")
        self.assertEqual(conn.dialogue.dialogue[3].role, "assistant")
        self.assertEqual(conn.dialogue.dialogue[3].content, "今天晴空万里")

        # 验证工具调用上下文捕获了正确的 turn_id 与 source_snapshot
        self.assertEqual(len(captured_tool_data), 1)
        self.assertEqual(captured_tool_data[0]["turn_id"], test_turn_id)
        self.assertEqual(captured_tool_data[0]["source_snapshot"].speaker_label, "测试员")
        self.assertFalse(captured_tool_data[0]["source_snapshot"].is_master)

    def test_21_status_machine_and_alias_queries(self):
        """[契约收尾] 事项与谈资状态别名查询测试 (in_progress/postponed 兼容)"""
        # 1. 事项别名兼容查询
        tid1 = self.mgr.add_todo("事项 running 验证", self.master_source)
        self.mgr.update_todo(tid1, self.master_source, status="running")

        # 无论以规格值 running 还是别名 in_progress 查询，均能命中
        running_todos = self.mgr.list_todos(status="running")
        in_progress_todos = self.mgr.list_todos(status="in_progress")
        self.assertEqual(len(running_todos), 1)
        self.assertEqual(len(in_progress_todos), 1)
        self.assertEqual(running_todos[0]["id"], tid1)
        self.assertEqual(in_progress_todos[0]["id"], tid1)

        # 2. 事项延期别名兼容查询
        self.mgr.update_todo(tid1, self.master_source, status="deferred")
        deferred_todos = self.mgr.list_todos(status="deferred")
        postponed_todos = self.mgr.list_todos(status="postponed")
        self.assertEqual(len(deferred_todos), 1)
        self.assertEqual(len(postponed_todos), 1)
        self.assertEqual(deferred_todos[0]["id"], tid1)
        self.assertEqual(postponed_todos[0]["id"], tid1)

        # 3. 谈资大小写与字符串别名查询
        tpid = self.mgr.add_topic("谈资候选", "https://example.com/c1", "摘要", self.auto_source)
        cand_topics = self.mgr.list_topics(status="candidate")
        self.assertEqual(len(cand_topics), 1)
        self.assertEqual(cand_topics[0]["id"], tpid)


if __name__ == "__main__":
    unittest.main()
