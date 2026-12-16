import os
import re
import json
import uuid
import wave
import asyncio
import websockets
from websockets.protocol import State
from typing import Callable, Any, Optional

from config.logger import setup_logging
from core.providers.tts.base import TTSProviderBase
from core.utils.tts import MarkdownCleaner
from core.utils.stream_gate import strip_control_tags
from core.providers.tts.dto.dto import SentenceType

TAG = __name__
logger = setup_logging()

def is_ws_open(ws):
    if ws is None:
        return False
    if hasattr(ws, "state"):
        try:
            return ws.state == State.OPEN
        except Exception:
            return str(ws.state) == "State.OPEN"
    if hasattr(ws, "closed"):
        return not ws.closed
    return getattr(ws, "open", False)

# 协议常量
PROTOCOL_VERSION = 0b0001
DEFAULT_HEADER_SIZE = 0b0001
FULL_CLIENT_REQUEST = 0b0001
AUDIO_ONLY_RESPONSE = 0b1011
FULL_SERVER_RESPONSE = 0b1001
ERROR_INFORMATION = 0b1111

MsgTypeFlagWithEvent = 0b100
JSON = 0b0001
COMPRESSION_NO = 0b0000

EVENT_NONE = 0
EVENT_Start_Connection = 1
EVENT_FinishConnection = 2
EVENT_ConnectionStarted = 50
EVENT_ConnectionFailed = 51
EVENT_ConnectionFinished = 52
EVENT_StartSession = 100
EVENT_CancelSession = 101
EVENT_FinishSession = 102
EVENT_SessionStarted = 150
EVENT_SessionCanceled = 151
EVENT_SessionFinished = 152
EVENT_SessionFailed = 153
EVENT_TaskRequest = 200
EVENT_TTSSentenceStart = 350
EVENT_TTSSentenceEnd = 351
EVENT_TTSResponse = 352

# 场景 -> TTS 参数映射表（阿美伴学版：阳光、自然、短句，不娇嗔不端腔）
SCENE_CONFIG_MAP = {
    "吵架": {
        "context_texts": ["用轻松互怼的玩笑语气，点到即止，不生气、不持续争执"],
        "speech_rate": 10,
        "pitch": 1,
    },
    "嫌弃": {
        "context_texts": ["短促利落地指出具体问题，有点酷但克制，不羞辱、不拔高声音"],
        "speech_rate": 5,
        "pitch": 2,
    },
    "压抑": {
        "context_texts": ["温和沉稳地安慰和支持，真诚站在对方这边，不把情绪压给对方"],
        "speech_rate": -15,
        "pitch": -2,
    },
    "耳语": {
        "context_texts": ["用轻柔放松的低声陪伴，清楚自然，不刻意气声"],
        "speech_rate": -20,
        "pitch": -3,
    },
    "轻快": {
        "context_texts": ["阳光自然地带一点笑意和活力，轻快但不嘲弄、不强行兴奋"],
        "speech_rate": 8,
        "pitch": 2,
    },
    "默认": {
        "context_texts": None,
        "speech_rate": 0,
        "pitch": 0,
    },
}


def make_header(msg_type, flags=MsgTypeFlagWithEvent, serial=JSON, comp=COMPRESSION_NO):
    return bytes([
        (PROTOCOL_VERSION << 4) | DEFAULT_HEADER_SIZE,
        (msg_type << 4) | flags,
        (serial << 4) | comp,
        0,
    ])


def make_optional(event, session_id=None):
    b = bytearray()
    if event != EVENT_NONE:
        b.extend(event.to_bytes(4, "big", signed=True))
    if session_id:
        sb = session_id.encode("utf-8")
        b.extend(len(sb).to_bytes(4, "big", signed=True))
        b.extend(sb)
    return bytes(b)


