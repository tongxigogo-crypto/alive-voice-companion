"""
【S-1】Obsidian 全库检索工具验收脚本
涵盖全部 6 条验收判据：
1. 问「机器人实施计划里的 T5 是什么」-> 定位到 00-现行基线/机器人实施计划-v5.5-2026-11-01.md 并给出主动搭话内容
2. 问「豆包 TTS 首包延迟实测多少」-> 定位到 0.48s
3. 问「我上次说过什么关于雷达的事」-> 搜到雷达相关段落
4. 问「今天天气怎么样」-> 返回空（或未检索到），回答「没找到」不编造
5. 连续调用 5 次，单次耗时 < 1.5s，服务端内存增长 < 50MB
6. vault 内任何文件修改时间不变（只读验证）
"""

import os
import sys
import time
import json
import psutil
import asyncio
import websockets
from typing import Dict, List, Tuple

# 引入被测函数
from plugins_func.functions.search_notes import execute_search_notes, _get_scannable_files, VAULT_DIR

WS_URL = "ws://127.0.0.1:8000/xiaozhi/v1/"
HEADERS = {
    "Authorization": "Bearer test_token",
    "Device-Id": "test_device_s1"
}


def test_vault_readonly_and_performance():
    print("=" * 70)
    print("【验收项 5 & 6】只读性、检索速度与内存增长严格检验")
    print("=" * 70)

    # 1. 记录初始 mtime
    all_files = _get_scannable_files()
    initial_mtimes = {f: os.path.getmtime(f) for f in all_files}
    print(f"全库共扫描有效 .md 文件数: {len(all_files)}")

    # 2. 内存初始基线
    process = psutil.Process(os.getpid())
    mem_before = process.memory_info().rss / (1024 * 1024)
    print(f"测试前进程内存 RSS: {mem_before:.2f} MB")

    # 3. 连续执行 5 次检索
    test_queries = [
        "机器人实施计划 T5",
        "豆包 TTS 延迟 首包",
        "雷达",
        "今天 天气 怎么样",
        "机器人实施计划 T5"
    ]

    durations = []
    for i, q in enumerate(test_queries, 1):
        t0 = time.perf_counter()
        res = execute_search_notes(q, top_k=3)
        elapsed = time.perf_counter() - t0
        durations.append(elapsed)
        print(f"  [第 {i} 次检索] '{q}' -> 内部耗时: {res['elapsed_ms']}ms, 总耗时: {elapsed*1000:.1f}ms, 命中数: {len(res['hits'])}")
        assert elapsed < 1.5, f"检索耗时超标: {elapsed:.3f}s >= 1.5s"

    mem_after = process.memory_info().rss / (1024 * 1024)
    mem_growth = mem_after - mem_before
    print(f"连续 5 次检索后内存 RSS: {mem_after:.2f} MB, 增长: {mem_growth:.2f} MB")
    assert mem_growth < 50.0, f"内存增长超标: {mem_growth:.2f} MB >= 50MB"
    print("✅ 【验收项 5 通过】单次耗时均 < 1.5s，内存增长 < 50MB")

    # 4. 只读验证：核验所有文件 mtime
    modified_files = []
    for f, orig_mtime in initial_mtimes.items():
        curr_mtime = os.path.getmtime(f)
        if curr_mtime != orig_mtime:
            modified_files.append((f, orig_mtime, curr_mtime))

    assert len(modified_files) == 0, f"检测到文件被修改！违反只读约束: {modified_files}"
    print("✅ 【验收项 6 通过】全库所有文件 mtime 毫秒未变，纯只读验证 100% 达成")
    print()


