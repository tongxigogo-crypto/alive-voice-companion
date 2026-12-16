import json
import time
import asyncio
import opuslib_next
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils import textUtils
from core.utils.util import audio_to_data
from core.providers.tts.dto.dto import SentenceType
from core.utils.audioRateController import AudioRateController

TAG = __name__
# 音频帧时长（毫秒）
AUDIO_FRAME_DURATION = 60
# 预缓冲包数量，直接发送以减少延迟
PRE_BUFFER_COUNT = 5


async def sendAudioMessage(conn: "ConnectionHandler", sentenceType, audios, text, sentence_id=None):
    target_sid = sentence_id or getattr(conn, "sentence_id", None)

    # 1. 跳过旧句子残留音频：若该旧主动句此前处于 pending 且未发，收敛为 aborted
    if sentence_id is not None and sentence_id != getattr(conn, "sentence_id", None):
        if sentence_id in getattr(conn, "proactive_sentence_ids", set()):
            if hasattr(conn, "mark_proactive_sentence_cancelled"):
                conn.mark_proactive_sentence_cancelled(sentence_id)
            if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(sentence_id) == "pending":
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(sentence_id, "aborted")
        return

    # 2. 检查是否已被打断：打断状态下绝不向网络发送任何新消息（含 sentence_start），未发句收敛为 aborted
    if getattr(conn, "client_abort", False):
        if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
            if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(target_sid, "aborted")
        return

    # 3. 检查当前句是否已被标记为 aborted/cancelled 或处于全局暂停状态或属于旧代次：已中止/取消的主动句不再发送任何网络消息
    if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
        from core.utils.autonomous_state import get_state_manager
        mgr = get_state_manager()
        task_gen = getattr(conn, "proactive_sentence_generations", {}).get(target_sid)
        is_stale_generation = (isinstance(task_gen, int) and task_gen < mgr.get_generation())
        is_paused = mgr.is_paused() or not mgr.check_permission("P6_schedule_activity")
        if (
            is_paused
            or is_stale_generation
            or (hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "aborted")
            or (hasattr(conn, "is_proactive_cancelled") and conn.is_proactive_cancelled(target_sid))
            or target_sid in getattr(conn, "_cancelled_proactive_sentences", set())
        ):
            if is_paused or is_stale_generation:
                if hasattr(conn, "mark_proactive_sentence_cancelled"):
                    conn.mark_proactive_sentence_cancelled(target_sid)
                elif hasattr(conn, "_cancelled_proactive_sentences"):
                    conn._cancelled_proactive_sentences.add(target_sid)
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(target_sid, "aborted")
                if hasattr(conn, "_pending_proactive_texts") and target_sid in conn._pending_proactive_texts:
                    conn._pending_proactive_texts.pop(target_sid, None)
            return

    if conn.tts.tts_audio_first_sentence:
        conn.logger.bind(tag=TAG).info(f"发送第一段语音: {text}")
        conn.tts.tts_audio_first_sentence = False

    try:
        if sentenceType == SentenceType.FIRST:
            # 同一句子的后续消息加入流控队列，其他情况立即发送
            if (
                hasattr(conn, "audio_rate_controller")
                and conn.audio_rate_controller
                and getattr(conn, "audio_flow_control", {}).get("sentence_id")
                == conn.sentence_id
            ):
                conn.audio_rate_controller.add_message(
                    lambda: send_tts_message(conn, "sentence_start", text)
                )
            else:
                # 新句子或流控器未初始化，立即发送
                await send_tts_message(conn, "sentence_start", text)

        await sendAudio(conn, audios, sentence_id=target_sid)

        # 发送句子开始消息
        if sentenceType is not SentenceType.MIDDLE:
            conn.logger.bind(tag=TAG).info(f"发送音频消息: {sentenceType}, {text}")

        # 发送结束消息（如果是最后一个文本）
        # 通话需要维持speaking状态，且必须严格属于当前活跃回合才允许发送 stop，绝不误停切入的新回合
        if not conn.calling and sentenceType == SentenceType.LAST:
            if target_sid is None or getattr(conn, "sentence_id", None) == target_sid:
                await send_tts_message(conn, "stop", None, sentence_id=target_sid)
                if conn.close_after_chat:
                    await conn.close()

        if sentenceType == SentenceType.LAST:
            # 到达收尾时若仍为 pending（零音频帧实际网络发送），自动标记中止
            if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
                if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                    if hasattr(conn, "set_proactive_status"):
                        conn.set_proactive_status(target_sid, "aborted")
    except Exception:
        if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
            if hasattr(conn, "set_proactive_status"):
                conn.set_proactive_status(target_sid, "aborted")
        raise