def make_packet(event, session_id, payload_dict):
    h = make_header(FULL_CLIENT_REQUEST, MsgTypeFlagWithEvent, JSON, COMPRESSION_NO)
    opt = make_optional(event, session_id)
    pb = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    pkt = bytearray(h)
    pkt.extend(opt)
    pkt.extend(len(pb).to_bytes(4, "big", signed=True))
    pkt.extend(pb)
    return bytes(pkt)


class TTSProvider(TTSProviderBase):
    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        # 鉴权凭据：严格从环境变量读取，回退解析 ${VAR}，严禁明文入库入日志
        raw_api_key = config.get("api_key", "")
        if raw_api_key.startswith("${") and raw_api_key.endswith("}"):
            env_var = raw_api_key[2:-1]
            self.api_key = os.environ.get(env_var, "")
        else:
            self.api_key = raw_api_key
        if not self.api_key:
            self.api_key = os.environ.get("DABAO_TTS_API_KEY", "")

        self.ws_url = config.get(
            "ws_url", "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
        )
        self.speaker = config.get("speaker", "zh_male_sophie_uranus_bigtts")
        self.resource_id = config.get("resource_id", "seed-tts-2.0")
        self.sample_rate = int(config.get("sample_rate", 24000))
        self.format = config.get("format", "pcm")

        self.ws = None
        self._ws_lock = asyncio.Lock()

    async def open_audio_channels(self, conn):
        try:
            await super().open_audio_channels(conn)
            if hasattr(conn, "sample_rate") and conn.sample_rate:
                self.sample_rate = conn.sample_rate
        except Exception as e:
            logger.bind(tag=TAG).error(f"Failed to open audio channels: {e}")
            raise

    async def _get_or_create_ws(self):
        """长连接复用：跨句子复用单个 WebSocket 连接"""
        async with self._ws_lock:
            if is_ws_open(self.ws):
                return self.ws

            logger.bind(tag=TAG).debug("正在建立豆包TTS WebSocket长连接...")
            headers = {
                "X-Api-Key": self.api_key,
                "X-Api-Resource-Id": self.resource_id,
                "X-Api-Connect-Id": str(uuid.uuid4()),
            }
            ws = await asyncio.wait_for(
                websockets.connect(
                    self.ws_url, additional_headers=headers, max_size=100000000
                ),
                timeout=5.0,
            )
            # 发送 StartConnection (1)
            start_conn_pkt = make_packet(EVENT_Start_Connection, None, {})
            await ws.send(start_conn_pkt)
            resp = await asyncio.wait_for(ws.recv(), timeout=5.0)
            ev = int.from_bytes(resp[4:8], "big", signed=True)
            if ev != EVENT_ConnectionStarted:
                await ws.close()
                raise RuntimeError(f"豆包TTS握手失败: event={ev}")

            logger.bind(tag=TAG).info("豆包TTS WebSocket长连接就绪")
            self.ws = ws
            return self.ws

    async def _await_session_started(self, ws, timeout: float = 5.0):
        """等待 SessionStarted(150)。

        同一条长连接上，上一句被打断时服务端可能还在推送 TTSSentenceStart(350) / TTSResponse(352) /
        TTSSentenceEnd(351) / SessionFinished(152) 等事件；直接读第一帧就会误判为 StartSession 失败。
        这里在截止时间内跳过这些残留帧，遇到真正的失败事件或错误帧才报错。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        skipped = 0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError(f"StartSession timeout, skipped {skipped} stale frames")
            resp = await asyncio.wait_for(ws.recv(), timeout=remaining)
            msg_type = (resp[1] >> 4) & 0x0F
            ev = int.from_bytes(resp[4:8], "big", signed=True)
            if ev == EVENT_SessionStarted:
                if skipped:
                    logger.bind(tag=TAG).info(f"豆包TTS：跳过上一会话残留帧 {skipped} 个后会话已开始")
                return
            if msg_type == ERROR_INFORMATION or ev in (EVENT_SessionFailed, EVENT_ConnectionFailed):
                raise RuntimeError(f"StartSession failed, event={ev}")
            skipped += 1

    async def _drop_ws(self):
        """丢弃当前长连接（打断后连接里可能还有未读完的帧，不再复用）。"""
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    def _get_context_texts(self) -> list:
        """根据本轮 ASR 情绪标签或用户文本推导语气上下文描述"""
        last_emotion = getattr(self.conn, "last_asr_emotion", None)
        last_text = getattr(self.conn, "last_user_text", "")

        # 1. 优先使用 ASR 情绪标签
        if last_emotion:
            emo_str = str(last_emotion).upper()
            if any(tag in emo_str for tag in ("SAD", "SIGH", "😔", "CRY")):
                return ["用耳语般温柔、心疼的语气，先陪伴和支持，不责怪对方"]
            if any(tag in emo_str for tag in ("ANGRY", "😡")):
                return ["用耳语般沉稳温柔的语气理解委屈，护短但不煽动争执"]
            if any(tag in emo_str for tag in ("HAPPY", "LAUGHTER", "🙂", "😀")):
                return ["轻快自然地带着温柔笑意，分享喜悦，不拿对方取笑"]

        # 2. 文本语义兜底（文本模式或 ASR 返回中性时的语义补充）
        if last_text:
            sad_keywords = (
                "累",
                "疲惫",
                "生病",
                "受挫",
                "难过",
                "伤心",
                "头疼",
                "委屈",
                "熬夜",
                "辛苦",
                "垮",
            )
            angry_keywords = ("生气", "气死", "发火", "烦躁", "火大", "可恶")
            happy_keywords = ("赚了", "赚钱", "哈哈", "开心", "高兴", "中奖", "赢了")

            if any(kw in last_text for kw in sad_keywords):
                return ["用耳语般温柔、心疼的语气，先陪伴和支持，不责怪对方"]
            if any(kw in last_text for kw in angry_keywords):
                return ["用耳语般沉稳温柔的语气理解委屈，护短但不煽动争执"]
            if any(kw in last_text for kw in happy_keywords):
                return ["轻快自然地带着温柔笑意，分享喜悦，不拿对方取笑"]

        # 3. 默认中性语气（NEUTRAL）
        return ["温柔亲近，语速正常，轻轻带笑意，保留一点机灵"]

    def _settle_scene_and_params(self) -> tuple:
        """确定当前场景及 TTS 调参参数 (scene, context_texts, speech_rate, pitch)"""
        raw_scene = getattr(self.conn, "current_scene", None)
        # 1. 优先使用 conn.current_scene (若有效且在枚举中)
        if raw_scene and raw_scene in SCENE_CONFIG_MAP and raw_scene != "默认":
            cfg = SCENE_CONFIG_MAP[raw_scene]
            return raw_scene, cfg["context_texts"], cfg["speech_rate"], cfg["pitch"]

        # 2. ASR / semantic fallback may express care without manufacturing
        # hostility. Reuse the existing scene parameters, no voice/rate tuning.
        fallback_texts = self._get_context_texts()
        context = fallback_texts[0] if fallback_texts else ""
        fallback_scene = "耳语" if "耳语" in context else ("轻快" if "轻快" in context else "默认")
        cfg = SCENE_CONFIG_MAP[fallback_scene]
        return fallback_scene, fallback_texts or cfg["context_texts"], cfg["speech_rate"], cfg["pitch"]

    async def _jamie_pcm(self, text, voice_context):
        import aiohttp, base64
        url = "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/multi_male_jamie_v3_uranus_bigtts/streaming"
        body = {"text": text, "model_id": "doubao-seed-tts-3.0",
                "output_format": {"format": "pcm", "sample_rate": self.sample_rate}}
        body["voice_settings"] = {
            "speed": max(0.5, min(2.0, 1.0 + voice_context.speech_rate / 100.0)),
            "pitch": max(-12, min(12, voice_context.pitch)),
        }
        if voice_context.context_texts:
            body["instructions"] = list(voice_context.context_texts[:1])
        timeout = aiohttp.ClientTimeout(total=60, sock_read=12)
        async with aiohttp.ClientSession(timeout=timeout, read_bufsize=1048576) as client:
            async with client.post(url, headers={"X-Api-Key": self.api_key}, json=body) as response:
                response.raise_for_status()
                received = False
                async for line in response.content:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("event") == "audio":
                        chunk = base64.b64decode(event["audio"], validate=True)
                        if chunk:
                            received = True
                            yield chunk
                    elif event.get("event") == "error":
                        raise RuntimeError("Jamie TTS error")
                    elif (event.get("event") == "final" and received
                          and event.get("reason") == "TTS_STREAM_FINAL_REASON_CLOSED"):
                        return
                raise RuntimeError("Incomplete Jamie TTS response")

    async def _stream_speech(
        self, text: str, original_text: str, opus_handler: Callable[[bytes], None]
    ):
        """双向流式合成单句并在收到音频帧时立刻 Opus 编码推送到音频队列"""
        # 【不可变声音快照机制 (VoiceProfileContext)】每句开始时原子锁定音色与场景参数，避免同句参数撕裂
        scene, context_texts, speech_rate, pitch = self._settle_scene_and_params()
        try:
            from core.utils.autonomous_state import get_state_manager
            voice_context = get_state_manager().create_voice_context(
                scene=scene,
                context_texts=context_texts,
                speech_rate=speech_rate,
                pitch=pitch,
                fallback_speaker=self.speaker,
            )
        except Exception:
            from core.utils.autonomous_state import VoiceProfileContext
            voice_context = VoiceProfileContext(
                speaker=self.speaker,
                context_texts=tuple(context_texts) if context_texts else None,
                speech_rate=speech_rate,
                pitch=pitch,
                scene=scene,
            )

        logger.bind(tag=TAG).info(
            f"豆包TTS单句快照: speaker={voice_context.speaker}, scene={voice_context.scene}, speech_rate={voice_context.speech_rate}, pitch={voice_context.pitch}"
        )

        if voice_context.speaker == "multi_male_jamie_v3_uranus_bigtts":
            first = True
            async for chunk in self._jamie_pcm(text, voice_context):
                if getattr(self.conn, "client_abort", False):
                    return
                if first:
                    self.tts_audio_queue.put((SentenceType.FIRST, None, original_text, getattr(self, "current_sentence_id", None)))
                    first = False
                if opus_handler:
                    self.opus_encoder.encode_pcm_to_opus_stream(chunk, end_of_stream=False, callback=opus_handler)
            if opus_handler:
                self.opus_encoder.encode_pcm_to_opus_stream(b"", end_of_stream=True, callback=opus_handler)
            return

        max_repeat_time = 2
        retry_delay = 1.0

        while max_repeat_time > 0:
            session_id = str(uuid.uuid4())
            try:
                ws = await self._get_or_create_ws()

                # StartSession (100)
                req_params = {
                    "speaker": voice_context.speaker,
                    "audio_params": {
                        "format": self.format,
                        "sample_rate": self.sample_rate,
                        "speech_rate": voice_context.speech_rate,
                    },
                    "speech_rate": voice_context.speech_rate,
                    "post_process": {"pitch": voice_context.pitch},
                }
                if voice_context.context_texts:
                    req_params["context_texts"] = list(voice_context.context_texts)

                s_payload = {
                    "user": {"uid": "xiaozhi_user"},
                    "event": EVENT_StartSession,
                    "namespace": "BidirectionalTTS",
                    "req_params": req_params,
                }
                await ws.send(make_packet(EVENT_StartSession, session_id, s_payload))
                await self._await_session_started(ws)

                # TaskRequest (200)
                t_payload = {
                    "user": {"uid": "xiaozhi_user"},
                    "event": EVENT_TaskRequest,
                    "namespace": "BidirectionalTTS",
                    "req_params": {
                        "text": text,
                        "speaker": voice_context.speaker,
                        "audio_params": {
                            "format": self.format,
                            "sample_rate": self.sample_rate,
                        },
                    },
                }
                await ws.send(make_packet(EVENT_TaskRequest, session_id, t_payload))
                # FinishSession (102)
                await ws.send(make_packet(EVENT_FinishSession, session_id, {}))

                first_packet_sent = False
                aborted = False
                first_packet_timeout = 8.0
                subsequent_timeout = 5.0

                while True:
                    if getattr(self.conn, "client_abort", False):
                        logger.bind(tag=TAG).info("收到打断信号，中止豆包TTS流式接收")
                        aborted = True
                        break

                    timeout = (
                        first_packet_timeout
                        if not first_packet_sent
                        else subsequent_timeout
                    )
                    msg = await asyncio.wait_for(ws.recv(), timeout=timeout)

                    msg_type = (msg[1] >> 4) & 0x0F
                    ev = int.from_bytes(msg[4:8], "big", signed=True)

                    if msg_type == ERROR_INFORMATION or ev in (
                        EVENT_ConnectionFailed,
                        EVENT_SessionFailed,
                    ):
                        raise RuntimeError(
                            f"豆包服务端返回错误: msg_type={msg_type}, event={ev}"
                        )

                    if msg_type == AUDIO_ONLY_RESPONSE or ev == EVENT_TTSResponse:
                        if not first_packet_sent:
                            first_packet_sent = True
                            self.tts_audio_queue.put(
                                (
                                    SentenceType.FIRST,
                                    None,
                                    original_text,
                                    getattr(self, "current_sentence_id", None),
                                )
                            )
                        sid_len = int.from_bytes(msg[8:12], "big", signed=True)
                        p_offset = 12 + sid_len
                        p_len = int.from_bytes(
                            msg[p_offset : p_offset + 4], "big", signed=True
                        )
                        payload = msg[p_offset + 4 : p_offset + 4 + p_len]
                        if payload and opus_handler:
                            self.opus_encoder.encode_pcm_to_opus_stream(
                                payload, end_of_stream=False, callback=opus_handler
                            )
                    elif ev == EVENT_TTSSentenceEnd or ev == EVENT_SessionFinished:
                        if opus_handler:
                            self.opus_encoder.encode_pcm_to_opus_stream(
                                b"", end_of_stream=True, callback=opus_handler
                            )
                        if ev == EVENT_SessionFinished:
                            break

                if aborted:
                    # 本会话还没收完，连接里会残留帧；关掉，下一句重新建连
                    await self._drop_ws()
                    logger.bind(tag=TAG).info(f"语音被打断，已丢弃该长连接: {original_text}")
                    return
                logger.bind(tag=TAG).info(
                    f"语音生成成功: {original_text}，重试{2 - max_repeat_time}次"
                )
                return

            except Exception as e:
                logger.bind(tag=TAG).warning(
                    f"豆包TTS单句生成失败{2 - max_repeat_time + 1}次: {original_text}，错误: {e}"
                )
                if self.ws:
                    try:
                        await self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                max_repeat_time -= 1
                if max_repeat_time > 0:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2

        logger.bind(tag=TAG).error(
            f"语音生成失败: {original_text}，已放弃该句，不阻塞后续句子"
        )

    def to_tts_stream(
        self, text: str, opus_handler: Callable[[bytes], None] = None
    ) -> None:
        """覆写 to_tts_stream：收到音频帧立刻 opus 编码并推 tts_audio_queue"""
        original_text = strip_control_tags(text)
        text = MarkdownCleaner.clean_markdown(original_text)
        if self._correct_words_pattern:
            text = self._correct_words_pattern.sub(
                lambda m: self.correct_words[m.group(0)], text
            )
        if not text.strip():
            return

        try:
            future = asyncio.run_coroutine_threadsafe(
                self._stream_speech(text, original_text, opus_handler), self.conn.loop
            )
            future.result()
        except Exception as e:
            logger.bind(tag=TAG).error(f"to_tts_stream 执行异常: {e}")

    async def text_to_speak(self, text, output_file):
        """非流式回退接口（若系统其他组件请求落盘或获取完整音频时使用）"""
        clean_text = MarkdownCleaner.clean_markdown(strip_control_tags(text))
        if self._correct_words_pattern:
            clean_text = self._correct_words_pattern.sub(
                lambda m: self.correct_words[m.group(0)], clean_text
            )
        if not clean_text.strip():
            return None

        scene, context_texts, speech_rate, pitch = self._settle_scene_and_params()
        try:
            from core.utils.autonomous_state import get_state_manager
            voice_context = get_state_manager().create_voice_context(
                scene=scene,
                context_texts=context_texts,
                speech_rate=speech_rate,
                pitch=pitch,
                fallback_speaker=self.speaker,
            )
        except Exception:
            from core.utils.autonomous_state import VoiceProfileContext
            voice_context = VoiceProfileContext(
                speaker=self.speaker,
                context_texts=tuple(context_texts) if context_texts else None,
                speech_rate=speech_rate,
                pitch=pitch,
                scene=scene,
            )

        if voice_context.speaker == "multi_male_jamie_v3_uranus_bigtts":
            pcm = b"".join([chunk async for chunk in self._jamie_pcm(clean_text, voice_context)])
            if not output_file:
                return pcm
            with wave.open(output_file, "wb") as wf:
                wf.setparams((1, 2, self.sample_rate, 0, "NONE", "not compressed"))
                wf.writeframes(pcm)
            return output_file

        session_id = str(uuid.uuid4())
        ws = await self._get_or_create_ws()

        req_params = {
            "speaker": voice_context.speaker,
            "audio_params": {
                "format": self.format,
                "sample_rate": self.sample_rate,
                "speech_rate": voice_context.speech_rate,
            },
            "speech_rate": voice_context.speech_rate,
            "post_process": {"pitch": voice_context.pitch},
        }
        if voice_context.context_texts:
            req_params["context_texts"] = list(voice_context.context_texts)

        s_payload = {
            "user": {"uid": "xiaozhi_user"},
            "event": EVENT_StartSession,
            "namespace": "BidirectionalTTS",
            "req_params": req_params,
        }
        await ws.send(make_packet(EVENT_StartSession, session_id, s_payload))
        await self._await_session_started(ws)

        t_payload = {
            "user": {"uid": "xiaozhi_user"},
            "event": EVENT_TaskRequest,
            "namespace": "BidirectionalTTS",
            "req_params": {
                "text": clean_text,
                "speaker": voice_context.speaker,
                "audio_params": {
                    "format": self.format,
                    "sample_rate": self.sample_rate,
                },
            },
        }
        await ws.send(make_packet(EVENT_TaskRequest, session_id, t_payload))
        await ws.send(make_packet(EVENT_FinishSession, session_id, {}))

        pcm_chunks = []
        while True:
            msg = await asyncio.wait_for(ws.recv(), timeout=8.0)
            msg_type = (msg[1] >> 4) & 0x0F
            ev = int.from_bytes(msg[4:8], "big", signed=True)
            if msg_type == AUDIO_ONLY_RESPONSE or ev == EVENT_TTSResponse:
                sid_len = int.from_bytes(msg[8:12], "big", signed=True)
                p_offset = 12 + sid_len
                p_len = int.from_bytes(
                    msg[p_offset : p_offset + 4], "big", signed=True
                )
                payload = msg[p_offset + 4 : p_offset + 4 + p_len]
                if payload:
                    pcm_chunks.append(payload)
            elif ev == EVENT_SessionFinished:
                break

        full_pcm = b"".join(pcm_chunks)
        if output_file:
            with wave.open(output_file, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(self.sample_rate)
                wf.writeframes(full_pcm)
            return output_file
        return full_pcm

    async def close(self):
        """资源释放"""
        if self.ws:
            try:
                if is_ws_open(self.ws):
                    finish_pkt = make_packet(EVENT_FinishConnection, None, {})
                    await self.ws.send(finish_pkt)
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
        await super().close()
