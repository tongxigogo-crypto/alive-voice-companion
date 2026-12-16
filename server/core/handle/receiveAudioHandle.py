import time
import json
import asyncio
import re
import uuid
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.util import audio_to_data, remove_punctuation_and_length
from core.handle.abortHandle import handleAbortMessage
from core.handle.intentHandler import handle_user_intent
from core.utils.output_counter import check_device_output_limit
from core.handle.sendAudioHandle import send_stt_message, SentenceType
from core.utils.memory_obsidian import record_bystander_event
from core.utils.voiceprint_provider import format_guest_label
from core.utils.autonomous_state import SourceSnapshot, ExecutionSource

TAG = __name__

# 唤醒词同音兼容正则（阿美伴学版；保留旧“小肥鱼”同音误识兼容，过渡期用）
WAKE_NAME_RE = re.compile(r"(小[肥飞菲非学][鱼雨于]?|阿美|阿梅)")
# 搭理模式开启/关闭正则（仅老大声纹可触发）
SOCIAL_OFF_RE = re.compile(
    r"(别|不用|不要|停止)(再)?(搭理|理)(他|她|他们|其他人|大家|客人|了)|((关闭|退出)(搭理|对外|社交|待客)模式)|只听我(的|说话)"
)
SOCIAL_ON_RE = re.compile(
    r"(?<!别)(?<!不用)(?<!不要)(?<!停止)(?:(?:帮我)?(?:搭理|理一下|会会|怼一下|怼|招待)(?:一下)?(?:他|她|他们|其他人|大家|客人|老婆|媳妇|闺女|女儿)|陪(?:他|她|他们|其他人|大家|客人|老婆|媳妇|闺女|女儿).*?聊|(?:开启|打开|进入)(?:搭理|对外|社交|待客)模式)"
)
# 防御指令：老大下令全员静默/解除静默（仅老大声纹触发）
DEFENSE_MUTE_RE = re.compile(
    r"(不要再?参与聊天|别聊了|不用接话|你们聊你们的|安静|闭嘴|别插嘴|别说话了)"
)
DEFENSE_UNMUTE_RE = re.compile(
    r"(可以(聊了|说话了|聊吧)|继续(聊|说)?|开启搭理模式|接着说|解除静默)"
)

# 旁人议论机器人主动接话正则
ROBOT_MENTION_RE = re.compile(r"(机器人|小肥鱼|阿美)")
ROBOT_COMMENT_RE = re.compile(r"(有意思|好玩|可爱|厉害|聪明|什么|怎么|多少钱|哪买|干啥|干嘛)")


async def handleAudioMessage(conn: "ConnectionHandler", pcm_frame):
    # 当前片段是否有人说话
    have_voice = conn.vad.is_vad(conn, pcm_frame)
    # 如果设备刚刚被唤醒，短暂忽略VAD检测
    if hasattr(conn, "just_woken_up") and conn.just_woken_up:
        have_voice = False
        # 设置一个短暂延迟后恢复VAD检测
        if not hasattr(conn, "vad_resume_task") or conn.vad_resume_task.done():
            conn.vad_resume_task = asyncio.create_task(resume_vad_detection(conn))
        return
    # 检测到人声时更新最后活动时间，并在播放中实时打断（不重叠）
    if have_voice:
        conn.last_voice_ts = time.time()
        if conn.client_is_speaking and conn.client_listen_mode != "manual":
            await handleAbortMessage(conn)
    # 设备长时间空闲检测，用于say goodbye
    await no_voice_close_connect(conn, have_voice)
    # 接收音频
    await conn.asr.receive_audio(conn, pcm_frame, have_voice)


async def resume_vad_detection(conn: "ConnectionHandler"):
    # 等待2秒后恢复VAD检测
    await asyncio.sleep(2)
    conn.just_woken_up = False