async def _wait_for_audio_completion(conn: "ConnectionHandler", sentence_id=None):
    """
    等待音频队列清空并等待预缓冲包播放完成

    Args:
        conn: 连接对象
        sentence_id: 可选的句子ID
    """
    if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
        rate_controller = conn.audio_rate_controller
        send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
        conn.logger.bind(tag=TAG).debug(
            f"等待音频发送完成，队列中还有 {len(rate_controller.queue)} 个包"
        )
        if sentence_id and hasattr(rate_controller, "wait_for_sentence"):
            await rate_controller.wait_for_sentence(sentence_id)
        else:
            await rate_controller.queue_empty_event.wait()

        if send_delay_ms > 0:
            # 自定义节奏：等待最后帧在客户端播放完成
            playback_time = 2 * rate_controller.interval_ms / 1000.0
        else:
            # 默认节奏：前 N 帧预缓冲已直接发出，需要等待它们播放完成
            playback_time = (PRE_BUFFER_COUNT + 2) * rate_controller.interval_ms / 1000.0
        await asyncio.sleep(playback_time)

        conn.logger.bind(tag=TAG).debug("音频发送完成")


async def _send_to_mqtt_gateway(
    conn: "ConnectionHandler", opus_packet, timestamp, sequence
):
    """
    发送带16字节头部的opus数据包给mqtt_gateway，同时缓存音频用于AEC处理
    Args:
        conn: 连接对象
        opus_packet: opus数据包
        timestamp: 时间戳
        sequence: 序列号
    """
    # 如果启用了服务端AEC，缓存PCM数据用于后续AEC处理
    if conn.client_aec and timestamp > 0:
        if not hasattr(conn, "aec_audio_cache"):
            conn.aec_audio_cache = {}
            conn.aec_audio_cache_time = {}
            conn._send_opus_decoder = opuslib_next.Decoder(16000, 1)
        # 解码opus为PCM后缓存
        pcm_data = conn._send_opus_decoder.decode(bytes(opus_packet), 960)
        conn.aec_audio_cache[timestamp] = bytes(pcm_data)
        conn.aec_audio_cache_time[timestamp] = time.time()

    # 为opus数据包添加16字节头部
    header = bytearray(16)
    header[0] = 1  # type
    header[2:4] = len(opus_packet).to_bytes(2, "big")  # payload length
    header[4:8] = sequence.to_bytes(4, "big")  # sequence
    header[8:12] = timestamp.to_bytes(4, "big")  # 时间戳
    header[12:16] = len(opus_packet).to_bytes(4, "big")  # opus长度

    # 发送包含头部的完整数据包
    complete_packet = bytes(header) + opus_packet
    await conn.websocket.send(complete_packet)


