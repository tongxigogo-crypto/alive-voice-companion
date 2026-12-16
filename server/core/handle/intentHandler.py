import json
import uuid
import asyncio
from typing import TYPE_CHECKING, Optional, Any

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.dialogue import Message
from core.providers.tts.dto.dto import ContentType
from core.handle.helloHandle import checkWakeupWords
from plugins_func.register import Action, ActionResponse
from core.handle.sendAudioHandle import send_stt_message
from core.handle.reportHandle import enqueue_tool_report
from core.utils.util import remove_punctuation_and_length
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType

TAG = __name__


async def handle_user_intent(
    conn: "ConnectionHandler",
    text,
    source_snapshot: Optional[Any] = None,
    turn_id: Optional[str] = None,
):
    # 预处理输入文本，处理可能的JSON格式 (纯同步内存操作)
    try:
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                text = parsed_data["content"]  # 提取content用于意图分析
                conn.current_speaker = parsed_data.get("speaker")  # 保留说话人信息
    except (json.JSONDecodeError, TypeError):
        pass

    # 核心安全保障：必须在第一次异步等待(await)之前，在入口处即刻冻结不可变执行来源快照与独立回合ID
    # 彻底杜绝“意图分析异步等待期间主人插话导致旁人旧请求被登记为主人身份获准执行”的漏洞
    from core.utils.tool_guard import ToolExecutionGuard
    from core.utils.autonomous_state import SourceSnapshot

    frozen_snapshot = ToolExecutionGuard.resolve_source(conn, source_snapshot)
    effective_turn_id = (
        turn_id
        or getattr(frozen_snapshot, "turn_id", None)
        or getattr(conn, "current_turn_id", None)
        or f"intent_{uuid.uuid4().hex[:8]}"
    )
    frozen_snapshot = SourceSnapshot(
        source=frozen_snapshot.source,
        speaker_label=frozen_snapshot.speaker_label,
        session_id=frozen_snapshot.session_id or getattr(conn, "session_id", ""),
        turn_id=effective_turn_id,
        generation=getattr(frozen_snapshot, "generation", 0),
    )
    if not hasattr(conn, "turn_source_snapshots"):
        conn.turn_source_snapshots = {}
    conn.turn_source_snapshots[effective_turn_id] = frozen_snapshot

    initial_turn_id = getattr(conn, "current_turn_id", None)
    initial_sentence_id = getattr(conn, "sentence_id", None)
    initial_last_voice_ts = getattr(conn, "last_voice_ts", 0.0)
    if not isinstance(initial_last_voice_ts, (int, float)):
        initial_last_voice_ts = 0.0
    initial_abort_gen = getattr(conn, "abort_generation", 0)
    if not isinstance(initial_abort_gen, int):
        initial_abort_gen = 0
    initial_last_abort_time = getattr(conn, "last_abort_time", 0.0)
    if not isinstance(initial_last_abort_time, (int, float)):
        initial_last_abort_time = 0.0
    initial_client_abort = getattr(conn, "client_abort", False) is True

    # 检查是否有明确的退出命令
    _, filtered_text = remove_punctuation_and_length(text)
    if await check_direct_exit(conn, filtered_text):
        return True

    # 检查是否是唤醒词
    if await checkWakeupWords(conn, filtered_text):
        return True

    if conn.intent_type == "function_call":
        # 使用支持function calling的聊天方法,不再进行意图分析
        return False
    # 使用LLM进行意图分析
    intent_result = await analyze_intent_with_llm(conn, text)
    if not intent_result:
        return False

    # 核心安全保障：必须在分析返回后、任何状态改写或协议发送前检查原回合归属，过时意图直接退出
    # 绝不可改写当前句子ID、绝不可发送 STT 消息、绝不可清除 client_abort 打断标志
    curr_turn_id = getattr(conn, "current_turn_id", None)
    curr_sentence_id = getattr(conn, "sentence_id", None)
    curr_snap = getattr(conn, "current_source_snapshot", None)
    curr_last_voice_ts = getattr(conn, "last_voice_ts", 0.0)
    if not isinstance(curr_last_voice_ts, (int, float)):
        curr_last_voice_ts = 0.0

    curr_abort_gen = getattr(conn, "abort_generation", 0)
    if not isinstance(curr_abort_gen, int):
        curr_abort_gen = 0
    curr_last_abort_time = getattr(conn, "last_abort_time", 0.0)
    if not isinstance(curr_last_abort_time, (int, float)):
        curr_last_abort_time = 0.0
    curr_client_abort = getattr(conn, "client_abort", False) is True

    # 核心区分：上一句的取消状态 vs 本轮等待期间的新打断
    # handleAbortMessage() 会为上一句设置 client_abort=True；若在等待期间未发生新的打断调用或打断代次递增，
    # 则此残留状态不影响本轮新指令的正常执行。
    is_newly_aborted = (
        (curr_abort_gen > initial_abort_gen)
        or (curr_last_abort_time > initial_last_abort_time)
        or (not initial_client_abort and curr_client_abort)
    )
    curr_client_is_speaking = getattr(conn, "client_is_speaking", False) is True
    is_client_busy = (
        curr_client_is_speaking
        or is_newly_aborted
    )
    turn_changed_during_wait = (
        (isinstance(curr_turn_id, str) and curr_turn_id != effective_turn_id and curr_turn_id != initial_turn_id)
        or (isinstance(curr_sentence_id, str) and curr_sentence_id != initial_sentence_id)
        or (curr_last_voice_ts > initial_last_voice_ts)
    )
    is_master_intent = getattr(frozen_snapshot, "is_master", False) is True

    if is_master_intent:
        is_superseded = is_newly_aborted or turn_changed_during_wait
    else:
        master_intervened = (
            (isinstance(curr_snap, SourceSnapshot) and curr_snap.is_master)
            or (getattr(conn, "last_speaker_is_master", False) is True and (is_client_busy or turn_changed_during_wait))
        )
        is_superseded = is_client_busy or turn_changed_during_wait or master_intervened

    if is_superseded:
        conn.logger.bind(tag=TAG).info(
            f"意图分析返回后检测到回合已变更或已失效 (原回合={effective_turn_id}, 当前回合={curr_turn_id}, newly_aborted={is_newly_aborted})，过时意图直接退出，绝不改写状态或发送协议"
        )
        return True

    # 本轮新意图有效，清除上一句的残留打断状态，并生成本轮独立 sentence_id
    conn.client_abort = False
    conn.sentence_id = str(uuid.uuid4().hex)
    # 处理各种意图，全程显式传递在入口冻结的不可变来源快照与回合ID
    return await process_intent_result(
        conn, intent_result, text, source_snapshot=frozen_snapshot, turn_id=effective_turn_id
    )


