"""阿美自主探索与后台执行引擎 (Autonomous Exploration Engine)
执行规格依据: 50-阿美/09-活人感单版升级执行规格-v1.1 (工单3)

核心设计与安全红线:
1. 单服务内受管异步任务: 保留现有服务端框架与巡检入口，采用托管的 asyncio 任务；阻塞操作使用 asyncio.to_thread，不新增独立后台进程。
2. 频次与强度限制:
   - 滚动 1 小时内最多启动 1 轮自主探索 (can_start_round)
   - 每轮最多 3 次搜索、5 篇正文读取 (check_exploration_quota)
   - 每轮最多 4 次模型请求 (max_llm_turns = 4)
   - 单次输出最多 1024 token (max_tokens = 1024)
3. 真实工具执行闭环:
   - 后台探索任务具备真实的工具调用与结果记录，严禁以修改 Prompt 代替工具循环。
4. 额度预占与持久化:
   - 额度在执行前预占并持久化，重启不重置。
5. 谈资池管理:
   - 状态流转: candidate -> shared / deferred / discarded / expired
   - 候选谈资默认 7 天过期，最多保留 100 条。未完成事项独立于谈资池。
6. 安静时段 (00:00–07:00、08:00–17:30):
   - 允许后台进行静默研究与记录笔记；绝对禁止自主搭话与主动分享。
"""

import asyncio
import json
import re
import time
from typing import Dict, Any, List, Optional, Tuple
from config.logger import setup_logging
from core.utils.autonomous_state import (
    get_state_manager,
    AutonomousStateManager,
    SourceSnapshot,
    ExecutionSource,
    TopicStatus,
    TodoStatus,
    NoteCategory,
)

TAG = __name__
logger = setup_logging()


def is_quiet_hours(now_struct=None) -> bool:
    """检查当前是否处于安静时段：00:00–07:00 与 08:00–17:30（分钟精度）。
    允许主动搭话的活跃窗口为 07:00–08:00 与 17:30–24:00。
    """
    t = now_struct if now_struct is not None else time.localtime()
    minute_of_day = t.tm_hour * 60 + t.tm_min
    return (0 <= minute_of_day < 420) or (480 <= minute_of_day < 1050)


