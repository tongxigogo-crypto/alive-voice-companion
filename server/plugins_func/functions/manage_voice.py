"""音色管理与查询工具 (Voice Selection & Management)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)
支持:
1. 查询当前音色、备选池与上一设置
2. 在受控音色池 (小何/云舟2.0) 内原子切换
3. 换回刚才的音色 (restore_previous)
4. 恢复默认小何音色 (restore_default)
5. 设备端音色档案真实回执核验与MCP就绪自动回灌
"""

import asyncio
import concurrent.futures
import json
from typing import Optional, Tuple
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.autonomous_state import get_state_manager, ALLOWED_VOICE_POOL, SourceSnapshot, ExecutionSource
from core.utils.tool_guard import ToolExecutionGuard

TAG = __name__
logger = setup_logging()


FROZEN_XIAOHE_PROFILES = frozenset({"xiaohe", "zh_female_xiaohe_uranus_bigtts", "小何"})
FROZEN_YUNZHOU_PROFILES = frozenset({
    "yunzhou",
    "zh_male_m191_uranus_bigtts",
    "m191",
    "云舟",
    "zh_male_sophie_uranus_bigtts",
    "zh_male_yangguangqingnian_uranus_bigtts",
    "multi_male_jamie_v3_uranus_bigtts",
})


def _to_device_profile(voice_name: str) -> Optional[str]:
    """映射服务端音色名至设备端音色档案标识 (xiaohe / yunzhou)，仅支持冻结契约中的精确档案值"""
    if not voice_name or not isinstance(voice_name, (str, bytes)):
        return None
    s = str(voice_name).strip().lower()
    if s in FROZEN_YUNZHOU_PROFILES:
        return "yunzhou"
    if s in FROZEN_XIAOHE_PROFILES:
        return "xiaohe"
    return None