async def startToChat(conn: "ConnectionHandler", text):
    # 彻底解析提取纯 ASR 原始文本与说话人信息（专供落盘与事件流）
    speaker_name = None
    asr_raw_text = text
    conn.last_asr_emotion = None

    try:
        cur_text = text
        for _ in range(3):
            if not isinstance(cur_text, str):
                break
            trimmed = cur_text.strip()
            if (trimmed.startswith("{") and trimmed.endswith("}")) or (
                trimmed.startswith("[") and trimmed.endswith("]")
            ):
                data = json.loads(trimmed)
                if isinstance(data, dict):
                    if "speaker" in data and not speaker_name:
                        speaker_name = data["speaker"]
                        conn.logger.bind(tag=TAG).info(f"解析到说话人信息: {speaker_name}")
                    if "raw_emotion" in data and not conn.last_asr_emotion:
                        conn.last_asr_emotion = data["raw_emotion"]
                    elif "emotion" in data and not conn.last_asr_emotion:
                        conn.last_asr_emotion = data["emotion"]
                    if "content" in data:
                        cur_text = data["content"]
                        continue
            break
        asr_raw_text = str(cur_text).strip()
    except Exception as e:
        conn.logger.bind(tag=TAG).warning(f"解析 ASR 输入异常: {e}")
        asr_raw_text = str(text).strip()

    # 兜底正则：若文本内嵌有 {"content": "..."}，强制剥出纯正文
    if '{"content"' in asr_raw_text:
        m = re.search(r'\{"content":\s*"([^"]+)"', asr_raw_text)
        if m:
            asr_raw_text = m.group(1).strip()

    # 多人社交旁听与搭理模式三路分流器
    vp_cfg = conn.config.get("voiceprint", {})
    master_name = vp_cfg.get("master_name", "老大")
    is_master = (speaker_name == master_name)

    # prompt 前缀仅供传给 LLM 时临时组装，绝不污染 asr_raw_text 与 conn.last_user_text
    llm_query = asr_raw_text

    # 无论谁说话，都更新最后听到说话的时间
    conn.last_voice_ts = time.time()
    conn.last_speaker_is_master = is_master

    # 建立不可被模型参数篡改的本轮执行来源快照与独立回合ID
    turn_id = f"turn_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    if is_master:
        turn_snapshot = SourceSnapshot(
            source=ExecutionSource.MASTER,
            session_id=getattr(conn, "session_id", ""),
            speaker_label=master_name,
            turn_id=turn_id,
        )
    else:
        turn_snapshot = SourceSnapshot(
            source=ExecutionSource.BYSTANDER,
            session_id=getattr(conn, "session_id", ""),
            speaker_label=speaker_name or "旁人",
            turn_id=turn_id,
        )
    conn.current_turn_id = turn_id
    conn.current_source_snapshot = turn_snapshot
    if not hasattr(conn, "turn_source_snapshots"):
        conn.turn_source_snapshots = {}
    conn.turn_source_snapshots[turn_id] = turn_snapshot

    # 关键：只有老大说话（声纹通过），才解除收敛、探查计数归零，并刷新【单边触发锁】的计时基准
    if is_master:
        conn.last_master_ts = time.time()
        if hasattr(conn, "record_master_activity"):
            conn.record_master_activity(conn.last_master_ts)
        conn.bystander_session_until = 0.0  # 老大开口，立即结束旁人临时对话窗口
        conn.bystander_speaker = None
        conn.is_approved_turn = True
        if getattr(conn, "proactive_muted", False) or getattr(conn, "probe_count", 0) > 0:
            conn.logger.bind(tag=TAG).info("🔊 [主动搭话] 老大开口回应，解除收敛静默，probe_count 归零")
        conn.proactive_muted = False
        conn.probe_count = 0

    # 1. 若为老大本人 (speaker_name == master_name)：
    if is_master:
        if DEFENSE_MUTE_RE.search(asr_raw_text):
            conn.bystander_silenced = True
            conn.bystander_session_until = 0.0
            conn.bystander_speaker = None
            conn.logger.bind(tag=TAG).info("🤐 [防御指令] 老大下令全员静默，旁人一律闭麦")
            llm_query = f"[系统状态：老大下令全员静默，旁人一律闭麦。你机敏干脆地回应老大一句即可]: {asr_raw_text}"
        elif DEFENSE_UNMUTE_RE.search(asr_raw_text):
            conn.bystander_silenced = False
            conn.logger.bind(tag=TAG).info("🔓 [防御指令] 老大解除静默，旁人接待恢复正常")
            llm_query = f"[系统状态：老大已解除静默，允许按既定规则接待旁人]: {asr_raw_text}"
        elif SOCIAL_OFF_RE.search(asr_raw_text):
            conn.social_mode = False
            conn.social_mode_until = 0.0
            conn.logger.bind(tag=TAG).info("🔒 [搭理模式] 老大下令关闭对外搭理模式")
            llm_query = f"[系统状态：老大已下令关闭搭理模式，切回只认老大的认主嘴替人设]: {asr_raw_text}"
        elif SOCIAL_ON_RE.search(asr_raw_text):
            conn.social_mode = True
            conn.social_mode_until = time.time() + 600  # 默认 10 分钟有效
            conn.logger.bind(tag=TAG).info("🔓 [搭理模式] 老大下令开启对外搭理模式 (TTL=600s)")
            llm_query = f"[系统状态：老大已下令开启对外搭理模式，授权你用阿美阳光机敏的性格会会其他人]: {asr_raw_text}"

        # 检查是否需要挂载滑动旁听缓冲池
        if hasattr(conn, "ambient_buffer") and conn.ambient_buffer:
            now_ts = time.time()
            # 过滤 5 分钟以内的记录
            valid_ambient = [item for item in conn.ambient_buffer if now_ts - item["ts"] <= 300]
            conn.ambient_buffer.clear()
            if valid_ambient:
                conn._last_popped_ambient = valid_ambient
                ambient_lines = "\n".join(
                    [f"- {item['time']} [{format_guest_label(item['speaker'])}]: {item['text']}" for item in valid_ambient]
                )
                ambient_block = (
                    f"[现场旁听记录（以下是刚才旁人在旁边说的话及声纹熟悉度档案，仅供你了解现场来龙去脉，切勿逐条回复，你只需针对最后【{master_name}】本人的话回应，用阿美的方式自然接住或轻轻帮腔）]\n"
                    f"{ambient_lines}\n\n"
                )
                llm_query = f"{ambient_block}[{master_name}]: {asr_raw_text}"

    # 2. 若非老大本人 (speaker_name != master_name)：
    else:
        clean_len, _ = remove_punctuation_and_length(asr_raw_text)
        if clean_len < 2:
            conn.logger.bind(tag=TAG).debug(f"丢弃旁人碎音/杂音 (长度 {clean_len}): {asr_raw_text}")
            return  # 过滤单字碎音/杂音

        current_speaker_tag = speaker_name or "旁人"

        # 0. 防御指令生效中：旁人一律彻底静默（0 LLM 调用，仅静默记录）
        if getattr(conn, "bystander_silenced", False):
            conn.last_speaker_is_master = False
            record_bystander_event(
                speaker=current_speaker_tag,
                text=asr_raw_text,
                emotion=getattr(conn, "last_asr_emotion", ""),
            )
            conn.logger.bind(tag=TAG).info(
                f"🤐 [防御静默拦截] 老大已设静默，【{current_speaker_tag}】发言被阻断（不调LLM）: {asr_raw_text}"
            )
            return

        is_calling_name = bool(WAKE_NAME_RE.search(asr_raw_text)) and clean_len >= 3
        speaker_label = format_guest_label(speaker_name)
        now_ts = time.time()
        in_bystander_session = now_ts < getattr(conn, "bystander_session_until", 0.0)

        # 旁人议论判定：提到机器人/阿美 + 评价词 + 2分钟冷却 + 3分钟内老大在场
        last_robot_comment = getattr(conn, "last_robot_comment_ts", 0.0)
        last_master_spoken = getattr(conn, "last_master_ts", 0.0)
        is_talking_about_me = (
            bool(ROBOT_MENTION_RE.search(asr_raw_text))
            and bool(ROBOT_COMMENT_RE.search(asr_raw_text))
            and (now_ts - last_robot_comment > 120.0)
            and (now_ts - last_master_spoken <= 180.0)
        )

        if is_calling_name:
            # 分支 B1：旁人当面喊阿美名字 -> 开启/刷新 35 秒持续对话窗口
            conn.last_speaker_is_master = False
            conn.bystander_session_until = now_ts + 35.0
            conn.bystander_speaker = speaker_name
            conn.is_approved_turn = True
            conn.logger.bind(tag=TAG).info(
                f"🔔 [呼名放行] 【{speaker_label}】当面呼唤阿美 (开启35s持续对话窗口): {asr_raw_text}"
            )
            llm_query = f"[{speaker_label}（非老大，当面呼唤了你的名字开启对话。请结合声纹熟悉度，用阿美阳光机敏的性格自然回应，简洁友好）]: {asr_raw_text}"
        elif in_bystander_session:
            # 分支 B2：旁人处于有效交互窗口内 -> 后续对话继续回应，并自动续期 35 秒
            conn.last_speaker_is_master = False
            conn.bystander_session_until = now_ts + 35.0
            conn.is_approved_turn = True
            conn.logger.bind(tag=TAG).info(
                f"💬 [旁人持续对话] 【{speaker_label}】处于有效交互窗口内 (续期35s): {asr_raw_text}"
            )
            llm_query = f"[{speaker_label}（非老大，正在与你多轮持续对话中。请结合声纹熟悉度，用阿美阳光机敏的性格简明回应）]: {asr_raw_text}"
        elif is_talking_about_me:
            # 分支 B3：旁人议论机器人（未喊名字），单次机敏接话（不开启35s窗口，防多轮话痨）
            conn.last_speaker_is_master = False
            conn.last_robot_comment_ts = now_ts
            conn.is_approved_turn = True
            conn.logger.bind(tag=TAG).info(
                f"🤖 [旁人议论接话] 【{speaker_label}】正在议论机器人 (2min冷却OK, 老大3min在场OK): {asr_raw_text}"
            )
            llm_query = f"[{speaker_label}（非老大，正在议论你。请用阿美式机敏俏皮接一句，10–20 字，说完就停，绝不多聊）]: {asr_raw_text}"
        else:
            # 旁人未喊阿美名字且不在对话窗口内：一律静默旁听记账，绝不出声回答
            conn.last_speaker_is_master = False
            # 分支 A：默认静默旁听 -> 进旁听缓冲池 + 异步落盘事件流 + 0 LLM 调用直接返回
            if not hasattr(conn, "ambient_buffer"):
                conn.ambient_buffer = deque(maxlen=6)
            current_speaker_tag = speaker_name or "旁人"
            conn.ambient_buffer.append({
                "time": time.strftime("%H:%M"),
                "speaker": current_speaker_tag,
                "text": asr_raw_text,
                "ts": time.time(),
            })
            record_bystander_event(
                speaker=current_speaker_tag,
                text=asr_raw_text,
                emotion=getattr(conn, "last_asr_emotion", ""),
            )
            conn.logger.bind(tag=TAG).info(
                f"👂 [静默旁听记账] 已记录【{current_speaker_tag}】发言进上下文与事件流（不调LLM）: {asr_raw_text}"
            )
            return

    # 确定要处理并进入聊天：保存纯 ASR 文本供落盘与元数据归档，彻底杜绝提示词外溢与串台覆写
    conn.last_user_text = asr_raw_text
    conn.current_speaker = speaker_name if speaker_name else None

    if conn.need_bind:
        await check_bind_device(conn)
        return

    # 如果当日的输出字数大于限定的字数
    if conn.max_output_size > 0:
        if check_device_output_limit(
            conn.headers.get("device-id"), conn.max_output_size
        ):
            await max_out_size(conn)
            return

    # manual 模式下不打断正在播放的内容
    if conn.client_is_speaking and conn.client_listen_mode != "manual":
        await handleAbortMessage(conn)

    # 首先进行意图分析，使用实际文本内容，显式传递本轮已锁定的不可变来源快照与回合ID
    intent_handled = await handle_user_intent(
        conn, asr_raw_text, source_snapshot=turn_snapshot, turn_id=turn_id
    )

    if intent_handled:
        # 如果意图已被处理，不再进行聊天
        return

    # 意图未被处理，继续常规聊天流程，使用实际文本内容展示
    await send_stt_message(conn, asr_raw_text)

    # 准备开始新会话
    conn.client_abort = False

    # 仅传给 LLM 时使用带临时提示词包装的 llm_query，固定并传递本回合ID与来源快照，防插话覆盖
    conn.executor.submit(conn.chat, llm_query, 0, turn_id, turn_snapshot, asr_raw_text)