class AutonomousExplorer:
    """阿美受管自主探索引擎"""

    def __init__(self, conn, state_manager: Optional[AutonomousStateManager] = None):
        self.conn = conn
        self.mgr = state_manager or get_state_manager()
        self.is_running = False
        self.max_llm_turns = 4
        self.max_tokens_per_turn = 1024
        self.max_searches_per_round = 3
        self.max_reads_per_round = 5

    def is_quiet_hours(self) -> bool:
        """检查当前是否处于安静时段 (00:00-07:00, 08:00-17:30)"""
        return is_quiet_hours()

    def can_explore(self) -> Tuple[bool, str]:
        """检查当前是否允许启动一轮自主探索"""
        if self.is_running:
            return False, "already_running"

        # 1. 全局一键止血暂停检查
        if self.mgr.is_paused():
            return False, "paused"

        # 2. P5 自主探索权限检查
        if not self.mgr.check_permission("P5_explore_public"):
            return False, "permission_disabled"

        # 3. 额度检查 (滚动 1 小时最多 1 轮)
        quota_status = self.mgr.check_exploration_quota()
        if not quota_status.get("can_start_round", False):
            return False, "hourly_quota_exhausted"

        # 4. 检查设备当前是否处于忙碌对话/播放状态
        if self.conn is not None:
            if getattr(self.conn, "client_is_speaking", False) or getattr(self.conn, "client_have_voice", False):
                return False, "device_busy"
            if hasattr(self.conn, "tts") and hasattr(self.conn.tts, "tts_text_queue") and not self.conn.tts.tts_text_queue.empty():
                return False, "tts_busy"

        # 注意：安静时段 (00:00-11:00) 允许后台进行静默研究与记录笔记
        return True, "ready"

    async def run_exploration_round(self, focus_topic: Optional[str] = None) -> Dict[str, Any]:
        """执行单轮自主探索任务 (真实工具执行闭环)"""
        can_run, reason = self.can_explore()
        if not can_run:
            logger.bind(tag=TAG).info(f"[Explorer] 自主探索跳过: {reason}")
            return {"status": "skipped", "reason": reason}

        self.is_running = True
        session_id = getattr(self.conn, "session_id", "auto_session")
        turn_id = f"explore_turn_{int(time.time())}"
        source = SourceSnapshot(
            source=ExecutionSource.AUTONOMOUS,
            session_id=session_id,
            speaker_label="阿美自主后台",
            turn_id=turn_id,
        )

        try:
            # 1. 执行前预占额度并持久化落盘 (重启不重置)
            quota_started = self.mgr.start_exploration_round(source)
            if not quota_started:
                return {"status": "skipped", "reason": "quota_start_failed"}

            logger.bind(tag=TAG).info(f"🚀 [Explorer] 启动一轮自主探索: turn_id={turn_id}, focus={focus_topic or '自主规划'}")

            # 2. 规划本轮探索目标
            exploration_goal = focus_topic
            if not exploration_goal:
                # 优先检查未完成的待办事项
                pending_todos = self.mgr.list_todos(status=TodoStatus.PENDING)
                if pending_todos:
                    todo = pending_todos[0]
                    exploration_goal = f"研究事项: {todo.get('title')}"
                    logger.bind(tag=TAG).info(f"[Explorer] 选定未完事项跟进探索: {todo.get('title')}")
                else:
                    exploration_goal = "探索机器人DIY、开源前沿技术或生活趣味谈资"

            # 3. 构造探索提示词与工具集
            system_prompt = (
                "你叫阿美，正在进行后台静默自主探索与研究学习。\n"
                f"本次探索主题: 【{exploration_goal}】。\n"
                "你可以调用以下工具辅助研究：\n"
                "- web_search(query): 搜索互联网最新资讯（本轮最多3次）\n"
                "- read_web_article(url): 阅读公开网页正文内容（本轮最多5篇）\n"
                "- search_notes(keywords): 检索老大的项目笔记与知识库\n"
                "- manage_notes(action='add', category='agent_observation', content='...'): 记录观察或心得\n"
                "- manage_todos(action='update', todo_id='...', status='...'): 更新事项进度\n\n"
                "工作要求：\n"
                "1. 严禁编造未读到的内容，必须通过工具获取真实资料。\n"
                "2. 如果发现了对老大有用、有趣或有价值的新资讯，请给出标题、真实URL、200字以内摘要和推荐理由。\n"
                "3. 静默探索，不需要口语化对话招呼，直接高效获取并整理知识。"
            )

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"请围绕【{exploration_goal}】展开探索，按需搜索和阅读正文，并整理出有价值的内容。"},
            ]

            tools_executed = []
            searches_count = 0
            reads_count = 0
            candidate_topic_info = None

            # 4. 真实工具执行闭环 (最多 max_llm_turns 轮大模型交互)
            for turn in range(self.max_llm_turns):
                # 步骤前复查全局暂停与自主探索权限门禁与任务代次
                if self.mgr.is_paused() or (source.generation and source.generation < self.mgr.get_generation()):
                    logger.bind(tag=TAG).warning("[Explorer] 探索步骤检测到系统已处于暂停状态或代次失效，立即终止本轮探索")
                    break
                if not self.mgr.check_permission("P5_explore_public"):
                    logger.bind(tag=TAG).warning("[Explorer] 探索步骤检测到 P5 探索权限未开启，立即终止本轮探索")
                    break

                logger.bind(tag=TAG).debug(f"[Explorer] 开始第 {turn + 1}/{self.max_llm_turns} 轮交互")

                llm_response = await self._call_llm(messages)
                if not llm_response:
                    break

                tool_calls = self._extract_tool_calls(llm_response)
                if not tool_calls:
                    # 没有更多工具调用，LLM 输出最终分析
                    content = llm_response.get("content", "")
                    if content:
                        messages.append({"role": "assistant", "content": content})
                        candidate_topic_info = self._parse_topic_from_text(content, tools_executed)
                    break

                # 记录 assistant 的工具调用意图
                messages.append({
                    "role": "assistant",
                    "content": llm_response.get("content") or "",
                    "tool_calls": tool_calls,
                })

                # 执行工具调用
                for call in tool_calls:
                    if self.mgr.is_paused() or (source.generation and source.generation < self.mgr.get_generation()):
                        logger.bind(tag=TAG).warning("[Explorer] 工具调用前检测到系统已暂停或代次失效，终止后续调用")
                        break
                    func_name = call.get("function", {}).get("name") or call.get("name", "")
                    raw_args = call.get("function", {}).get("arguments") or call.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            args = {}
                    else:
                        args = dict(raw_args or {})

                    call_id = call.get("id", f"call_{len(tools_executed)}")

                    # 执行工具
                    tool_result_str = await self._execute_tool(func_name, args, source)
                    tools_executed.append({
                        "name": func_name,
                        "args": args,
                        "result": tool_result_str,
                    })

                    if func_name == "web_search":
                        searches_count += 1
                    elif func_name == "read_web_article":
                        reads_count += 1

                    # 将工具调用结果注入对话上下文供下一轮继续推理
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": func_name,
                        "content": tool_result_str,
                    })

            # 5. 谈资收拢与落盘：若本轮探索获得了有效正文与摘要，登记进谈资候选池（仅在代次有效时登记）
            added_topic_id = None
            if candidate_topic_info and not self.mgr.is_paused() and not (source.generation and source.generation < self.mgr.get_generation()):
                added_topic_id = self.mgr.add_topic(
                    title=candidate_topic_info.get("title", exploration_goal),
                    url=candidate_topic_info.get("url", "https://example.com/topic"),
                    summary=candidate_topic_info.get("summary", ""),
                    source=source,
                    read_chars=candidate_topic_info.get("read_chars", 0),
                    is_partial=candidate_topic_info.get("is_partial", False),
                    recommend_reason=candidate_topic_info.get("recommend_reason", "自主探索精选"),
                )
                if added_topic_id:
                    logger.bind(tag=TAG).info(
                        f"✨ [Explorer] 探索产生新候选谈资: {candidate_topic_info.get('title')} (ID: {added_topic_id})"
                    )

            # 6. 记录自主观察笔记
            summary_note = f"完成了围绕【{exploration_goal}】的自主探索 (搜索 {searches_count} 次, 正文 {reads_count} 篇)"
            if added_topic_id:
                summary_note += f"，产出候选谈资 ID: {added_topic_id}"
            self.mgr.add_note(NoteCategory.AGENT_OBSERVATION, summary_note, source)

            logger.bind(tag=TAG).info(
                f"✅ [Explorer] 本轮自主探索结束: 搜索={searches_count}, 阅读={reads_count}, 谈资={added_topic_id or '无'}"
            )

            return {
                "status": "success",
                "goal": exploration_goal,
                "searches": searches_count,
                "reads": reads_count,
                "topic_id": added_topic_id,
                "tools_executed": len(tools_executed),
            }

        except Exception as e:
            logger.bind(tag=TAG).error(f"[Explorer] 自主探索异常: {e}")
            return {"status": "error", "error": str(e)}
        finally:
            self.is_running = False

    async def _call_llm(self, messages: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """调用大模型（单次上限 1024 token）"""
        if not self.conn or not getattr(self.conn, "llm", None):
            return {"content": "探索完成，已记录相关内容。"}

        tools_desc = [
            {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "联网搜索公开资讯",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "description": "搜索关键词"}},
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_web_article",
                    "description": "阅读公开网页正文",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string", "description": "网页URL"}},
                        "required": ["url"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_notes",
                    "description": "检索本地知识库",
                    "parameters": {
                        "type": "object",
                        "properties": {"keywords": {"type": "string", "description": "关键词"}},
                        "required": ["keywords"],
                    },
                },
            },
        ]

        def _do_request():
            try:
                req_params = {
                    "model": self.conn.llm.model_name,
                    "messages": messages,
                    "temperature": 0.7,
                    "max_tokens": self.max_tokens_per_turn,
                    "tools": tools_desc,
                    "tool_choice": "auto",
                }
                if hasattr(self.conn.llm, "_apply_thinking_disabled"):
                    self.conn.llm._apply_thinking_disabled(req_params)
                res = self.conn.llm.client.chat.completions.create(**req_params)
                choice = res.choices[0]
                msg = choice.message
                result = {"content": msg.content or ""}
                if getattr(msg, "tool_calls", None):
                    result["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                return result
            except Exception as e:
                logger.bind(tag=TAG).warning(f"[Explorer] LLM 调用失败: {e}")
                return None

        return await asyncio.to_thread(_do_request)

    def _extract_tool_calls(self, llm_response: Dict[str, Any]) -> List[Dict[str, Any]]:
        """从模型回复中提取标准工具调用列表"""
        return llm_response.get("tool_calls", [])

    async def _execute_tool(self, tool_name: str, args: Dict[str, Any], source: SourceSnapshot) -> str:
        """受控执行工具并经过安全与额度检查（全链路使用不可变快照，不污染连接共享字段）"""
        if self.mgr.is_paused() or (source.generation and source.generation < self.mgr.get_generation()):
            return "【自主活动已暂停或失效】当前处于一键暂停或旧代次状态，已终止工具执行。"

        try:
            if hasattr(self.conn, "func_handler") and self.conn.func_handler:
                resp = await self.conn.func_handler.handle_llm_function_call(
                    self.conn,
                    {
                        "name": tool_name,
                        "arguments": args,
                        "source_snapshot": source,
                        "turn_id": getattr(source, "turn_id", None),
                    },
                )
                if resp:
                    return str(resp.result or resp.response or "执行成功")

            # 兜底直接调度
            from core.utils.tool_guard import ToolExecutionGuard
            allowed, reject_resp, safe_args = ToolExecutionGuard.intercept_pre_execution(
                self.conn, tool_name, args, source_snapshot=source
            )
            if not allowed:
                return reject_resp.response if reject_resp else "工具调用被安全护栏拦截"

            if tool_name == "read_web_article":
                from core.utils.web_article_fetcher import fetch_web_article
                res = await asyncio.to_thread(fetch_web_article, safe_args.get("url", ""))
                return json.dumps(res, ensure_ascii=False)
            elif tool_name == "web_search":
                import inspect
                from plugins_func.functions.web_search import web_search
                if inspect.iscoroutinefunction(web_search):
                    s_resp = await web_search(self.conn, query=safe_args.get("query", ""))
                else:
                    s_resp = await asyncio.to_thread(web_search, self.conn, safe_args.get("query", ""))
                    if inspect.isawaitable(s_resp):
                        s_resp = await s_resp
                if hasattr(s_resp, "response") and s_resp.response:
                    return str(s_resp.response)
                elif hasattr(s_resp, "result") and s_resp.result:
                    return str(s_resp.result)
                return str(s_resp)
            elif tool_name == "search_notes":
                import inspect
                from plugins_func.functions.search_notes import search_notes
                if inspect.iscoroutinefunction(search_notes):
                    sn_resp = await search_notes(safe_args.get("keywords", ""))
                else:
                    sn_resp = await asyncio.to_thread(search_notes, safe_args.get("keywords", ""))
                    if inspect.isawaitable(sn_resp):
                        sn_resp = await sn_resp
                if hasattr(sn_resp, "response") and sn_resp.response:
                    return str(sn_resp.response)
                elif hasattr(sn_resp, "result") and sn_resp.result:
                    return str(sn_resp.result)
                return str(sn_resp)

            return "工具执行完成"
        except Exception as e:
            return f"执行工具错误: {e}"

    def _parse_topic_from_text(
        self, text: str, tools_executed: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """从执行产物中提炼出合法的候选谈资，统一支持结构化 JSON 与文本描述格式"""
        last_read_article = None
        for t in reversed(tools_executed):
            if t["name"] == "read_web_article":
                res_str = str(t.get("result", "")).strip()

                # 尝试 1: JSON 格式解析
                try:
                    res_obj = json.loads(res_str)
                    if isinstance(res_obj, dict) and res_obj.get("status") == "success":
                        last_read_article = res_obj
                        break
                except Exception:
                    pass

                # 尝试 2: 结构化说明文本格式解析 (兼容真实正文工具直接返回的 ActionResponse 文本)
                if "【成功阅读网页】" in res_str or "真实URL:" in res_str:
                    t_match = re.search(r"标题:\s*([^\n]+)", res_str)
                    u_match = re.search(r"真实URL:\s*([^\n]+)", res_str)
                    c_match = re.search(r"正文内容:\s*\n?([\s\S]+)", res_str)
                    if u_match:
                        title_val = t_match.group(1).strip() if t_match else "探索新资讯"
                        url_val = u_match.group(1).strip()
                        content_val = c_match.group(1).strip() if c_match else ""
                        last_read_article = {
                            "status": "success",
                            "title": title_val,
                            "url": url_val,
                            "content": content_val,
                            "read_chars": len(content_val),
                            "is_partial": "已截取" in res_str,
                        }
                        break

        if not last_read_article:
            return None

        title = last_read_article.get("title") or "探索新资讯"
        url = last_read_article.get("url") or ""
        content = last_read_article.get("content") or ""
        summary = content[:200] if len(content) > 200 else content

        return {
            "title": title,
            "url": url,
            "summary": summary,
            "read_chars": last_read_article.get("read_chars", len(summary)),
            "is_partial": last_read_article.get("is_partial", False),
            "recommend_reason": "阿美后台自主阅读精选",
        }


def start_autonomous_exploration_task(conn, interval: int = 60) -> asyncio.Task:
    """启动受管的自主探索后台协程任务"""
    explorer = AutonomousExplorer(conn)

    async def _worker():
        logger.bind(tag=TAG).info("🚀 [Explorer] 自主探索受管巡检任务已启动")
        try:
            while not getattr(conn, "stop_event", asyncio.Event()).is_set():
                await asyncio.sleep(interval)
                if getattr(conn, "stop_event", asyncio.Event()).is_set():
                    break
                can_run, _ = explorer.can_explore()
                if can_run:
                    await explorer.run_exploration_round()
        except asyncio.CancelledError:
            logger.bind(tag=TAG).debug("[Explorer] 自主探索后台任务已取消")
        except Exception as e:
            logger.bind(tag=TAG).error(f"[Explorer] 自主探索后台循环异常: {e}")

    return asyncio.create_task(_worker())