def _verify_device_profile_response(
    target_profile: str,
    res,
    conn=None,
    mcp=None,
    loop=None,
    timeout: float = 2.0,
) -> Tuple[bool, Optional[str]]:
    """核验设备端音色回执，严格确认实际生效档案等于目标档案 (yunzhou / xiaohe)。
    应按冻结的 xiaohe/yunzhou 契约核验，无法确认时查询设备状态。
    """
    if not target_profile or target_profile not in ("xiaohe", "yunzhou"):
        return False, f"目标音色档案 ({target_profile}) 未知，不符合白名单契约 (xiaohe/yunzhou)"

    if res is None:
        return False, "设备未返回有效回执 (None)"

    # 1. 布尔值判断：False 直接拒绝，True 不能证明实际档案，需后续核验或查状态
    if isinstance(res, bool):
        if not res:
            return False, "设备返回失败 (false)"
        # True 继续走状态核验逻辑，不直接判成功

    # 2. 尝试从字符串中解析 JSON / 字典表达式或判断否定关键词
    data = None
    if isinstance(res, str):
        res_stripped = res.strip()
        if not res_stripped:
            return False, "设备返回空回执"
        if res_stripped.lower() in ("false", "fail", "failed", "error"):
            return False, f"设备返回失败 ({res_stripped})"
        if "错误" in res_stripped or "error" in res_stripped.lower():
            return False, res_stripped
        try:
            data = json.loads(res_stripped)
        except Exception:
            try:
                import ast
                parsed_ast = ast.literal_eval(res_stripped)
                if isinstance(parsed_ast, dict):
                    data = parsed_ast
            except Exception:
                data = None
    elif isinstance(res, dict):
        data = res

    # 3. 字典结构解析
    if isinstance(data, dict):
        if data.get("isError") is True:
            return False, f"设备返回错误: {data.get('error', '未知错误')}"
        if data.get("success") is False:
            return False, f"设备执行失败: {data.get('message', 'success=False')}"
        if data.get("status") in ("error", "fail", "failed"):
            return False, f"设备执行失败: {data.get('error') or data.get('message') or data.get('status')}"

        # 优先读取表示“实际生效”的字段 (actual / actual_profile / actual_voice / current / current_profile / current_voice / effective_profile / effective_voice)
        actual_val = (
            data.get("actual")
            or data.get("actual_profile")
            or data.get("actual_voice")
            or data.get("current_profile")
            or data.get("current_voice")
            or data.get("current")
            or data.get("effective_profile")
            or data.get("effective_voice")
        )
        if actual_val is None:
            for sub_key in ("result", "data"):
                sub_dict = data.get(sub_key)
                if isinstance(sub_dict, dict):
                    actual_val = (
                        sub_dict.get("actual")
                        or sub_dict.get("actual_profile")
                        or sub_dict.get("actual_voice")
                        or sub_dict.get("current_profile")
                        or sub_dict.get("current_voice")
                        or sub_dict.get("current")
                        or sub_dict.get("effective_profile")
                        or sub_dict.get("effective_voice")
                    )
                    if actual_val is not None:
                        break

        if actual_val is not None:
            actual_dev = _to_device_profile(str(actual_val))
            if actual_dev is None:
                return False, f"设备实际生效档案 ({actual_val}) 未知，不符合白名单契约"
            if actual_dev != target_profile:
                return False, f"设备实际生效档案 ({actual_dev}) 与目标档案 ({target_profile}) 不符"
            return True, None

        # 其次读取 profile / voice / voice_name 等指定档案字段
        cand_val = (
            data.get("profile")
            or data.get("voice_profile")
            or data.get("voiceProfile")
            or data.get("voice")
            or data.get("voice_name")
        )
        if cand_val is None:
            for sub_key in ("result", "data"):
                sub_dict = data.get(sub_key)
                if isinstance(sub_dict, dict):
                    cand_val = (
                        sub_dict.get("profile")
                        or sub_dict.get("voice_profile")
                        or sub_dict.get("voiceProfile")
                        or sub_dict.get("voice")
                        or sub_dict.get("voice_name")
                    )
                    if cand_val is not None:
                        break

        if cand_val is not None:
            cand_dev = _to_device_profile(str(cand_val))
            if cand_dev is None:
                return False, f"设备实际生效档案 ({cand_val}) 未知，不符合白名单契约"
            if cand_dev != target_profile:
                return False, f"设备实际生效档案 ({cand_dev}) 与目标档案 ({target_profile}) 不符"
            return True, None

    # 4. 纯文本字符串或 JSON 标量字符串精确档案名匹配
    scalar_str = None
    if isinstance(data, str):
        scalar_str = data
    elif isinstance(res, str) and not isinstance(data, dict):
        scalar_str = res

    if scalar_str is not None:
        exact_dev = _to_device_profile(scalar_str)
        if exact_dev is not None:
            if exact_dev != target_profile:
                return False, f"设备实际生效档案 ({exact_dev}) 与目标档案 ({target_profile}) 不符"
            return True, None

    # 5. 回执未能证明实际档案（如 True、{"success": True}、{"target": "yunzhou"}、"ok"），尝试查询设备状态
    if conn is not None and mcp is not None and loop is not None:
        query_tool = None
        for t in ["self.get_voice_profile", "self_get_voice_profile", "self.get_device_status", "self_get_device_status"]:
            if hasattr(mcp, "has_tool") and mcp.has_tool(t):
                query_tool = t
                break
        if query_tool:
            try:
                from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
                coro = call_mcp_tool(conn, mcp, query_tool, "{}", timeout=int(max(1, timeout)))
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                q_res = fut.result(timeout=timeout)
                return _verify_device_profile_response(target_profile, q_res)
            except Exception as e:
                return False, f"设备回执未证明实际档案 ({res})，查询设备状态失败: {e}"

    return False, f"设备回执未证明实际生效档案 ({res}) 且无法确认设备状态"