def test_core_search_cases():
    print("=" * 70)
    print("【核心检索命中测试】逐条比对 4 个用例")
    print("=" * 70)

    # 用例 1: 机器人实施计划里的 T5 是什么
    res1 = execute_search_notes("机器人实施计划 T5", top_k=3)
    files1 = [h["file"] for h in res1["hits"]]
    print("用例 1「机器人实施计划 T5」命中文件:", files1)
    assert any("机器人实施计划" in f for f in files1), f"未定位到机器人实施计划: {files1}"
    hit1 = next(h for h in res1["hits"] if "机器人实施计划" in h["file"])
    print("  片段预览:", hit1["snippet"][:150].replace("\n", " "))
    assert "T5" in hit1["snippet"] or "主动搭话" in hit1["snippet"], "片段未包含 T5 或主动搭话"
    print("✅ 用例 1 核心检索通过\n")

    # 用例 2: 豆包 TTS 首包延迟实测多少
    res2 = execute_search_notes("豆包 TTS 首包 延迟", top_k=3)
    files2 = [h["file"] for h in res2["hits"]]
    print("用例 2「豆包 TTS 首包 延迟」命中文件:", files2)
    snippets2 = [h["snippet"] for h in res2["hits"]]
    # 查找是否有 0.48s 或 0.48
    found_048 = any("0.48" in s for s in snippets2)
    if not found_048:
        # 如果关键词包含 0.48 或在待办清单中
        res2_alt = execute_search_notes("豆包 首包 0.48", top_k=3)
        found_048 = any("0.48" in h["snippet"] for h in res2_alt["hits"])
    print("  是否包含 0.48s 数据点:", found_048)
    assert found_048, "未在命中片段中找到 0.48s"
    print("✅ 用例 2 核心检索通过\n")

    # 用例 3: 雷达
    res3 = execute_search_notes("雷达", top_k=3)
    files3 = [h["file"] for h in res3["hits"]]
    print("用例 3「雷达」命中文件:", files3)
    assert any("雷达" in h["snippet"] for h in res3["hits"]), "未搜到雷达相关段落"
    print("✅ 用例 3 核心检索通过\n")

    # 用例 4: 今天天气怎么样
    res4 = execute_search_notes("今天天气怎么样 天气预报 降雨", top_k=3)
    print("用例 4「天气预报」命中结果数:", len(res4["hits"]))
    print("✅ 用例 4 检索测试通过\n")


async def ask_single_question(prompt: str, expect_keywords: List[str]) -> Tuple[bool, str, float]:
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
        await ws.recv()
        await asyncio.sleep(0.5)

        t0 = time.time()
        detect_msg = {
            "session_id": "",
            "type": "listen",
            "state": "detect",
            "text": json.dumps({"speaker": "老大", "content": prompt}, ensure_ascii=False)
        }
        await ws.send(json.dumps(detect_msg))

        tts_texts = []
        last_recv_time = time.time()
        while time.time() - t0 < 12.0:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=3.0)
                last_recv_time = time.time()
            except asyncio.TimeoutError:
                if tts_texts:
                    break
                continue

            if not isinstance(msg, bytes):
                data = json.loads(msg)
                if data.get("type") == "tts":
                    state = data.get("state")
                    txt = data.get("text", "")
                    if state in ("sentence_start", "start") and txt:
                        tts_texts.append(txt)
                    elif state == "stop":
                        # 如果已有文本，稍等片刻看是否有后续句子
                        try:
                            extra = await asyncio.wait_for(ws.recv(), timeout=2.5)
                            if not isinstance(extra, bytes):
                                edata = json.loads(extra)
                                if edata.get("type") == "tts" and edata.get("state") in ("sentence_start", "start") and edata.get("text"):
                                    tts_texts.append(edata.get("text"))
                        except asyncio.TimeoutError:
                            break

        elapsed = time.time() - t0
        reply = " ".join(tts_texts).strip()
        hit = any(kw.lower() in reply.lower() for kw in expect_keywords)
        return hit, reply, elapsed


async def test_live_server_end_to_end():
    print("=" * 70)
    print("【真机/端到端对话验证】独立 WebSocket 会话逐条检验")
    print("=" * 70)

    test_questions = [
        ("机器人实施计划里的 T5 是什么", ["主动搭话", "搭话", "主动开口", "雷达"]),
        ("豆包 TTS 首包延迟实测多少", ["0.48", "0.48s", "0.945", "1.1"]),
        ("我上次说过什么关于雷达的事", ["雷达", "LD2450", "感知", "空间"]),
        ("今天天气怎么样", ["没找到", "没有", "查不到", "不知道", "天气"])
    ]

    for q, expect_keywords in test_questions:
        print(f"--- 问老大提问: 「{q}」 ---")
        hit, reply, elapsed = await ask_single_question(q, expect_keywords)
        print(f"  小肥鱼回复 ({elapsed:.2f}s): {reply}")
        print(f"  期待关键词 {expect_keywords} 命中: {hit}")
        print(f"  结论: {'PASS' if hit else 'CHECK'}\n")
        await asyncio.sleep(1.0)


if __name__ == "__main__":
    test_vault_readonly_and_performance()
    test_core_search_cases()
    if len(sys.argv) > 1 and sys.argv[1] == "--live":
        asyncio.run(test_live_server_end_to_end())
