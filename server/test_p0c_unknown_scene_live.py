import sys
import os
import asyncio
from unittest.mock import MagicMock, patch

# 确保导入路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.connection import ConnectionHandler
from config.settings import load_config

async def dummy_emotion(*args, **kwargs):
    pass

async def test_unknown_scene_injection():
    print("=" * 60)
    print("【验收 7】未知场景标记 [T:乱七八糟] 注入测试")
    print("=" * 60)
    
    config = await load_config()
    
    mock_llm = MagicMock()
    mock_llm.response.return_value = ["[T:乱七八", "糟]测试台词正文内容"]
    
    conn = ConnectionHandler(
        config=config,
        _vad=MagicMock(),
        _asr=MagicMock(),
        _llm=mock_llm,
        _memory=None,
        _intent=None,
    )
    conn.loop = asyncio.get_event_loop()
    
    # Mock tts queue
    conn.tts = MagicMock()
    conn.tts.tts_text_queue = MagicMock()
    
    with patch("core.utils.textUtils.get_emotion", new=dummy_emotion):
        conn.chat("模拟测试未知场景输入")
    
    print(f"解析后场景: {conn.current_scene}")
    assert conn.current_scene == "默认", f"Expected '默认', got {conn.current_scene}"
    
    # 检查送到 TTS 的消息，必须只有纯台词，不能带 [T:乱七八糟]
    put_calls = conn.tts.tts_text_queue.put.call_args_list
    tts_texts = [
        call[0][0].content_detail
        for call in put_calls
        if hasattr(call[0][0], "content_detail") and call[0][0].content_detail
    ]
    full_tts_text = "".join(tts_texts)
    print(f"送入 TTS 的文本: '{full_tts_text}'")
    
    assert full_tts_text == "测试台词正文内容", f"Expected '测试台词正文内容', got {full_tts_text}"
    assert "[T:乱七八糟]" not in full_tts_text, "Tag was not stripped!"
    
    print("【验收 7 通过】成功降级为默认场景，打出警告，且方括号标记已完全剥离！\n")

if __name__ == "__main__":
    asyncio.run(test_unknown_scene_injection())
