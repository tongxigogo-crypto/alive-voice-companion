"""统一执行检查与安全护栏 (Tool Execution Guard)
执行规格依据: 50-阿美/09-活人感单版升级执行规格-v1.1 (工单4)

核心保障:
1. 权限检查覆盖单次、批量、后台及设备 MCP 调用；检查可信执行来源，不相信模型自报的“主人要求”。
2. 主人指令可覆盖自主偏好；旁人正常交流不能修改权限、解除静音或更换持久偏好。
3. 启用时先读取设备真实状态，不突然改音量或亮度。
4. 自主音量默认范围20–80，亮度10–80，每次最多调整10点、五分钟内最多一次。
5. 主人手动设置后，该属性保持手动覆盖锁存，直到明确恢复自主调节，不自动过期抢回。
6. 全局暂停(Kill-Switch)时禁止自主活动执行工具；control_computer 绝对禁止自主后台直接操作。
7. 正文读取与搜索消费滚动1小时额度配额 (3次搜索，5篇读取)。
"""

import time
import json
from contextvars import ContextVar
from typing import Dict, Any, Tuple, Optional
from config.logger import setup_logging
from plugins_func.register import Action, ActionResponse
from core.utils.autonomous_state import (
    get_state_manager,
    SourceSnapshot,
    ExecutionSource,
)

TAG = __name__
logger = setup_logging()

# 协程/线程级绑定的活跃回合快照，全链路传递，杜绝全局/共享连接污染
_active_source_snapshot_var: ContextVar[Optional[SourceSnapshot]] = ContextVar(
    "_active_source_snapshot_var", default=None
)