async def sendAudio(
    conn: "ConnectionHandler", audios, frame_duration=AUDIO_FRAME_DURATION, sentence_id=None
):
    """
    发送音频包，使用 AudioRateController 进行精确的流量控制

    Args:
        conn: 连接对象
        audios: 单个opus包(bytes) 或 opus包列表
        frame_duration: 帧时长（毫秒），默认使用全局常量AUDIO_FRAME_DURATION
        sentence_id: 句子ID
    """
    if audios is None or len(audios) == 0:
        return

    target_sid = sentence_id or getattr(conn, "sentence_id", None)
    if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
        from core.utils.autonomous_state import get_state_manager
        mgr = get_state_manager()
        task_gen = getattr(conn, "proactive_sentence_generations", {}).get(target_sid)
        is_stale_generation = (isinstance(task_gen, int) and task_gen < mgr.get_generation())
        if (
            mgr.is_paused()
            or is_stale_generation
            or not mgr.check_permission("P6_schedule_activity")
            or (hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "aborted")
            or (hasattr(conn, "is_proactive_cancelled") and conn.is_proactive_cancelled(target_sid))
            or target_sid in getattr(conn, "_cancelled_proactive_sentences", set())
        ):
            return
    send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
    is_single_packet = isinstance(audios, bytes)

    # 初始化或获取 RateController
    rate_controller, flow_control = _get_or_create_rate_controller(
        conn, frame_duration, is_single_packet, send_delay_ms, sentence_id=target_sid
    )

    # 统一转换为列表处理
    audio_list = [audios] if is_single_packet else audios

    # 发送音频包
    await _send_audio_with_rate_control(
        conn, audio_list, rate_controller, flow_control, send_delay_ms, sentence_id=target_sid
    )


def _get_or_create_rate_controller(
    conn: "ConnectionHandler", frame_duration, is_single_packet, send_delay_ms=0, sentence_id=None
):
    """
    获取或创建 RateController 和 flow_control

    Args:
        conn: 连接对象
        frame_duration: 帧时长
        is_single_packet: 是否单包模式（True: TTS流式单包, False: 批量包）
        send_delay_ms: 自定义发送间隔（毫秒）。
        sentence_id: 句子ID

    Returns:
        (rate_controller, flow_control)
    """
    # 检查是否需要重置控制器
    need_reset = False
    current_sid = sentence_id or getattr(conn, "sentence_id", None)

    if not hasattr(conn, "audio_rate_controller"):
        # 控制器不存在，需要创建
        need_reset = True
    else:
        rate_controller = conn.audio_rate_controller

        # 后台发送任务已停止, 则需要重置
        if (
            not rate_controller.pending_send_task
            or rate_controller.pending_send_task.done()
        ):
            need_reset = True
        # 当sentence_id 变化，需要重置
        elif (
            getattr(conn, "audio_flow_control", {}).get("sentence_id")
            != current_sid
        ):
            need_reset = True

    if need_reset:
        # 创建或获取 rate_controller
        if not hasattr(conn, "audio_rate_controller"):
            conn.audio_rate_controller = AudioRateController(
                frame_duration, send_delay=send_delay_ms
            )
        else:
            conn.audio_rate_controller.reset()

        # 初始化 flow_control
        conn.audio_flow_control = {
            "packet_count": 0,
            "sequence": 0,
            "sentence_id": current_sid,
        }

        # 启动后台发送循环
        _start_background_sender(
            conn, conn.audio_rate_controller, conn.audio_flow_control
        )

    return conn.audio_rate_controller, conn.audio_flow_control


