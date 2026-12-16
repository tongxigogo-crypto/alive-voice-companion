"""豆包 TTS 残留帧回归：打断后下一句 StartSession 不再因 350/352 失败。用假 WebSocket，不连豆包。

用法（在 main/xiaozhi-server 下）：.venv/bin/python test_tts_stale_frames.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.providers.tts import doubao_v3 as D  # noqa: E402

failures = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


def frame(event, msg_type=D.FULL_SERVER_RESPONSE):
    return bytes([0x11, (msg_type << 4) | D.MsgTypeFlagWithEvent, 0x10, 0]) + event.to_bytes(4, "big", signed=True) + b"\x00" * 8


class FakeWS:
    def __init__(self, frames):
        self.frames = list(frames)
        self.closed = False

    async def recv(self):
        if not self.frames:
            await asyncio.sleep(10)
        return self.frames.pop(0)

    async def close(self):
        self.closed = True


async def main():
    tts = D.TTSProvider.__new__(D.TTSProvider)  # 只测会话握手逻辑，不走完整初始化
    tts.ws = None

    # 1. 打断后残留 350/352/351/152，再来 150：应跳过残留、正常开始
    ws = FakeWS([frame(D.EVENT_TTSSentenceStart), frame(D.EVENT_TTSResponse), frame(D.EVENT_TTSResponse),
                 frame(D.EVENT_TTSSentenceEnd), frame(D.EVENT_SessionFinished), frame(D.EVENT_SessionStarted)])
    try:
        await tts._await_session_started(ws, timeout=1.0)
        check(not ws.frames, "残留 5 帧后收到 150：跳过残留，会话正常开始")
    except Exception as e:
        check(False, f"残留帧不应导致失败：{e}")

    # 2. 真正的失败事件仍然报错
    try:
        await tts._await_session_started(FakeWS([frame(D.EVENT_TTSResponse), frame(D.EVENT_SessionFailed)]), timeout=1.0)
        check(False, "SessionFailed 应报错")
    except RuntimeError as e:
        check("event=153" in str(e), f"SessionFailed(153) 仍报错：{e}")

    # 3. 错误帧报错
    try:
        await tts._await_session_started(FakeWS([frame(D.EVENT_NONE, D.ERROR_INFORMATION)]), timeout=1.0)
        check(False, "错误帧应报错")
    except RuntimeError:
        check(True, "错误帧仍报错")

    # 4. 一直收不到 150：超时报错，不会卡死
    try:
        await tts._await_session_started(FakeWS([frame(D.EVENT_TTSResponse)]), timeout=0.3)
        check(False, "收不到 150 应超时")
    except (RuntimeError, asyncio.TimeoutError):
        check(True, "收不到 150 时在超时后报错")

    # 5. 打断后丢弃长连接
    tts.ws = FakeWS([])
    old = tts.ws
    await tts._drop_ws()
    check(tts.ws is None and old.closed, "打断后长连接被关闭并置空，下一句重新建连")

    # 6. 用 11-06 日志里的真实失败形态复现：旧逻辑第一帧 350 即失败
    first = frame(D.EVENT_TTSSentenceStart)
    old_logic_fails = int.from_bytes(first[4:8], "big", signed=True) != D.EVENT_SessionStarted
    check(old_logic_fails, "旧逻辑在首帧为 350 时会报 StartSession failed（与日志一致）")


asyncio.run(main())
print(f"\n结果：{'全部通过' if not failures else str(len(failures)) + ' 项失败'}")
sys.exit(1 if failures else 0)
