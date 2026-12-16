"""私有笔记与待办事项管理工具 (Manage Autonomous Notes & Todos)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)
支持:
1. 事项五状态管理: pending(待办), running(执行中), deferred(延期), completed(完成), cancelled(取消)
2. 笔记分类: agent_observation(自发推测), agent_todo(自设目标)；明确用户事实走现有记忆库
3. 严格存储在 state/private/，绝不污染老大主知识库与 Git
"""

from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.autonomous_state import get_state_manager, NoteCategory, TodoStatus, SourceSnapshot, ExecutionSource
from core.utils.tool_guard import ToolExecutionGuard

manage_notes_desc = {
    "type": "function",
    "function": {
        "name": "manage_notes",
        "description": "用于记录或查看阿美的私有观察、笔记或待办事项。不会污染老大的主知识库。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "list"],
                    "description": "操作类型：add(新增一条记录), list(查看已有记录)",
                },
                "category": {
                    "type": "string",
                    "enum": ["agent_observation", "agent_todo", "user_fact"],
                    "description": "笔记分类：agent_observation(自己日常的观察与推测), agent_todo(自己的待办/探索计划)。注意：用户明确告知的事实走现有记忆机制，不存入私有笔记库",
                },
                "content": {
                    "type": "string",
                    "description": "新增记录时的具体文本内容",
                },
            },
            "required": ["action"],
        },
    },
}

manage_todos_desc = {
    "type": "function",
    "function": {
        "name": "manage_todos",
        "description": "用于管理阿美的未完事项与长期跟进进度（如老大叮嘱的某个研究、自己感兴趣的某个机器人动作）。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "update", "list"],
                    "description": "操作类型：add(新建事项), update(更新事项状态/进度), list(列出事项)",
                },
                "todo_id": {
                    "type": "string",
                    "description": "更新事项时的事项ID (如 todo_1720000_1)",
                },
                "title": {
                    "type": "string",
                    "description": "事项标题（新建时必填）",
                },
                "status": {
                    "type": "string",
                    "enum": ["pending", "running", "deferred", "completed", "cancelled"],
                    "description": "事项状态：pending(待办), running(进行中), deferred(延期), completed(已完成), cancelled(已取消)",
                },
                "progress": {
                    "type": "integer",
                    "description": "当前进度百分比 (0-100)",
                },
                "next_check_time": {
                    "type": "string",
                    "description": "下次检查/跟进时间 (如 2026-11-08T10:00:00 或 '周末')",
                },
                "notes": {
                    "type": "string",
                    "description": "跟进备注或说明",
                },
            },
            "required": ["action"],
        },
    },
}


@register_function("manage_notes", manage_notes_desc, ToolType.SYSTEM_CTL)
def manage_notes(conn=None, action: str = None, category: str = None, content: str = None):
    # 兼容直接传 action 的单测或非 conn 场景
    if isinstance(conn, str) and action is None:
        action = conn
        conn = None

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

    if source.source == ExecutionSource.AUTONOMOUS and not mgr.check_permission("P4_manage_notes"):
        return ActionResponse(Action.REQLLM, "私有笔记管理权限 (P4) 未开启或系统处于暂停状态。", None)

    action = (action or "").strip().lower()

    if action == "add":
        if not content:
            return ActionResponse(Action.REQLLM, "新增笔记失败：内容不能为空。", None)

        if category == "user_fact":
            return ActionResponse(
                Action.REQLLM,
                "【提示】用户事实（user_fact）已由现有长期记忆库在对话中自动沉淀提炼，私有状态库严禁另立事实库。若是你自己的推测与观察，请使用 agent_observation 分类。",
                None,
            )

        cat_enum = NoteCategory.AGENT_OBSERVATION
        if category == "agent_todo":
            cat_enum = NoteCategory.AGENT_TODO

        note_id = mgr.add_note(cat_enum, content, source)
        if note_id:
            return ActionResponse(Action.REQLLM, f"已为你记下私有笔记 [{cat_enum.value}]: {content} (ID: {note_id})", None)
        else:
            return ActionResponse(Action.REQLLM, "记笔记失败：系统处于暂停状态或状态损坏。", None)

    elif action == "list":
        cat_enum = None
        if category in [c.value for c in NoteCategory]:
            cat_enum = NoteCategory(category)
        notes = mgr.list_notes(cat_enum)
        if not notes:
            return ActionResponse(Action.REQLLM, "目前还没有记录相关的私有笔记。", None)
        out = [f"- [{n['category']}] {n['content']} (时间: {n['created_at']})" for n in notes[-10:]]
        return ActionResponse(Action.REQLLM, "最近的私有笔记记录:\n" + "\n".join(out), None)

    return ActionResponse(Action.REQLLM, f"不支持的操作: {action}", None)


@register_function("manage_todos", manage_todos_desc, ToolType.SYSTEM_CTL)
def manage_todos(
    conn=None,
    action: str = None,
    todo_id: str = None,
    title: str = None,
    status: str = None,
    progress: int = None,
    next_check_time: str = None,
    notes: str = None,
):
    # 兼容直接传 action 的单测或非 conn 场景
    if isinstance(conn, str) and action is None:
        action = conn
        conn = None

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

    if source.source == ExecutionSource.AUTONOMOUS and not mgr.check_permission("P4_manage_notes"):
        return ActionResponse(Action.REQLLM, "待办事项管理权限 (P4) 未开启或系统处于暂停状态。", None)

    action = (action or "").strip().lower()

    if action == "add":
        if not title:
            return ActionResponse(Action.REQLLM, "新建事项失败：标题不能为空。", None)
        new_id = mgr.add_todo(title=title, source=source, next_check_time=next_check_time or "", notes=notes or "")
        if new_id:
            return ActionResponse(Action.REQLLM, f"已建立新事项: {title} (ID: {new_id}, 状态: 待办)", None)
        else:
            return ActionResponse(Action.REQLLM, "新建事项失败：系统处于暂停状态或状态损坏。", None)

    elif action == "update":
        if not todo_id:
            return ActionResponse(Action.REQLLM, "更新事项失败：必须提供 todo_id。", None)
        status_enum = None
        if status:
            try:
                status_enum = TodoStatus(status)
            except ValueError:
                return ActionResponse(
                    Action.REQLLM,
                    f"不支持的事项状态: {status}，允许值: pending, running, deferred, completed, cancelled",
                    None,
                )
        try:
            ok = mgr.update_todo(
                todo_id=todo_id,
                source=source,
                status=status_enum,
                progress=progress,
                next_check_time=next_check_time,
                notes=notes,
            )
        except ValueError as e:
            return ActionResponse(Action.REQLLM, f"更新事项失败：{e}", None)

        if ok:
            return ActionResponse(Action.REQLLM, f"事项 {todo_id} 已更新完成。", None)
        else:
            return ActionResponse(Action.REQLLM, f"更新事项失败：未找到对应事项或属于终态不可逆转 (ID: {todo_id})。", None)

    elif action == "list":
        status_enum = None
        if status:
            try:
                status_enum = TodoStatus(status)
            except ValueError:
                pass
        todos = mgr.list_todos(status_enum)
        if not todos:
            return ActionResponse(Action.REQLLM, "目前没有相关的事项记录。", None)
        out = []
        for t in todos[-10:]:
            out.append(f"- [{t['status']}] {t['title']} (进度: {t['progress']}%, 下次检查: {t['next_check_time'] or '无'}, ID: {t['id']})")
        return ActionResponse(Action.REQLLM, "当前事项列表:\n" + "\n".join(out), None)

    return ActionResponse(Action.REQLLM, f"不支持的操作: {action}", None)