def _start_background_sender(conn: "ConnectionHandler", rate_controller, flow_control):
    """
    启动后台发送循环任务

    Args:
        conn: 连接对象
        rate_controller: 速率控制器
        flow_control: 流控状态
    """

    async def send_callback(packet, packet_sentence_id=None):
        target_sid = packet_sentence_id or flow_control.get("sentence_id") or getattr(conn, "sentence_id", None)
        # 检查是否应该中止
        if getattr(conn, "client_abort", False):
            if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
                if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                    if hasattr(conn, "set_proactive_status"):
                        conn.set_proactive_status(target_sid, "aborted")
            raise asyncio.CancelledError("客户端已中止")

        # 检查是否为旧句子残留包：若当前连接已进入新回合，丢弃旧包并收敛状态
        if target_sid is not None and target_sid != getattr(conn, "sentence_id", None):
            if target_sid in getattr(conn, "proactive_sentence_ids", set()):
                if hasattr(conn, "mark_proactive_sentence_cancelled"):
                    conn.mark_proactive_sentence_cancelled(target_sid)
                if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                    if hasattr(conn, "set_proactive_status"):
                        conn.set_proactive_status(target_sid, "aborted")
            return

        # 检查是否已中止或已取消
        if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
            if (
                (hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "aborted")
                or (hasattr(conn, "is_proactive_cancelled") and conn.is_proactive_cancelled(target_sid))
                or target_sid in getattr(conn, "_cancelled_proactive_sentences", set())
            ):
                return
            from core.utils.autonomous_state import get_state_manager
            mgr = get_state_manager()
            from core.utils.autonomous_explorer import is_quiet_hours
            if is_quiet_hours() or mgr.is_paused() or not mgr.check_permission("P6_schedule_activity"):
                if hasattr(conn, "mark_proactive_sentence_cancelled"):
                    conn.mark_proactive_sentence_cancelled(target_sid)
                elif hasattr(conn, "_cancelled_proactive_sentences"):
                    conn._cancelled_proactive_sentences.add(target_sid)
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(target_sid, "aborted")
                if hasattr(conn, "_pending_proactive_texts") and target_sid in conn._pending_proactive_texts:
                    conn._pending_proactive_texts.pop(target_sid, None)
                if hasattr(rate_controller, "stop_sending"):
                    try:
                        rate_controller.stop_sending(sentence_id=target_sid)
                    except TypeError:
                        rate_controller.stop_sending()
                    except Exception:
                        pass
                return

        conn.last_activity_time = time.time() * 1000
        await _do_send_audio(conn, packet, flow_control, sentence_id=target_sid)

    # 使用 start_sending 启动后台循环
    rate_controller.start_sending(send_callback)


async def _send_audio_with_rate_control(
    conn: "ConnectionHandler", audio_list, rate_controller, flow_control, send_delay_ms, sentence_id=None
):
    """
    使用 rate_controller 发送音频包

    Args:
        conn: 连接对象
        audio_list: 音频包列表
        rate_controller: 速率控制器
        flow_control: 流控状态
        send_delay_ms: 自定义发送间隔（毫秒）。
        sentence_id: 句子ID
    """
    target_sid = sentence_id or flow_control.get("sentence_id") or getattr(conn, "sentence_id", None)
    for packet in audio_list:
        if getattr(conn, "client_abort", False):
            if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
                if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                    if hasattr(conn, "set_proactive_status"):
                        conn.set_proactive_status(target_sid, "aborted")
            return

        if target_sid is not None and target_sid != getattr(conn, "sentence_id", None):
            if target_sid in getattr(conn, "proactive_sentence_ids", set()):
                if hasattr(conn, "mark_proactive_sentence_cancelled"):
                    conn.mark_proactive_sentence_cancelled(target_sid)
                if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "pending":
                    if hasattr(conn, "set_proactive_status"):
                        conn.set_proactive_status(target_sid, "aborted")
            return

        if target_sid and target_sid in getattr(conn, "proactive_sentence_ids", set()):
            if (
                (hasattr(conn, "get_proactive_status") and conn.get_proactive_status(target_sid) == "aborted")
                or (hasattr(conn, "is_proactive_cancelled") and conn.is_proactive_cancelled(target_sid))
                or target_sid in getattr(conn, "_cancelled_proactive_sentences", set())
            ):
                return
            from core.utils.autonomous_state import get_state_manager
            mgr = get_state_manager()
            from core.utils.autonomous_explorer import is_quiet_hours
            if is_quiet_hours() or mgr.is_paused() or not mgr.check_permission("P6_schedule_activity"):
                if hasattr(conn, "mark_proactive_sentence_cancelled"):
                    conn.mark_proactive_sentence_cancelled(target_sid)
                elif hasattr(conn, "_cancelled_proactive_sentences"):
                    conn._cancelled_proactive_sentences.add(target_sid)
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(target_sid, "aborted")
                if hasattr(conn, "_pending_proactive_texts") and target_sid in conn._pending_proactive_texts:
                    conn._pending_proactive_texts.pop(target_sid, None)
                if hasattr(rate_controller, "stop_sending"):
                    try:
                        rate_controller.stop_sending(sentence_id=target_sid)
                    except TypeError:
                        rate_controller.stop_sending()
                    except Exception:
                        pass
                return

        conn.last_activity_time = time.time() * 1000

        if send_delay_ms > 0:
            # 自定义节奏模式：所有包入队按 send_delay 发（关闭预缓冲）
            rate_controller.add_audio(packet, target_sid)
        else:
            # 默认节奏模式（60ms/包）：前 N 包预缓冲直接发，后续入队由后台任务按 interval_ms 节奏发
            if flow_control["packet_count"] < PRE_BUFFER_COUNT:
                await _do_send_audio(conn, packet, flow_control, target_sid)
            else:
                rate_controller.add_audio(packet, target_sid)


