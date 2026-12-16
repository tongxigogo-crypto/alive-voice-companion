"""主动申请新能力工具 (Apply Capability)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)
规范:
1. 缺少必要工具时主动向老大提交申请，说明用途与代价
2. 存入私有运行状态 notes.jsonl (agent_todo)，不强行越权或安装
3. 申请不等于获得授权，由老大决定是否开放
"""

from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.autonomous_state import get_state_manager, NoteCategory, SourceSnapshot, ExecutionSource
from core.utils.tool_guard import ToolExecutionGuard

apply_capability_desc = {
    "type": "function",
    "function": {
        "name": "apply_capability",
        "description": (
            "用于在发现自己缺少某个必要能力（如某种特殊传感器读取、某类外部系统控制）时，向老大提交规范的能力申请。"
            "申请会存入阿美的自设目标中，并向老大清楚说明想做什么、需要什么工具以及预计的用途。严禁自行越权越界。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "capability_name": {
                    "type": "string",
                    "description": "申请的新能力名称（如：'外壳顶部电容触摸读取'、'B站视频字幕抓取'）",
                },
                "reason": {
                    "type": "string",
                    "description": "为什么需要该能力，能为老大或自身带来什么实际体验",
                },
                "estimated_cost": {
                    "type": "string",
                    "description": "预计代价或注意事项（如：需要固件加引脚、需要配置独立API等）",
                },
            },
            "required": ["capability_name", "reason"],
        },
    },
}


@register_function("apply_capability", apply_capability_desc, ToolType.SYSTEM_CTL)
def apply_capability(conn=None, capability_name: str = None, reason: str = None, estimated_cost: str = None):
    # 兼容直接传参数的单测或非 conn 场景
    if isinstance(conn, str) and reason is None and capability_name is not None:
        reason = capability_name
        capability_name = conn
        conn = None

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

    if source.source == ExecutionSource.AUTONOMOUS and not mgr.check_permission("P7_apply_capability"):
        return ActionResponse(Action.REQLLM, "申请新能力权限 (P7) 未开启或系统处于暂停状态。", None)

    content = f"【能力申请】名称: {capability_name} | 用途: {reason} | 预计代价: {estimated_cost or '待评估'}"
    note_id = mgr.add_note(NoteCategory.AGENT_TODO, content, source)

    reply = (
        f"我已经把对「{capability_name}」的想法正式记在我的自设清单里啦 (编号: {note_id})。\n"
        f"原因: {reason}\n"
        f"这件事不着急，等老大你有空或者觉得合适的时候咱们再琢磨是否支持～"
    )
    return ActionResponse(Action.REQLLM, reply, None)
