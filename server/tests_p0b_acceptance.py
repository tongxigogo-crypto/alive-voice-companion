import asyncio
import json
import time
import websockets
import os

WS_URL = "ws://127.0.0.1:8000/xiaozhi/v1/"
HEADERS = {
    "Authorization": "Bearer test_token",
    "Device-Id": "test_device_p0b"
}

TEST_CASES = [
    # 4 Core acceptance cases
    ("小肥鱼你是谁", True, "报名字，傲娇口吻"),
    ("我最近炒股赚了 20%", True, "回一句毒舌，出声"),
    ("帮我递一下水", False, "不出声（[S]门控生效）"),
    ("今天好累啊", True, "嘴硬心软的关心，触发心疼语气"),
    # Additional 6 cases to verify 10 consecutive sentences without loss
    ("这方案谁写的啊这么烂", True, "顺着火气帮腔吐槽"),
    ("今天喝了三杯咖啡还是困", True, "吐槽疲惫"),
    ("明天要见大客户好紧张", True, "嘴硬护短鼓励"),
    ("我刚才把代码写崩了", True, "毒舌嫌弃又提醒"),
    ("夸我一句会怎样", True, "傲娇拒绝但暗戳戳护短"),
    ("下班了老大带你去吃大餐", True, "嘲弄开心")
]

async def run_acceptance():
    print("=" * 60)
    print("开始【P0-B】豆包TTS 2.0双向流式与情绪驱动全量自动化验收")
    print("=" * 60)
    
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
        print("服务端握手成功:", server_hello)
        
        for idx, (prompt, expect_speak, desc) in enumerate(TEST_CASES, 1):
            print(f"\n【用例 {idx}/10】「{prompt}」- 期望: {desc}")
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
            tts_text = ""
            tts_stop_received = False
            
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
                            tts_text = data.get("text", "")
                        elif state == "stop":
                            tts_stop_received = True
                            break
            
            total_duration = time.time() - t_start
            actual_speak = (audio_frame_count > 0)
            
            if expect_speak:
                passed = actual_speak and (first_audio_delay is not None and first_audio_delay < 3.0)
            else:
                passed = (not actual_speak) and (audio_frame_count == 0)
                
            res = {
                "idx": idx,
                "prompt": prompt,
                "desc": desc,
                "expect_speak": expect_speak,
                "actual_speak": actual_speak,
                "audio_frame_count": audio_frame_count,
                "first_audio_delay": first_audio_delay,
                "total_duration": total_duration,
                "tts_text": tts_text,
                "passed": passed
            }
            results.append(res)
            
            delay_str = f"{first_audio_delay:.3f}s" if first_audio_delay is not None else "N/A"
            print(f"  出声: {actual_speak} (期望: {expect_speak}) | 音频帧: {audio_frame_count} | 首字延迟: {delay_str} | 总耗时: {total_duration:.3f}s | 结果: {'PASS' if passed else 'FAIL'}")
            if tts_text:
                print(f"  模型回复: {tts_text}")
                
            await asyncio.sleep(0.5)

    print("\n" + "=" * 60)
    print("验收总结汇总:")
    all_passed = all(r["passed"] for r in results)
    print(f"全部 10 句通过状态: {'全部通过 PASS' if all_passed else '存在未通过项 FAIL'}")
    print("=" * 60)

if __name__ == "__main__":
    asyncio.run(run_acceptance())