async def _do_send_audio(conn: "ConnectionHandler", opus_packet, flow_control, sentence_id=None):
    """
    执行实际的音频发送
    """
    packet_index = flow_control.get("packet_count", 0)
    sequence = flow_control.get("sequence", 0)

    sid = sentence_id or flow_control.get("sentence_id") or getattr(conn, "sentence_id", None)

    # 门禁检查：打断、旧句或已中止时，直接拦截并不进行任何网络发送
    if getattr(conn, "client_abort", False):
        if sid and sid in getattr(conn, "proactive_sentence_ids", set()):
            if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(sid) == "pending":
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(sid, "aborted")
        return

    if sid and sid in getattr(conn, "proactive_sentence_ids", set()):
        if (
            (hasattr(conn, "get_proactive_status") and conn.get_proactive_status(sid) == "aborted")
            or (hasattr(conn, "is_proactive_cancelled") and conn.is_proactive_cancelled(sid))
            or sid in getattr(conn, "_cancelled_proactive_sentences", set())
        ):
            return

        from core.utils.autonomous_state import get_state_manager
        mgr = get_state_manager()
        from core.utils.autonomous_explorer import is_quiet_hours
        if is_quiet_hours() or mgr.is_paused() or not mgr.check_permission("P6_schedule_activity"):
            conn.logger.bind(tag=TAG).info(f"音频发送出口门禁拦截：系统已暂停或权限已收回，撤销主动句: {sid}")
            if hasattr(conn, "mark_proactive_sentence_cancelled"):
                conn.mark_proactive_sentence_cancelled(sid)
            elif hasattr(conn, "_cancelled_proactive_sentences"):
                conn._cancelled_proactive_sentences.add(sid)
            if hasattr(conn, "set_proactive_status"):
                conn.set_proactive_status(sid, "aborted")
            if hasattr(conn, "_pending_proactive_texts") and sid in conn._pending_proactive_texts:
                conn._pending_proactive_texts.pop(sid, None)
            if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
                try:
                    conn.audio_rate_controller.stop_sending(sentence_id=sid)
                except TypeError:
                    conn.audio_rate_controller.stop_sending()
                except Exception:
                    pass
            return

        if sid != getattr(conn, "sentence_id", None):
            if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(sid) == "pending":
                if hasattr(conn, "set_proactive_status"):
                    conn.set_proactive_status(sid, "aborted")
            return

    conn.logger.bind(tag=TAG).info(f"[音频帧] {len(opus_packet)} bytes, sentence_id={sid}")

    try:
        if conn.conn_from_mqtt_gateway:
            # 计算时间戳（基于播放位置）
            start_time = time.time()
            timestamp = int(start_time * 1000) % (2**32)
            await _send_to_mqtt_gateway(conn, opus_packet, timestamp, sequence)
        else:
            # 直接发送opus数据包
            await conn.websocket.send(opus_packet)
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"网络发送音频帧失败: {e}, sentence_id={sid}")
        if sid and sid in getattr(conn, "proactive_sentence_ids", set()):
            if hasattr(conn, "set_proactive_status"):
                conn.set_proactive_status(sid, "aborted")
        raise

    # 更新流控状态
    flow_control["packet_count"] = packet_index + 1
    flow_control["sequence"] = sequence + 1

    # 首个音频帧实际网络发送成功后，确认主动播报状态
    if sid and sid in getattr(conn, "proactive_sentence_ids", set()):
        if hasattr(conn, "on_proactive_audio_sent"):
            conn.on_proactive_audio_sent(sid)