async def check_direct_exit(conn: "ConnectionHandler", text):
    """检查是否有明确的退出命令"""
    _, text = remove_punctuation_and_length(text)
    cmd_exit = conn.cmd_exit
    for cmd in cmd_exit:
        if text == cmd:
            conn.logger.bind(tag=TAG).info(f"识别到明确的退出命令: {text}")
            await send_stt_message(conn, text)
            await conn.close()
            return True
    return False


async def analyze_intent_with_llm(conn: "ConnectionHandler", text):
    """使用LLM分析用户意图"""
    if not hasattr(conn, "intent") or not conn.intent:
        conn.logger.bind(tag=TAG).warning("意图识别服务未初始化")
        return None

    # 对话历史记录
    dialogue = conn.dialogue
    try:
        intent_result = await conn.intent.detect_intent(conn, dialogue.dialogue, text)
        return intent_result
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"意图识别失败: {str(e)}")

    return None


async def process_intent_result(
    conn: "ConnectionHandler",
    intent_result,
    original_text,
    source_snapshot: Optional[Any] = None,
    turn_id: Optional[str] = None,
):
    """处理意图识别结果"""
    curr_turn_id = getattr(conn, "current_turn_id", None)
    if isinstance(curr_turn_id, str) and turn_id and curr_turn_id != turn_id:
        conn.logger.bind(tag=TAG).info(
            f"process_intent_result 检测到回合已变更 (原回合={turn_id}, 当前={curr_turn_id})，过时意图直接退出"
        )
        return True
    try:
        # 尝试将结果解析为JSON
        intent_data = json.loads(intent_result)

        # 检查是否有function_call
        if "function_call" in intent_data:
            # 直接从意图识别获取了function_call
            conn.logger.bind(tag=TAG).debug(
                f"检测到function_call格式的意图结果: {intent_data['function_call']['name']}"
            )
            function_name = intent_data["function_call"]["name"]
            if function_name == "continue_chat":
                return False

            if function_name == "result_for_context":
                await send_stt_message(conn, original_text)
                conn.client_abort = False

                def process_context_result():
                    conn.dialogue.put(Message(role="user", content=original_text))

                    from core.utils.current_time import get_current_time_info

                    current_time, today_date, today_weekday, lunar_date = (
                        get_current_time_info()
                    )

                    # 构建带上下文的基础提示
                    context_prompt = f"""当前时间：{current_time}
                                        今天日期：{today_date} ({today_weekday})
                                        今天农历：{lunar_date}

                                        请根据以上信息回答用户的问题：{original_text}"""

                    # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                    try:
                        response = asyncio.run_coroutine_threadsafe(
                            conn.intent.replyResult(context_prompt, original_text),
                            conn.loop,
                        ).result()
                    except Exception as e:
                        conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                        response = None
                    if response:
                        curr_turn = getattr(conn, "current_turn_id", None)
                        if isinstance(curr_turn, str) and turn_id and curr_turn != turn_id:
                            conn.logger.bind(tag=TAG).info(
                                f"上下文回复返回后检测到回合已变更 (原回合={turn_id}, 当前={curr_turn})，跳过 speak_txt"
                            )
                            return
                        if getattr(conn, "client_abort", False) is True:
                            conn.logger.bind(tag=TAG).info("上下文回复返回后检测到已打断，跳过 speak_txt")
                            return
                        speak_txt(conn, response)

                conn.executor.submit(process_context_result)
                return True

            function_args = {}
            if "arguments" in intent_data["function_call"]:
                function_args = intent_data["function_call"]["arguments"]
                if function_args is None:
                    function_args = {}
            # 确保参数是字符串格式的JSON
            if isinstance(function_args, dict):
                function_args = json.dumps(function_args)

            # 在排队执行前绑定不可变来源快照与回合ID，彻底防止延迟执行时借用后续主人身份
            from core.utils.tool_guard import ToolExecutionGuard
            effective_snapshot = source_snapshot or ToolExecutionGuard.resolve_source(conn)
            effective_turn_id = (
                turn_id
                or getattr(effective_snapshot, "turn_id", None)
                or getattr(conn, "current_turn_id", None)
            )

            function_call_data = {
                "name": function_name,
                "id": str(uuid.uuid4().hex),
                "arguments": function_args,
                "source_snapshot": effective_snapshot,
                "turn_id": effective_turn_id,
            }

            if effective_turn_id:
                if not hasattr(conn, "turn_source_snapshots"):
                    conn.turn_source_snapshots = {}
                conn.turn_source_snapshots[effective_turn_id] = effective_snapshot

            await send_stt_message(conn, original_text)
            conn.client_abort = False

            # 准备工具调用参数
            tool_input = {}
            if function_args:
                if isinstance(function_args, str):
                    tool_input = json.loads(function_args) if function_args else {}
                elif isinstance(function_args, dict):
                    tool_input = function_args

            # 上报工具调用
            enqueue_tool_report(conn, function_name, tool_input)

            # 使用executor执行函数调用和结果处理
            def process_function_call():
                conn.dialogue.put(Message(role="user", content=original_text))
                
                # 工具调用超时时间
                tool_call_timeout = int(conn.config.get("tool_call_timeout", 30))
                # 使用统一工具处理器处理所有工具调用
                try:
                    result = asyncio.run_coroutine_threadsafe(
                        conn.func_handler.handle_llm_function_call(
                            conn, function_call_data
                        ),
                        conn.loop,
                    ).result(timeout=tool_call_timeout)
                except Exception as e:
                    conn.logger.bind(tag=TAG).error(f"工具调用失败: {e}")
                    result = ActionResponse(
                        action=Action.ERROR, result="工具调用超时，请一会再试下哈", response="工具调用超时，请一会再试下哈"
                    )

                # 上报工具调用结果
                if result:
                    curr_turn = getattr(conn, "current_turn_id", None)
                    if isinstance(curr_turn, str) and effective_turn_id and curr_turn != effective_turn_id:
                        conn.logger.bind(tag=TAG).info(
                            f"工具执行返回后检测到回合已变更 (原回合={effective_turn_id}, 当前={curr_turn})，跳过回复与发声"
                        )
                        return
                    if getattr(conn, "client_abort", False) is True:
                        conn.logger.bind(tag=TAG).info("工具执行返回后检测到已打断，跳过回复与发声")
                        return

                    enqueue_tool_report(conn, function_name, tool_input, str(result.result) if result.result else None, report_tool_call=False)

                    if result.action == Action.RESPONSE:  # 直接回复前端
                        text = result.response
                        if text is not None:
                            speak_txt(conn, text)
                    elif result.action == Action.REQLLM:  # 调用函数后再请求llm生成回复
                        text = result.result
                        conn.dialogue.put(Message(role="tool", content=text))
                        # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                        try:
                            llm_result = asyncio.run_coroutine_threadsafe(
                                conn.intent.replyResult(text, original_text),
                                conn.loop,
                            ).result()
                        except Exception as e:
                            conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                            llm_result = text
                        if llm_result is None:
                            llm_result = text
                        speak_txt(conn, llm_result)
                    elif (
                        result.action == Action.NOTFOUND
                        or result.action == Action.ERROR
                    ):
                        text = result.response if result.response else result.result
                        if text is not None:
                            speak_txt(conn, text)
                    elif function_name != "play_music":
                        # For backward compatibility with original code
                        # 获取当前最新的文本索引
                        text = result.response
                        if text is None:
                            text = result.result
                        if text is not None:
                            speak_txt(conn, text)

            # 将函数执行放在线程池中
            conn.executor.submit(process_function_call)
            return True
        return False
    except json.JSONDecodeError as e:
        conn.logger.bind(tag=TAG).error(f"处理意图结果时出错: {e}")
        return False


def speak_txt(conn: "ConnectionHandler", text):
    # 记录文本到 sentence_id 映射
    conn.tts.store_tts_text(conn.sentence_id, text)

    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    conn.dialogue.put(Message(role="assistant", content=text))
