import uuid
import copy
import re
from typing import List, Dict
from datetime import datetime


class Message:
    def __init__(
            self,
            role: str,
            content: str = None,
            uniq_id: str = None,
            tool_calls=None,
            tool_call_id=None,
            is_temporary=False,
            reasoning_content=None,
            source: str = None,
            is_proactive: bool = False,
    ):
        self.uniq_id = uniq_id if uniq_id is not None else str(uuid.uuid4())
        self.role = role
        self.content = content
        self.tool_calls = tool_calls
        self.tool_call_id = tool_call_id
        self.is_temporary = is_temporary  # 标记临时消息（如工具调用提醒）
        self.reasoning_content = reasoning_content
        self.source = source  # 执行来源快照标识 (master, bystander, autonomous, touch)
        self.is_proactive = is_proactive  # 标记主动发言 (进入短期会话，长期记忆出口过滤)


class Dialogue:
    def __init__(self):
        self.dialogue: List[Message] = []
        # 获取当前时间
        self.current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def put(self, message: Message):
        self.dialogue.append(message)

    def get_memory_messages(self):
        """Reasoning belongs only to the API continuation, never memory exports."""
        result = []
        for message in self.dialogue:
            # 过滤临时消息以及主动搭话/非主人来源消息，防止污染长期记忆导出
            if getattr(message, "is_temporary", False) or getattr(message, "is_proactive", False):
                continue
            if getattr(message, "source", None) in ("autonomous", "touch"):
                continue
            public = copy.copy(message)
            if hasattr(public, "reasoning_content"):
                del public.reasoning_content
            result.append(public)
        return result

    def remove_last_user_message(self):
        """撤出最后一条用户消息，防止门控 [S] 沉默时污染后续对话上下文"""
        for i in range(len(self.dialogue) - 1, -1, -1):
            if self.dialogue[i].role == "user":
                self.dialogue.pop(i)
                break

    def getMessages(self, m, dialogue):
        if m.tool_calls is not None:
            msg = {"role": m.role, "tool_calls": m.tool_calls}
            if getattr(m, "reasoning_content", None) is not None:
                msg["reasoning_content"] = m.reasoning_content
            dialogue.append(msg)
        elif m.role == "tool":
            dialogue.append(
                {
                    "role": m.role,
                    "tool_call_id": (
                        str(uuid.uuid4()) if m.tool_call_id is None else m.tool_call_id
                    ),
                    "content": m.content,
                }
            )
        else:
            msg = {"role": m.role, "content": m.content}
            if m.role == "assistant" and getattr(m, "reasoning_content", None) is not None:
                msg["reasoning_content"] = m.reasoning_content
            dialogue.append(msg)

    def get_llm_dialogue(self) -> List[Dict[str, str]]:
        # 直接调用get_llm_dialogue_with_memory，传入None作为memory_str
        # 这样确保说话人功能在所有调用路径下都生效
        return self.get_llm_dialogue_with_memory(None, None)

    def update_system_message(self, new_content: str):
        """更新或添加系统消息"""
        # 查找第一个系统消息
        system_msg = next((msg for msg in self.dialogue if msg.role == "system"), None)
        if system_msg:
            system_msg.content = new_content
        else:
            self.put(Message(role="system", content=new_content))

    def _ensure_tool_calls_complete(self, messages: List[Message]) -> List[Message]:
        """
        确保所有 tool_calls 都有对应的 tool 响应
        修复被打断导致的悬空 tool_calls，防止大模型 API 报 400 错误
        """
        pending_tool_calls = set()
        result = []

        for msg in messages:
            result.append(msg)

            if msg.role == "assistant" and msg.tool_calls:
                for tc in msg.tool_calls:
                    tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                    if tc_id:
                        pending_tool_calls.add(tc_id)

            elif msg.role == "tool" and msg.tool_call_id:
                pending_tool_calls.discard(msg.tool_call_id)

        for missing_id in pending_tool_calls:
            dummy_tool_msg = Message(
                role="tool",
                content='{"status": "interrupted", "message": "动作已取消/被打断"}',
                tool_call_id=missing_id
            )
            result.append(dummy_tool_msg)

        return result

    def get_llm_dialogue_with_memory(
            self, memory_str: str = None, voiceprint_config: dict = None,
            current_speaker: str = None,
    ) -> List[Dict[str, str]]:
        # 构建对话
        dialogue = []

        # 添加系统提示和记忆
        system_message = next(
            (msg for msg in self.dialogue if msg.role == "system"), None
        )

        if system_message:
            full_prompt = system_message.content

            # 填充记忆
            if memory_str is not None:
                full_prompt = re.sub(
                    r"<memory>.*?</memory>",
                    f"<memory>\n{memory_str}\n</memory>",
                    full_prompt,
                    flags=re.DOTALL,
                )

            # 追加说话人信息
            try:
                current_speaker_name = (current_speaker or "").strip()
                # 仅在本轮注入了有效身份时才输出 speakers_info，避免列表里的名字每轮
                # 重复出现诱导模型反复称呼；后续轮不再注入身份，靠对话历史首轮保留
                if current_speaker_name and current_speaker_name != "未知说话人":
                    speakers = voiceprint_config.get("speakers", [])
                    speakers_info = "\n<speakers_info>"
                    speakers_info += f"\n当前说话人：{current_speaker_name}"

                    # 注意：旁人动态声纹熟悉度档案（含每轮递增的累计发言次数）已由 receiveAudioHandle.py
                    # 实时拼入最后一轮 user 消息及旁听记录中，此处不在 system prompt 注入动态 hits，
                    # 从而避免受 system_introduced_speakers 首轮锁限制，并 100% 保护 System Prefix Cache。
                    for speaker_str in speakers:
                        try:
                            parts = speaker_str.split(",", 2)
                            if len(parts) >= 2:
                                name = parts[1].strip()
                                description = (
                                    parts[2].strip() if len(parts) >= 3 else ""
                                )
                                speakers_info += f"\n- {name}：{description}"
                        except:
                            pass
                    speakers_info += "\n</speakers_info>"
                    full_prompt += speakers_info
            except:
                pass

            dialogue.append({"role": "system", "content": full_prompt})

        # 第二段：few-shot 示例（会话内不变）
        non_system_messages = [m for m in self.dialogue if m.role != "system"]
        fewshot_messages = [m for m in non_system_messages if m.is_temporary]
        complete_fewshot = self._ensure_tool_calls_complete(fewshot_messages)
        for m in complete_fewshot:
            self.getMessages(m, dialogue)

        # 第三段：实际对话历史（不含 few-shot）
        actual_messages = [m for m in non_system_messages if not m.is_temporary]
        complete_actual = self._ensure_tool_calls_complete(actual_messages)
        for m in complete_actual:
            self.getMessages(m, dialogue)

        # 动态上下文（时间/日期/农历/位置）移出 system prompt，作为最后一轮 user 消息前缀注入，保护 Prefix Cache
        for i in range(len(dialogue) - 1, -1, -1):
            if dialogue[i].get("role") == "user":
                from core.utils.current_time import get_current_time, get_current_date, get_current_weekday, get_current_lunar_date
                now_str = get_current_time()
                today_date = get_current_date()
                today_weekday = get_current_weekday()
                lunar_str = get_current_lunar_date()
                ctx_prefix = f"[当前时间：{today_date} {today_weekday} {now_str}，农历：{lunar_str}]\n"

                # 注入记忆卡「机器维护」区整段拼进最后一轮 user 消息前缀
                try:
                    from core.utils.memory_obsidian import get_memory_card_for_prompt
                    mem_card_str = get_memory_card_for_prompt()
                    if mem_card_str:
                        ctx_prefix = f"[记忆卡]\n{mem_card_str}\n\n{ctx_prefix}"
                except Exception:
                    pass

                # 注入老大亲口定下的称呼/名字偏好（跨会话持久）
                try:
                    from core.utils.ame_preferences import get_preferences_prompt
                    pref_str = get_preferences_prompt()
                    if pref_str:
                        ctx_prefix = f"[称呼偏好]\n{pref_str}\n\n{ctx_prefix}"
                except Exception:
                    pass

                curr_content = dialogue[i]["content"]
                if (
                    not curr_content.startswith("[当前时间：")
                    and not curr_content.startswith("[记忆卡]")
                    and not curr_content.startswith("[称呼偏好]")
                ):
                    dialogue[i]["content"] = f"{ctx_prefix}{curr_content}"
                break

        return dialogue
