"""自主活动与全局控制工具 (Manage Activities & Kill-Switch)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3/工单4)
支持:
1. 查询当前自主活动运行状态、探索额度余量与谈资池状态
2. 一键暂停自主活动 (Kill-Switch) 与恢复自主活动 (仅限主人权限)
"""

from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.autonomous_state import get_state_manager, SourceSnapshot, ExecutionSource, TopicStatus
from core.utils.tool_guard import ToolExecutionGuard

control_activity_desc = {
    "type": "function",
    "function": {
        "name": "control_autonomous_activity",
        "description": (
            "用于查询阿美当前自主活动状态、剩余探索额度，或者在老大明确指令下暂停/恢复自主活动。"
            "当老大说'暂停自主活动'、'暂停探索'、'恢复自主活动'或问'你刚才在忙什么'时调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "pause",
                        "resume",
                        "topics",
                        "restore_volume_override",
                        "restore_brightness_override",
                        "restore_overrides",
                    ],
                    "description": "操作类型：status(查看当前自主状态与配额), pause(暂停自主探索与设备调节), resume(恢复自主活动), topics(查看候选谈资池), restore_volume_override(恢复音量自主调节), restore_brightness_override(恢复亮度自主调节), restore_overrides(恢复全部自主调节)",
                },
            },
            "required": ["action"],
        },
    },
}


@register_function("control_autonomous_activity", control_activity_desc, ToolType.SYSTEM_CTL)
def control_autonomous_activity(conn=None, action: str = None):
    # 兼容直接传 action 的单测或非 conn 场景
    if isinstance(conn, str) and action is None:
        action = conn
        conn = None

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.MASTER)

    action = (action or "").strip().lower()

    if action == "status":
        paused = mgr.is_paused()
        quota = mgr.check_exploration_quota()
        perms = mgr.get_all_permissions()
        cand_topics = mgr.list_topics(status=TopicStatus.CANDIDATE)
        shared_topics = mgr.list_topics(status=TopicStatus.SHARED)
        res = (
            f"【自主活动状态】\n"
            f"- 全局一键止血 (暂停态): {'已暂停' if paused else '正常运行'}\n"
            f"- 探索额度: 1小时内{'还可启动' if quota['can_start_round'] else '已启动过一轮'} (剩余搜索: {quota['searches_left']}次, 剩余读正文: {quota['reads_left']}篇)\n"
            f"- 谈资池: 候选 {len(cand_topics)} 条, 已分享 {len(shared_topics)} 条\n"
            f"- 自主权限总览: 开启 {sum(1 for v in perms.values() if v)} / {len(perms)} 项"
        )
        return ActionResponse(Action.REQLLM, res, None)

    elif action == "topics":
        cand_topics = mgr.list_topics(status=TopicStatus.CANDIDATE)
        if not cand_topics:
            return ActionResponse(Action.REQLLM, "目前谈资池中没有待分享的候选谈资。", None)
        out = [f"- 【{t.get('title')}】{t.get('summary')} (来源: {t.get('url')})" for t in cand_topics[-5:]]
        return ActionResponse(Action.REQLLM, "当前候选谈资池:\n" + "\n".join(out), None)

    elif action == "pause":
        ok = mgr.set_paused(True, source)
        if ok:
            return ActionResponse(Action.REQLLM, "已收到指令：全局自主活动已全部暂停。在此期间我只专心陪伴你正常对话与触摸，不会进行后台主动探索或自主调控。", None)
        else:
            return ActionResponse(Action.REQLLM, "暂停失败：权限不足或非主人指令。", None)

    elif action == "resume":
        ok = mgr.set_paused(False, source)
        if ok:
            return ActionResponse(Action.REQLLM, "已收到指令：自主活动已恢复正常。有空闲且适合的时候我会继续留意有趣的事项。", None)
        else:
            return ActionResponse(Action.REQLLM, "恢复失败：权限不足或非主人指令。", None)

    elif action in ["restore_volume_override", "resume_volume"]:
        ok = mgr.set_manual_override("speaker_volume", False, source)
        if ok:
            return ActionResponse(Action.REQLLM, "已恢复音量自主调节，后续会根据环境与时间微调声音。", None)
        else:
            return ActionResponse(Action.REQLLM, "恢复失败：权限不足或非主人指令。", None)

    elif action in ["restore_brightness_override", "resume_brightness"]:
        ok = mgr.set_manual_override("screen_brightness", False, source)
        if ok:
            return ActionResponse(Action.REQLLM, "已恢复屏幕亮度自主调节。", None)
        else:
            return ActionResponse(Action.REQLLM, "恢复失败：权限不足或非主人指令。", None)

    elif action in ["restore_overrides", "resume_overrides"]:
        ok1 = mgr.set_manual_override("speaker_volume", False, source)
        ok2 = mgr.set_manual_override("screen_brightness", False, source)
        if ok1 and ok2:
            return ActionResponse(Action.REQLLM, "已恢复音量与亮度的自主调节。", None)
        else:
            return ActionResponse(Action.REQLLM, "恢复失败：权限不足或非主人指令。", None)

    return ActionResponse(Action.REQLLM, f"不支持的操作: {action}", None)
