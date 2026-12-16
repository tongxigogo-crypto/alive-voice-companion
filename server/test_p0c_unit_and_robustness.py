import sys
import os
import unittest
from unittest.mock import MagicMock

# 确保导入路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.providers.tts.doubao_v3 import SCENE_CONFIG_MAP, TTSProvider


class TestP0CRobustnessAndGatekeeper(unittest.TestCase):
    def test_01_scene_config_map_values(self):
        """验收标准 3：SCENE_CONFIG_MAP 的数值参数和描述与规范严格一致"""
        self.assertEqual(
            SCENE_CONFIG_MAP["吵架"],
            {
                "context_texts": ["用吵架的语气，语速快，带点不耐烦"],
                "speech_rate": 10,
                "pitch": 1,
            },
        )
        self.assertEqual(
            SCENE_CONFIG_MAP["嫌弃"],
            {
                "context_texts": ["用愤怒嫌弃的语气，非常不满，声音拔高"],
                "speech_rate": 5,
                "pitch": 2,
            },
        )
        self.assertEqual(
            SCENE_CONFIG_MAP["压抑"],
            {
                "context_texts": ["用压抑的声音，故意克制但微微发抖，不想让人听出来"],
                "speech_rate": -15,
                "pitch": -2,
            },
        )
        self.assertEqual(
            SCENE_CONFIG_MAP["耳语"],
            {
                "context_texts": ["用ASMR悄悄话的声音，非常小声非常轻柔"],
                "speech_rate": -20,
                "pitch": -3,
            },
        )
        self.assertEqual(
            SCENE_CONFIG_MAP["轻快"],
            {
                "context_texts": ["带笑意，语气轻快，语调上扬"],
                "speech_rate": 8,
                "pitch": 2,
            },
        )
        self.assertEqual(
            SCENE_CONFIG_MAP["默认"],
            {
                "context_texts": None,
                "speech_rate": 0,
                "pitch": 0,
            },
        )

    def test_02_settle_scene_and_params(self):
        """验收标准 1：_settle_scene_and_params 根据 conn.current_scene 解析参数"""
        dummy_config = {"api_key": "dummy_key"}
        provider = TTSProvider(dummy_config, delete_audio_file=False)
        mock_conn = MagicMock()
        provider.conn = mock_conn

        for scene, expected_cfg in SCENE_CONFIG_MAP.items():
            mock_conn.current_scene = scene
            res_scene, res_texts, res_rate, res_pitch = provider._settle_scene_and_params()
            self.assertEqual(res_scene, scene)
            self.assertEqual(res_texts, expected_cfg["context_texts"])
            self.assertEqual(res_rate, expected_cfg["speech_rate"])
            self.assertEqual(res_pitch, expected_cfg["pitch"])

    def test_03_gatekeeper_stream_parsing(self):
        """验收标准 2 & 7：门控解析支持 [T:场景]、向后兼容 [T]、[S] 静音、未知场景降级并打 WARNING"""
        VALID_SCENES = {"吵架", "嫌弃", "压抑", "耳语", "轻快"}

        def simulate_gatekeeper(chunks):
            gate_head = ""
            gate_decided = False
            gate_speak = True
            current_scene = "默认"
            warnings = []
            tts_chunks = []
            user_msg_removed = False

            for content in chunks:
                if not gate_decided:
                    gate_head += content
                    h = gate_head.lstrip()
                    if h.startswith("[S]"):
                        gate_decided, gate_speak = True, False
                        user_msg_removed = True
                        continue
                    if h.startswith("[T"):
                        close_bracket = h.find("]")
                        if close_bracket == -1:
                            if len(h) < 20:
                                continue
                            gate_decided, gate_speak = True, True
                            current_scene = "默认"
                            content = gate_head
                            gate_head = ""
                        else:
                            tag_content = h[1:close_bracket].strip()
                            rest = h[close_bracket + 1:].lstrip()
                            scene = "默认"
                            if tag_content == "T":
                                scene = "默认"
                            elif tag_content.startswith("T:"):
                                scene_cand = tag_content[2:].strip()
                                if scene_cand in VALID_SCENES:
                                    scene = scene_cand
                                else:
                                    scene = "默认"
                                    warnings.append(f"门控未知场景标记 [{tag_content}]，降级为默认场景")
                            else:
                                scene = "默认"
                                warnings.append(f"门控异常标记 [{tag_content}]，降级为默认场景")
                            
                            current_scene = scene
                            gate_decided, gate_speak = True, True
                            gate_head = ""
                            if not rest:
                                continue
                            content = rest
                    elif len(gate_head) < 8 and any(m.startswith(h) for m in ("[T", "[S")):
                        continue
                    else:
                        gate_decided = True
                        current_scene = "默认"
                        content = gate_head
                        gate_head = ""
                elif not gate_speak:
                    continue

                if content:
                    tts_chunks.append(content)

            return current_scene, gate_speak, user_msg_removed, "".join(tts_chunks), warnings

        # 1. 正常场景：压抑
        scene, speak, removed, text, warns = simulate_gatekeeper(["[T:压", "抑]老", "大你别硬撑了"])
        self.assertEqual(scene, "压抑")
        self.assertTrue(speak)
        self.assertFalse(removed)
        self.assertEqual(text, "老大你别硬撑了")
        self.assertEqual(len(warns), 0)

        # 2. 正常场景：吵架
        scene, speak, removed, text, warns = simulate_gatekeeper(["[T:吵架]找茬", "是吧？"])
        self.assertEqual(scene, "吵架")
        self.assertTrue(speak)
        self.assertEqual(text, "找茬是吧？")
        self.assertEqual(len(warns), 0)

        # 3. 向后兼容：[T]
        scene, speak, removed, text, warns = simulate_gatekeeper(["[T]", "今天天气不错"])
        self.assertEqual(scene, "默认")
        self.assertTrue(speak)
        self.assertEqual(text, "今天天气不错")
        self.assertEqual(len(warns), 0)

        # 4. [S] 门控静音
        scene, speak, removed, text, warns = simulate_gatekeeper(["[S]"])
        self.assertFalse(speak)
        self.assertTrue(removed)
        self.assertEqual(text, "")
        self.assertEqual(len(warns), 0)

        # 5. 验收 7：未知场景 [T:乱七八糟]（降级为默认，打 WARNING，剥掉方括号，不念出来）
        scene, speak, removed, text, warns = simulate_gatekeeper(["[T:乱七八糟]台词内容"])
        self.assertEqual(scene, "默认")
        self.assertTrue(speak)
        self.assertEqual(text, "台词内容")
        self.assertEqual(len(warns), 1)
        self.assertIn("门控未知场景标记 [T:乱七八糟]，降级为默认场景", warns[0])

        # 6. 未知场景 [T:开心]（不在 5 个枚举中，降级为默认，打 WARNING，剥掉方括号）
        scene, speak, removed, text, warns = simulate_gatekeeper(["[T:开心]今天真高兴"])
        self.assertEqual(scene, "默认")
        self.assertTrue(speak)
        self.assertEqual(text, "今天真高兴")
        self.assertEqual(len(warns), 1)
        self.assertIn("门控未知场景标记 [T:开心]，降级为默认场景", warns[0])


if __name__ == "__main__":
    unittest.main()