async def no_voice_close_connect(conn: "ConnectionHandler", have_voice):
    if have_voice:
        conn.last_activity_time = time.time() * 1000
        return
    # 只有在已经初始化过时间戳的情况下才进行超时检查
    if conn.last_activity_time > 0.0:
        no_voice_time = time.time() * 1000 - conn.last_activity_time
        close_connection_no_voice_time = int(
            conn.config.get("close_connection_no_voice_time", 120)
        )
        if (
            not conn.close_after_chat
            and no_voice_time > 1000 * close_connection_no_voice_time
        ):
            conn.close_after_chat = True
            conn.client_abort = False
            end_prompt = conn.config.get("end_prompt", {})
            if end_prompt and end_prompt.get("enable", True) is False:
                conn.logger.bind(tag=TAG).info("结束对话，无需发送结束提示语")
                await conn.close()
                return
            prompt = end_prompt.get("prompt")
            if not prompt:
                prompt = "请你以```时间过得真快```未来头，用富有感情、依依不舍的话来结束这场对话吧。！"
            await startToChat(conn, prompt)


async def max_out_size(conn: "ConnectionHandler"):
    # 播放超出最大输出字数的提示
    conn.client_abort = False
    text = "不好意思，我现在有点事情要忙，明天这个时候我们再聊，约好了哦！明天不见不散，拜拜！"
    await send_stt_message(conn, text)
    file_path = "config/assets/max_output_size.wav"
    opus_packets = await audio_to_data(file_path)
    conn.tts.tts_audio_queue.put((SentenceType.LAST, opus_packets, text))
    conn.close_after_chat = True