def _sync_device_voice_profile(conn, profile: Optional[str], timeout: float = 2.0) -> Tuple[bool, Optional[str]]:
    """尝试将音色档案同步到设备端触摸音效 (self.set_voice_profile)，实现端到端音色闭环。
    如实等待并核验回执，返回 (is_success, error_msg)。
    """
    if conn is None:
        return True, None
    if not profile or profile not in ("xiaohe", "yunzhou"):
        return False, f"音色档案 ({profile}) 未知，不符合白名单契约 (xiaohe/yunzhou)"
    mcp = getattr(conn, "mcp_client", None)
    if not mcp:
        return False, "设备端未连接MCP客户端或未就绪"

    tool_name = None
    if hasattr(mcp, "has_tool"):
        if mcp.has_tool("self.set_voice_profile"):
            tool_name = "self.set_voice_profile"
        elif mcp.has_tool("self_set_voice_profile"):
            tool_name = "self_set_voice_profile"

    if not tool_name:
        return False, "设备端缺少音色设置工具 (self.set_voice_profile)"

    loop = getattr(conn, "loop", None)
    if not loop or not loop.is_running():
        return False, "事件循环未就绪，无法同步设备"

    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
        coro = call_mcp_tool(
            conn, mcp, tool_name, json.dumps({"profile": profile}), timeout=int(max(1, timeout))
        )
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        res = fut.result(timeout=timeout)
        return _verify_device_profile_response(profile, res, conn=conn, mcp=mcp, loop=loop, timeout=timeout)
    except concurrent.futures.TimeoutError:
        return False, "设备响应超时"
    except Exception as e:
        err_msg = str(e)
        if "timeout" in err_msg.lower() or "超时" in err_msg:
            return False, "设备响应超时"
        return False, err_msg


async def reinject_device_voice_profile(conn) -> Tuple[bool, Optional[str]]:
    """MCP就绪或设备重连后，将当前状态管理器的音色档案自动回灌至设备端 (self.set_voice_profile)"""
    if conn is None:
        return True, None
    mcp = getattr(conn, "mcp_client", None)
    if not mcp:
        logger.bind(tag=TAG).warning("⚠️ [VoiceSync] 重连回灌音色档案部分失败: 设备端未就绪或缺少MCP客户端")
        return False, "设备端未就绪或缺少MCP客户端"

    tool_name = None
    if hasattr(mcp, "has_tool"):
        if mcp.has_tool("self.set_voice_profile"):
            tool_name = "self.set_voice_profile"
        elif mcp.has_tool("self_set_voice_profile"):
            tool_name = "self_set_voice_profile"

    if not tool_name:
        logger.bind(tag=TAG).warning("⚠️ [VoiceSync] 重连回灌音色档案部分失败: 设备端缺少音色设置工具 (self.set_voice_profile)")
        return False, "设备端缺少音色设置工具 (self.set_voice_profile)"

    mgr = get_state_manager()
    vp = mgr.get_voice_profile()
    curr_voice = vp.get("current", "zh_female_xiaohe_uranus_bigtts")
    profile = _to_device_profile(curr_voice)
    if not profile:
        logger.bind(tag=TAG).warning(f"⚠️ [VoiceSync] 当前音色档案未知 ({curr_voice})，无法同步至设备")
        return False, f"当前音色档案未知 ({curr_voice})，无法同步至设备"

    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
        logger.bind(tag=TAG).info(f"🔄 [VoiceSync] MCP就绪，自动回灌音色档案至设备: profile={profile}")
        res = await call_mcp_tool(conn, mcp, tool_name, json.dumps({"profile": profile}), timeout=3)
        ok, err = _verify_device_profile_response(profile, res)
        if not ok and ("未证明实际生效档案" in str(err) or "无法确认" in str(err)):
            # 尝试异步查询设备状态工具
            query_tool = None
            for t in ["self.get_voice_profile", "self_get_voice_profile", "self.get_device_status", "self_get_device_status"]:
                if hasattr(mcp, "has_tool") and mcp.has_tool(t):
                    query_tool = t
                    break
            if query_tool:
                try:
                    q_res = await call_mcp_tool(conn, mcp, query_tool, "{}", timeout=3)
                    ok, err = _verify_device_profile_response(profile, q_res)
                except Exception as e:
                    err = f"设备回执未证明实际生效档案 ({res})，查询设备状态失败: {e}"
        if not ok:
            logger.bind(tag=TAG).warning(f"⚠️ [VoiceSync] 重连回灌音色档案部分失败: {err}")
            return False, err
        logger.bind(tag=TAG).info(f"✅ [VoiceSync] 重连回灌音色档案成功核验: profile={profile}")
        return True, None
    except Exception as e:
        logger.bind(tag=TAG).warning(f"⚠️ [VoiceSync] MCP就绪回灌音色档案异常: {e}")
        return False, str(e)


