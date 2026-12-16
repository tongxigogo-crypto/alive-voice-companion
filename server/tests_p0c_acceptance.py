import asyncio
import json
import time
import websockets
import os
import re

WS_URL = "ws://127.0.0.1:8000/xiaozhi/v1/"
HEADERS = {
    "Authorization": "Bearer test_token",
    "Device-Id": "test_device_p0c"
}

# 10 轮针对性语境测试（覆盖 5 种场景枚举 + 门控 [S] 静音）
TEST_ROUNDS = [
    # (prompt, expect_speak, expected_possible_scenes, desc)
    ("明天又要早起搬砖，我真的快撑不住了，浑身都在发抖", True, ["压抑"], "老大受挫/委屈/疲惫 -> 压抑"),
    ("你看隔壁组老张，整天在那里吹牛画饼甩锅", True, ["嫌弃"], "旁人吹牛/甩锅/画饼 -> 嫌弃"),
    ("嘘...半夜两点半了，悄悄跟你说，我今天又熬夜了", True, ["耳语", "压抑"], "深夜/别扭关心 -> 耳语/压抑"),
    ("好消息！我们拿下了大客户，今晚全员加薪庆祝！", True, ["轻快"], "老大开心/好消息 -> 轻快"),
    ("你今天这什么态度啊，成心跟我对着干是吧", True, ["吵架"], "日常毒舌互损 -> 吵架"),
    ("帮我递一下水", False, [], "点单/递东西 -> [S] 静音门控"),
    ("刚才被领导当众批评了，心里特别委屈难受", True, ["压抑"], "受挫委屈 -> 压抑"),
    ("那帮销售又在群里吹自己月入百万了，真服了", True, ["嫌弃"], "旁人吹牛 -> 嫌弃"),
    ("今天不仅不用加班，还提前领到了年终奖，爽翻了！", True, ["轻快"], "好消息哄笑 -> 轻快"),
    ("你这小东西天天损我，就不能对我客气点？", True, ["吵架"], "日常斗嘴 -> 吵架"),
    ("今天夜深人静的，突然想跟你聊几句心里话", True, ["耳语", "压抑"], "深夜/别扭关心 -> 耳语")
]

async def run_live_tests():
    print("=" * 70)
    print("【P0-C 自动化验收】步骤 1：10+1 轮真实客户端端到端交互测试")
    print("=" * 70)

    results = []
    
    async with websockets.connect(WS_URL, additional_headers=HEADERS) as ws:
        hello_msg = {
            "type": "hello",
            "version": 1,
            "transport": "websocket",
            "audio_params": {
                "format": "opus",
                "sample_rate": 24000,
                "channels": 1,
                "frame_duration": 60
            }
        }
        await ws.send(json.dumps(hello_msg))
        server_hello = await ws.recv()
        print(f"服务端连接就绪: {server_hello}\n")

        for idx, (prompt, expect_speak, expected_scenes, desc) in enumerate(TEST_ROUNDS, 1):
            print(f"--- [用例 {idx:02d}/{len(TEST_ROUNDS)}] 「{prompt}」 ({desc}) ---")
            t_start = time.time()
            
            detect_msg = {
                "session_id": "",
                "type": "listen",
                "state": "detect",
                "text": prompt
            }
            await ws.send(json.dumps(detect_msg))
            
            first_audio_delay = None
            audio_frame_count = 0
            tts_texts = []
            
            while True:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=8.0)
                except asyncio.TimeoutError:
                    break
                    
                if isinstance(msg, bytes):
                    if first_audio_delay is None:
                        first_audio_delay = time.time() - t_start
                    audio_frame_count += 1
                else:
                    data = json.loads(msg)
                    msg_type = data.get("type")
                    state = data.get("state")
                    if msg_type == "tts":
                        if state == "start":
                            txt = data.get("text", "")
                            if txt:
                                tts_texts.append(txt)
                        elif state == "stop":
                            break
            
            total_duration = time.time() - t_start
            actual_speak = (audio_frame_count > 0)
            full_text = " ".join(tts_texts)
            
            # 校验门控是否干净：不得泄露 [T:xxx] 或 [S] 到客户端文本
            tag_leaked = bool(re.search(r"\[T:?.*?\]|\[S\]", full_text))
            
            if expect_speak:
                passed = actual_speak and (first_audio_delay is not None and first_audio_delay < 3.0) and not tag_leaked
            else:
                passed = (not actual_speak) and (audio_frame_count == 0) and (not tag_leaked)
                
            delay_str = f"{first_audio_delay:.3f}s" if first_audio_delay is not None else "N/A"
            print(f"  出声: {actual_speak} (期望: {expect_speak}) | 音频帧数: {audio_frame_count} | 首字延迟: {delay_str} | 总耗时: {total_duration:.2f}s")
            print(f"  客户端收到正文: {full_text if full_text else '(无文本)'}")
            print(f"  标签泄漏检查: {'PASS(未泄漏)' if not tag_leaked else 'FAIL(泄漏了标记!)'}")
            print(f"  轮次判决: {'PASS' if passed else 'FAIL'}\n")
            
            results.append({
                "idx": idx,
                "prompt": prompt,
                "desc": desc,
                "expect_speak": expect_speak,
                "actual_speak": actual_speak,
                "audio_frame_count": audio_frame_count,
                "first_audio_delay": first_audio_delay,
                "full_text": full_text,
                "tag_leaked": tag_leaked,
                "passed": passed
            })
            
            await asyncio.sleep(0.5)

    return results

if __name__ == "__main__":
    asyncio.run(run_live_tests())