async def check_bind_device(conn: "ConnectionHandler"):
    if conn.bind_code:
        # 确保bind_code是6位数字
        if len(conn.bind_code) != 6:
            conn.logger.bind(tag=TAG).error(f"无效的绑定码格式: {conn.bind_code}")
            text = "绑定码格式错误，请检查配置。"
            await send_stt_message(conn, text)
            return

        text = f"请登录控制面板，输入{conn.bind_code}，绑定设备。"
        await send_stt_message(conn, text)

        # 播放提示音
        music_path = "config/assets/bind_code.wav"
        opus_packets = await audio_to_data(music_path)
        conn.tts.tts_audio_queue.put((SentenceType.FIRST, opus_packets, text))

        # 逐个播放数字
        for i in range(6):  # 确保只播放6位数字
            try:
                digit = conn.bind_code[i]
                num_path = f"config/assets/bind_code/{digit}.wav"
                num_packets = await audio_to_data(num_path)
                conn.tts.tts_audio_queue.put((SentenceType.MIDDLE, num_packets, None))
            except Exception as e:
                conn.logger.bind(tag=TAG).error(f"播放数字音频失败: {e}")
                continue
        conn.tts.tts_audio_queue.put((SentenceType.LAST, [], None))
    else:
        # 播放未绑定提示
        conn.client_abort = False
        text = f"没有找到该设备的版本信息，请正确配置 OTA地址，然后重新编译固件。"
        await send_stt_message(conn, text)
        music_path = "config/assets/bind_not_found.wav"
        opus_packets = await audio_to_data(music_path)
        conn.tts.tts_audio_queue.put((SentenceType.LAST, opus_packets, text))