select_voice_desc = {
    "type": "function",
    "function": {
        "name": "select_voice",
        "description": (
            "用于查询阿美当前发音音色、切换新音色、换回刚才的音色或恢复默认音色。"
            "当老大说'换个声音'、'换回刚才的声音'、'恢复默认声音'，或自己想尝试新音色时调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "switch", "restore_previous", "restore_default"],
                    "description": "操作类型：list(查看音色列表与当前音色), switch(切换到指定音色), restore_previous(换回刚才的声音), restore_default(恢复默认声音)",
                },
                "voice_name": {
                    "type": "string",
                    "description": "要切换的音色标识：可选 multi_male_jamie_v3_uranus_bigtts(当前默认男声 Jamie)、zh_male_sophie_uranus_bigtts(魅力苏菲2.0，年轻男声，中英混说自然)、zh_male_yangguangqingnian_uranus_bigtts(阳光青年2.0，明亮有活力男声)、zh_male_m191_uranus_bigtts(云舟2.0，沉稳清爽男声)、zh_female_xiaohe_uranus_bigtts(旧版小何，灵动亲切女声)",
                },
            },
            "required": ["action"],
        },
    },
}


@register_function("select_voice", select_voice_desc, ToolType.SYSTEM_CTL)
def select_voice(conn=None, action: str = None, voice_name: str = None):
    # 兼容直接传 action 的单测或非 conn 场景
    if isinstance(conn, str) and action is None:
        action = conn
        conn = None

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

    action = (action or "").strip().lower()

    if action == "list":
        vp = mgr.get_voice_profile()
        res = (
            f"当前音色: {vp.get('current')}\n"
            f"上一音色设置: {vp.get('previous') or '无'}\n"
            f"默认音色: {vp.get('default')}\n"
            f"可用音色池: {', '.join(vp.get('allowed_pool', ALLOWED_VOICE_POOL))}"
        )
        return ActionResponse(Action.REQLLM, res, None)

    elif action == "restore_previous":
        prev = mgr.restore_previous_voice(source)
        if prev:
            sync_ok, sync_err = _sync_device_voice_profile(conn, _to_device_profile(prev))
            if sync_ok:
                return ActionResponse(Action.REQLLM, f"已为你换回刚才的音色: {prev}，从下一句正式生效啦。", None)
            else:
                return ActionResponse(
                    Action.REQLLM,
                    f"服务端已换回刚才的音色: {prev}，但设备端触摸音效同步失败 ({sync_err})，属于部分成功。",
                    None,
                )
        else:
            return ActionResponse(Action.REQLLM, "没有记录到上一音色设置，无法换回。", None)

    elif action == "restore_default":
        def_v = mgr.restore_default_voice(source)
        if not def_v:
            return ActionResponse(Action.REQLLM, "恢复默认音色失败，请检查自主权限是否开启或系统是否处于暂停状态。", None)
        sync_ok, sync_err = _sync_device_voice_profile(conn, _to_device_profile(def_v))
        if sync_ok:
            return ActionResponse(Action.REQLLM, f"已恢复为默认音色: {def_v}，从下一句正式生效啦。", None)
        else:
            return ActionResponse(
                Action.REQLLM,
                f"服务端已恢复为默认音色: {def_v}，但设备端触摸音效同步失败 ({sync_err})，属于部分成功。",
                None,
            )

    elif action == "switch":
        if not voice_name or voice_name not in ALLOWED_VOICE_POOL:
            return ActionResponse(
                Action.REQLLM,
                f"指定的音色无效。目前支持的音色池只有: {', '.join(ALLOWED_VOICE_POOL)}",
                None,
            )
        success = mgr.set_voice(voice_name, source)
        if success:
            sync_ok, sync_err = _sync_device_voice_profile(conn, _to_device_profile(voice_name))
            if sync_ok:
                return ActionResponse(Action.REQLLM, f"音色已切换为 {voice_name}，从下一句话起开始生效。", None)
            else:
                return ActionResponse(
                    Action.REQLLM,
                    f"服务端音色已切换为 {voice_name}，但设备端触摸音效同步失败 ({sync_err})，属于部分成功。",
                    None,
                )
        else:
            return ActionResponse(Action.REQLLM, "音色切换失败，请检查自主权限是否开启或系统是否处于暂停状态。", None)

    return ActionResponse(Action.REQLLM, f"不支持的操作: {action}", None)