def _extract_device_id(conn) -> Optional[str]:
    if conn is None:
        return None
    for attr in ("device_id", "mac_address", "client_id"):
        val = getattr(conn, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    headers = getattr(conn, "headers", None)
    if isinstance(headers, dict):
        for h in ("device-id", "device_id", "mac", "mac-address", "client-id"):
            val = headers.get(h)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


class ToolExecutionGuard:
    """统一执行检查与安全护栏"""

    @classmethod
    def set_active_source_snapshot(cls, snapshot: Optional[SourceSnapshot]):
        """在当前调用上下文设置活跃来源快照"""
        return _active_source_snapshot_var.set(snapshot)

    @classmethod
    def reset_active_source_snapshot(cls, token):
        """重置当前调用上下文来源快照"""
        try:
            _active_source_snapshot_var.reset(token)
        except Exception:
            pass

    @classmethod
    def resolve_source(
        cls, conn=None, source_snapshot: Optional[SourceSnapshot] = None
    ) -> SourceSnapshot:
        """从显式参数、调用上下文或连接获取不可被模型篡改的执行来源快照"""
        # 1. 显式传入的可信快照（最高优先级，直接固化）
        if isinstance(source_snapshot, SourceSnapshot):
            return source_snapshot

        # 2. 当前协程/线程上下文绑定的来源快照 (防止跨回合异步污染)
        ctx_snap = _active_source_snapshot_var.get()
        if isinstance(ctx_snap, SourceSnapshot):
            return ctx_snap

        # 3. 检查 conn 携带的不可变快照或回合快照字典
        if conn is not None:
            turn_id = getattr(conn, "current_turn_id", None)
            if turn_id and hasattr(conn, "turn_source_snapshots"):
                snap = conn.turn_source_snapshots.get(turn_id)
                if isinstance(snap, SourceSnapshot):
                    return snap

            existing = getattr(conn, "current_source_snapshot", None)
            if isinstance(existing, SourceSnapshot):
                return existing

        # 4. 兜底判定真实物理来源（绝不修改连接对象字段，只读生成快照）
        curr_turn = getattr(conn, "current_turn_id", None) or getattr(conn, "sentence_id", None) or ""
        curr_sess = getattr(conn, "session_id", "") or ""
        if getattr(conn, "is_autonomous_task", False) is True:
            return SourceSnapshot(
                source=ExecutionSource.AUTONOMOUS,
                speaker_label="阿美自主后台",
                turn_id=curr_turn,
                session_id=curr_sess,
            )
        elif getattr(conn, "is_touch_event", False) is True:
            return SourceSnapshot(
                source=ExecutionSource.TOUCH,
                speaker_label="物理触摸",
                turn_id=curr_turn,
                session_id=curr_sess,
            )
        elif getattr(conn, "last_speaker_is_master", False) is True:
            return SourceSnapshot(
                source=ExecutionSource.MASTER,
                speaker_label="老大",
                turn_id=curr_turn,
                session_id=curr_sess,
            )
        else:
            speaker_name = getattr(conn, "current_speaker", None) or "旁人"
            return SourceSnapshot(
                source=ExecutionSource.BYSTANDER,
                speaker_label=speaker_name,
                turn_id=curr_turn,
                session_id=curr_sess,
            )

    @classmethod
    def intercept_pre_execution(
        cls,
        conn,
        tool_name: str,
        arguments: Dict[str, Any],
        source_snapshot: Optional[SourceSnapshot] = None,
    ) -> Tuple[bool, Optional[ActionResponse], Dict[str, Any]]:
        """在工具真正执行前执行权限检查与参数清洗

        Returns:
            (allowed, optional_rejected_response, sanitized_arguments)
        """
        source = cls.resolve_source(conn, source_snapshot=source_snapshot)
        mgr = get_state_manager()
        args = dict(arguments or {})

        # ----------------------------------------------------
        # 1. 全局止血暂停 (Kill-Switch) 与运行代次检查
        # ----------------------------------------------------
        if mgr.is_paused():
            # 自主任务在暂停状态下一律禁止执行任何工具
            if source.source == ExecutionSource.AUTONOMOUS:
                logger.bind(tag=TAG).warning(
                    f"[Guard] 全局自主活动已暂停，拦截自主工具调用: {tool_name}"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【自主活动已暂停】当前处于一键暂停状态，自主任务已停止执行任何工具。",
                    ),
                    args,
                )

        if source.source == ExecutionSource.AUTONOMOUS:
            src_gen = getattr(source, "generation", None)
            if isinstance(src_gen, int) and src_gen < mgr.get_generation():
                logger.bind(tag=TAG).warning(
                    f"[Guard] 拦截旧代次自主任务调用工具: {tool_name} (任务代次: {src_gen}, 当前代次: {mgr.get_generation()})"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【自主任务已失效】当前任务属于已暂停废弃的旧代次，已禁止执行工具。",
                    ),
                    args,
                )

        # ----------------------------------------------------
        # 2. 电脑控制 (control_computer)
        # ----------------------------------------------------
        if tool_name == "control_computer":
            if source.source == ExecutionSource.AUTONOMOUS:
                logger.bind(tag=TAG).error(
                    "[Guard] 拦截自主后台尝试调用 control_computer！严禁自主操作 Mac"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【安全拦截】阿美自主后台严禁未经授权直接控制电脑！",
                    ),
                    args,
                )
            if not source.is_master:
                logger.bind(tag=TAG).warning(
                    f"[Guard] 拦截旁人【{source.speaker_label}】尝试调用 control_computer"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【安全拦截】只有老大本人可以授权控制电脑哦。",
                    ),
                    args,
                )

        # ----------------------------------------------------
        # 2.1 称呼/改名偏好 (update_preferences)：仅老大本人可改
        # ----------------------------------------------------
        if tool_name == "update_preferences":
            if not source.is_master:
                logger.bind(tag=TAG).warning(
                    f"[Guard] 拦截非老大【{source.speaker_label}】尝试调用 update_preferences"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】只有老大本人可以改称呼或给阿美改名。",
                    ),
                    args,
                )

        # ----------------------------------------------------
        # 3. 设备喇叭音量调节 (self.audio_speaker.set_volume / self_audio_speaker_set_volume / set_volume)
        # ----------------------------------------------------
        if tool_name in [
            "self.audio_speaker.set_volume",
            "self_audio_speaker_set_volume",
            "set_volume",
            "audio_speaker.set_volume",
        ]:
            # 旁人不能改阿美音量
            if not source.is_master and source.source != ExecutionSource.AUTONOMOUS:
                logger.bind(tag=TAG).warning(
                    f"[Guard] 旁人【{source.speaker_label}】尝试修改音量，已拦截"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的声音大小听老大的，别人不可以偷偷改哦。",
                    ),
                    args,
                )

            # 主人明确调节：建立手动覆盖锁存，不限制主人设定的合法数值（除非显式指定恢复自主调节）
            dev_id = _extract_device_id(conn)
            if source.is_master:
                if args.get("manual_override") is False or args.get("restore_auto") is True:
                    mgr.set_manual_override("speaker_volume", False, source)
                else:
                    mgr.set_manual_override("speaker_volume", True, source)
                if "volume" in args:
                    try:
                        vol = int(round(float(args["volume"])))
                    except (ValueError, TypeError):
                        vol = 50
                    args["volume"] = vol
                    if conn is not None:
                        conn.cached_speaker_volume = vol
                    if vol == 0:
                        if conn is not None:
                            conn.is_muted = True
                            conn.is_device_muted = True
                        if dev_id:
                            mgr.set_device_muted(dev_id, True)
                    else:
                        if conn is not None and (getattr(conn, "is_muted", False) or getattr(conn, "is_device_muted", False)):
                            conn.is_muted = False
                            conn.is_device_muted = False
                        if dev_id:
                            mgr.set_device_muted(dev_id, False)
                return True, None, args

            # 自主调节：受限于权限、手动覆盖、静音、范围、步长与频次
            if source.source == ExecutionSource.AUTONOMOUS:
                if not mgr.check_permission("P3_device_adjust"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】自主设备调节权限(P3)未开启。",
                        ),
                        args,
                    )
                if mgr.is_manual_override("speaker_volume"):
                    logger.bind(tag=TAG).info(
                        "[Guard] 音量处于主人手动覆盖状态，自主调节已跳过"
                    )
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】音量当前为主人手动设置，阿美不主动改动。",
                        ),
                        args,
                    )

                cached_vol_raw = getattr(conn, "cached_speaker_volume", None) if conn else None
                is_muted_state = (
                    getattr(conn, "is_muted", False)
                    or getattr(conn, "is_device_muted", False)
                    or (cached_vol_raw is not None and cached_vol_raw == 0)
                    or (dev_id is not None and mgr.is_device_muted(dev_id))
                )
                if is_muted_state:
                    logger.bind(tag=TAG).warning("[Guard] 设备当前处于静音状态(或音量为0)，禁止自主调节音量")
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】设备当前处于静音状态(或音量为0)，禁止自主调节音量。",
                        ),
                        args,
                    )

                # 频次限制：按稳定设备身份保留5分钟冷却，重连无法绕过
                now_ts = time.time()
                if dev_id:
                    last_auto_ts = max(
                        mgr.get_device_cooldown(dev_id, "volume"),
                        getattr(conn, "_last_auto_volume_ts", 0.0) if conn else 0.0,
                    )
                else:
                    last_auto_ts = getattr(conn, "_last_auto_volume_ts", 0.0) if conn else 0.0

                if now_ts - last_auto_ts < 300:
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】五分钟内已进行过音量调整，暂不频繁变动。",
                        ),
                        args,
                    )

                if cached_vol_raw is None:
                    logger.bind(tag=TAG).warning("[Guard] 设备当前真实音量未知，自主调节跳过")
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】设备当前真实音量未知，禁止盲目调节。",
                        ),
                        args,
                    )

                try:
                    cached_vol = int(cached_vol_raw)
                except (ValueError, TypeError):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】设备当前真实音量状态无效，禁止盲目调节。",
                        ),
                        args,
                    )

                raw_vol = args.get("volume", cached_vol)
                try:
                    target_vol = int(round(float(raw_vol)))
                except (ValueError, TypeError):
                    target_vol = cached_vol

                # 依据真实值同时满足范围 [20, 80] 和步长 [cached_vol - 10, cached_vol + 10]
                allowed_min = max(20, cached_vol - 10)
                allowed_max = min(80, cached_vol + 10)

                if allowed_min > allowed_max:
                    logger.bind(tag=TAG).warning(
                        f"[Guard] 设备当前音量({cached_vol})与目标安全区间[20, 80]无合法步长交集，自主调节跳过"
                    )
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response=f"【自主调整跳过】当前音量({cached_vol})与安全区间[20, 80]无合法步长交集，跳过调节。",
                        ),
                        args,
                    )

                target_vol = max(allowed_min, min(allowed_max, target_vol))

                if dev_id:
                    mgr.set_device_cooldown(dev_id, "volume", now_ts)
                if conn is not None:
                    conn._last_auto_volume_ts = now_ts
                    conn.cached_speaker_volume = target_vol

                args["volume"] = target_vol
                return True, None, args

        # ----------------------------------------------------
        # 3.5 静音控制 (self.audio_speaker.set_mute / self_audio_speaker_set_mute / set_mute)
        # ----------------------------------------------------
        if tool_name in [
            "self.audio_speaker.set_mute",
            "self_audio_speaker_set_mute",
            "set_mute",
            "audio_speaker.set_mute",
        ]:
            if source.source == ExecutionSource.AUTONOMOUS:
                logger.bind(tag=TAG).warning("[Guard] 自主后台严禁擅自修改或解除静音设置")
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【安全拦截】阿美自主后台严禁擅自修改或解除静音设置。",
                    ),
                    args,
                )
            if not source.is_master:
                logger.bind(tag=TAG).warning(
                    f"[Guard] 旁人【{source.speaker_label}】尝试修改静音状态，已拦截"
                )
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的静音状态听老大的，别人不可以更改哦。",
                    ),
                    args,
                )

            # 主人合法控制静音状态
            is_muted_val = (
                args.get("mute")
                if "mute" in args
                else args.get("muted")
                if "muted" in args
                else args.get("is_muted")
            )
            if is_muted_val is not None:
                muted_bool = bool(is_muted_val)
                if conn is not None:
                    conn.is_muted = muted_bool
                    conn.is_device_muted = muted_bool
                dev_id = _extract_device_id(conn)
                if dev_id:
                    mgr.set_device_muted(dev_id, muted_bool)
            return True, None, args

        # ----------------------------------------------------
        # 4. 屏幕亮度调节 (self.screen.set_brightness / self_screen_set_brightness / set_brightness)
        # ----------------------------------------------------
        if tool_name in [
            "self.screen.set_brightness",
            "self_screen_set_brightness",
            "set_brightness",
            "screen.set_brightness",
        ]:
            if not source.is_master and source.source != ExecutionSource.AUTONOMOUS:
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的屏幕亮度听老大的，别人不可以偷偷改哦。",
                    ),
                    args,
                )

            dev_id = _extract_device_id(conn)
            if source.is_master:
                if args.get("manual_override") is False or args.get("restore_auto") is True:
                    mgr.set_manual_override("screen_brightness", False, source)
                else:
                    mgr.set_manual_override("screen_brightness", True, source)
                if "brightness" in args:
                    try:
                        b = int(round(float(args["brightness"])))
                    except (ValueError, TypeError):
                        b = 50
                    args["brightness"] = b
                    if conn is not None:
                        conn.cached_screen_brightness = b
                return True, None, args

            if source.source == ExecutionSource.AUTONOMOUS:
                if not mgr.check_permission("P3_device_adjust"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】自主设备调节权限(P3)未开启。",
                        ),
                        args,
                    )
                if mgr.is_manual_override("screen_brightness"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】屏幕亮度当前为主人手动设置，阿美不主动改动。",
                        ),
                        args,
                    )

                # 频次限制：按稳定设备身份保留5分钟冷却，重连无法绕过
                now_ts = time.time()
                if dev_id:
                    last_auto_ts = max(
                        mgr.get_device_cooldown(dev_id, "brightness"),
                        getattr(conn, "_last_auto_brightness_ts", 0.0) if conn else 0.0,
                    )
                else:
                    last_auto_ts = getattr(conn, "_last_auto_brightness_ts", 0.0) if conn else 0.0

                if now_ts - last_auto_ts < 300:
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】五分钟内已进行过亮度调整，暂不频繁变动。",
                        ),
                        args,
                    )

                cached_b_raw = getattr(conn, "cached_screen_brightness", None) if conn else None
                if cached_b_raw is None:
                    logger.bind(tag=TAG).warning("[Guard] 设备当前真实亮度未知，自主调节跳过")
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】设备当前真实亮度未知，禁止盲目调节。",
                        ),
                        args,
                    )

                try:
                    cached_b = int(cached_b_raw)
                except (ValueError, TypeError):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】设备当前真实亮度状态无效，禁止盲目调节。",
                        ),
                        args,
                    )

                raw_b = args.get("brightness", cached_b)
                try:
                    target_b = int(round(float(raw_b)))
                except (ValueError, TypeError):
                    target_b = cached_b

                # 依据真实值同时满足范围 [10, 80] 和步长 [cached_b - 10, cached_b + 10]
                allowed_min = max(10, cached_b - 10)
                allowed_max = min(80, cached_b + 10)

                if allowed_min > allowed_max:
                    logger.bind(tag=TAG).warning(
                        f"[Guard] 设备当前亮度({cached_b})与目标安全区间[10, 80]无合法步长交集，自主调节跳过"
                    )
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response=f"【自主调整跳过】当前亮度({cached_b})与安全区间[10, 80]无合法步长交集，跳过调节。",
                        ),
                        args,
                    )

                target_b = max(allowed_min, min(allowed_max, target_b))

                if dev_id:
                    mgr.set_device_cooldown(dev_id, "brightness", now_ts)
                if conn is not None:
                    conn._last_auto_brightness_ts = now_ts
                    conn.cached_screen_brightness = target_b

                args["brightness"] = target_b
                return True, None, args

        # ----------------------------------------------------
        # 5. 正文读取与网络搜索额度 (read_web_article / web_search)
        # ----------------------------------------------------
        if source.source == ExecutionSource.AUTONOMOUS:
            if tool_name == "read_web_article":
                if not mgr.check_permission("P5_explore_public"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【权限未开启】自主探索公开资料权限(P5)未开启。",
                        ),
                        args,
                    )
                if not mgr.consume_read_quota():
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【探索额度用尽】本小时正文读取已达上限(5篇)，已自动暂停本轮探索。",
                        ),
                        args,
                    )
            elif tool_name == "web_search":
                if not mgr.check_permission("P5_explore_public"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【权限未开启】自主探索公开资料权限(P5)未开启。",
                        ),
                        args,
                    )
                if not mgr.consume_search_quota():
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【探索额度用尽】本小时网络搜索已达上限(3次)，已自动暂停本轮探索。",
                        ),
                        args,
                    )

        # ----------------------------------------------------
        # 6. 音色切换 (select_voice)
        # ----------------------------------------------------
        if tool_name == "select_voice":
            act = str(args.get("action", "")).strip().lower()
            if not source.is_master and source.source != ExecutionSource.AUTONOMOUS:
                if act in ["switch", "restore_previous", "restore_default"]:
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【权限提示】阿美的声音由老大做主，别人不可以修改哦。",
                        ),
                        args,
                    )
            elif source.source == ExecutionSource.AUTONOMOUS:
                if act in ["switch", "restore_previous", "restore_default"]:
                    if not mgr.check_permission("P2_voice_choice"):
                        return (
                            False,
                            ActionResponse(
                                action=Action.RESPONSE,
                                response="【自主调整跳过】音色自主切换权限(P2)未开启。",
                            ),
                            args,
                        )

        # ----------------------------------------------------
        # 7. 自主活动与权限管理 (control_autonomous_activity / apply_capability)
        # ----------------------------------------------------
        if tool_name == "control_autonomous_activity":
            act = str(args.get("action", "")).strip().lower()
            if not source.is_master:
                if source.source == ExecutionSource.AUTONOMOUS:
                    if act not in ["status", "topics"]:
                        return (
                            False,
                            ActionResponse(
                                action=Action.RESPONSE,
                                response="【安全拦截】阿美自主后台严禁擅自修改自主活动运行状态或恢复覆盖锁存。",
                            ),
                            args,
                        )
                else:
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【权限提示】阿美的自主活动和系统权限仅限老大管理。",
                        ),
                        args,
                    )
        elif tool_name == "apply_capability":
            if not source.is_master and source.source != ExecutionSource.AUTONOMOUS:
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的自主活动和系统权限仅限老大管理。",
                    ),
                    args,
                )
            if source.source == ExecutionSource.AUTONOMOUS:
                if not mgr.check_permission("P7_apply_capability"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主权限未开启】主动申请新能力权限(P7)未开启。",
                        ),
                        args,
                    )

        # ----------------------------------------------------
        # 8. 角色性格切换 (change_role)
        # ----------------------------------------------------
        if tool_name == "change_role":
            if not source.is_master:
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的角色性格和人设听老大的，别人不可以偷偷修改哦。",
                    ),
                    args,
                )

        # ----------------------------------------------------
        # 9. 私有笔记与事项管理 (manage_notes / manage_todos)
        # ----------------------------------------------------
        if tool_name in ["manage_notes", "manage_todos"]:
            if not source.is_master and source.source != ExecutionSource.AUTONOMOUS:
                return (
                    False,
                    ActionResponse(
                        action=Action.RESPONSE,
                        response="【权限提示】阿美的私有笔记与待办事项仅限老大管理哦。",
                    ),
                    args,
                )
            if source.source == ExecutionSource.AUTONOMOUS:
                if not mgr.check_permission("P4_manage_notes"):
                    return (
                        False,
                        ActionResponse(
                            action=Action.RESPONSE,
                            response="【自主调整跳过】管理私有观察与事项权限(P4)未开启。",
                        ),
                        args,
                    )

        return True, None, args

    @classmethod
    def post_execution_update(
        cls,
        conn,
        tool_name: str,
        arguments: Dict[str, Any],
        result: ActionResponse,
        source_snapshot: Optional[SourceSnapshot] = None,
    ):
        """工具执行后的状态感知与持久化更新"""
        if tool_name in [
            "self.get_device_status",
            "self_get_device_status",
            "get_device_status",
        ]:
            try:
                raw_data = getattr(result, "result", None) or getattr(result, "response", None)
                status_dict = None
                if isinstance(raw_data, dict):
                    status_dict = raw_data
                elif isinstance(raw_data, str) and "{" in raw_data:
                    start_idx = raw_data.find("{")
                    end_idx = raw_data.rfind("}")
                    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
                        status_dict = json.loads(raw_data[start_idx : end_idx + 1])
                    else:
                        status_dict = json.loads(raw_data)

                if isinstance(status_dict, dict):
                    dev_id = _extract_device_id(conn)
                    speaker = status_dict.get("audio_speaker", {})
                    if isinstance(speaker, dict):
                        vol = None
                        if "volume" in speaker and conn is not None:
                            try:
                                vol = int(speaker["volume"])
                                conn.cached_speaker_volume = vol
                            except (ValueError, TypeError):
                                pass

                        # 冻结固件以 volume=0 表示静音；
                        # 若 volume==0，或者固件明确报告 muted/is_muted 为 True，均视为静音！
                        # 只有在 volume > 0 且明确未静音时，才允许解除静音锁存。
                        is_muted_val = speaker.get("muted") if "muted" in speaker else speaker.get("is_muted")
                        if vol is not None and vol == 0:
                            effective_muted = True
                        elif is_muted_val is not None:
                            effective_muted = bool(is_muted_val)
                        else:
                            effective_muted = None

                        if effective_muted is not None and conn is not None:
                            conn.is_muted = effective_muted
                            conn.is_device_muted = effective_muted
                            if dev_id:
                                get_state_manager().set_device_muted(dev_id, effective_muted)
                    screen = status_dict.get("screen", {})
                    if isinstance(screen, dict) and "brightness" in screen and conn is not None:
                        try:
                            conn.cached_screen_brightness = int(screen["brightness"])
                        except (ValueError, TypeError):
                            pass
            except Exception as e:
                logger.bind(tag=TAG).debug(f"[Guard] 解析设备状态回执异常: {e}")