async def send_tts_message(conn: "ConnectionHandler", state, text=None, sentence_id=None):
    """发送 TTS 状态消息"""
    if text is None and state == "sentence_start":
        return
    # 若指定了 sentence_id，且当前连接已切入新回合，绝对禁止向新回合发送旧句的 stop
    if state == "stop" and sentence_id is not None and getattr(conn, "sentence_id", None) != sentence_id:
        return
    message = {"type": "tts", "state": state, "session_id": conn.session_id}
    if text is not None:
        message["text"] = textUtils.check_emoji(text)

    # TTS播放结束
    if state == "stop":
        # 保存当前的 sentence_id，用于后续判断是否是当前轮次
        current_sentence_id = conn.sentence_id
        # 播放提示音
        tts_notify = conn.config.get("enable_stop_tts_notify", False)
        if tts_notify:
            stop_tts_notify_voice = conn.config.get(
                "stop_tts_notify_voice", "config/assets/tts_notify.mp3"
            )
            audios = await audio_to_data(stop_tts_notify_voice, is_opus=True)
            await sendAudio(conn, audios)
        # 等待所有音频包发送完成
        await _wait_for_audio_completion(conn, sentence_id=sentence_id or current_sentence_id)

        # 检查是否是当前轮次
        if current_sentence_id != conn.sentence_id or (sentence_id is not None and conn.sentence_id != sentence_id):
            return

        # 停止音频发送循环（仅在流控器已初始化时调用）
        if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
            try:
                conn.audio_rate_controller.stop_sending(sentence_id=sentence_id or current_sentence_id)
            except TypeError:
                conn.audio_rate_controller.stop_sending()
        conn.clearSpeakStatus()

    # 发送消息到客户端
    await conn.websocket.send(json.dumps(message))

    # TTS stop 之后异步沉淀事件记录到 Obsidian (后台非阻塞队列)
    if state == "stop":
        try:
            from core.utils.memory_obsidian import record_dialogue_event
            record_dialogue_event(conn)
        except Exception as e:
            conn.logger.bind(tag=TAG).warning(f"事件沉淀触发异常: {e}")


async def send_stt_message(conn: "ConnectionHandler", text):
    """发送 STT 状态消息"""
    end_prompt_str = conn.config.get("end_prompt", {}).get("prompt")
    if end_prompt_str and end_prompt_str == text:
        await send_tts_message(conn, "start")
        return

    # 解析JSON格式，提取实际的用户说话内容
    display_text = text
    try:
        # 尝试解析JSON格式
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                # 如果是包含说话人信息的JSON格式，只显示content部分
                display_text = parsed_data["content"]
                # 保存说话人信息到conn对象
                if "speaker" in parsed_data:
                    conn.current_speaker = parsed_data["speaker"]
    except (json.JSONDecodeError, TypeError):
        # 如果不是JSON格式，直接使用原始文本
        display_text = text
    stt_text = textUtils.get_string_no_punctuation_or_emoji(display_text)
    await conn.websocket.send(
        json.dumps({"type": "stt", "text": stt_text, "session_id": conn.session_id})
    )
    await send_tts_message(conn, "start")
    # 发送start消息后客户端状态会处于说话中状态，同步服务端状态
    conn.client_is_speaking = True


async def send_display_message(conn: "ConnectionHandler", text):
    """发送纯显示消息"""
    message = {
        "type": "stt",
        "text": text,
        "session_id": conn.session_id
    }
    await conn.websocket.send(json.dumps(message))
