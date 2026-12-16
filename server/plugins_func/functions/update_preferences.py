"""update_preferences: 保存老大对阿美的称呼/改名要求（跨会话记住）。

只在老大本人亲口提出改称呼或给阿美改名字时调用；工具执行护栏限制仅老大本人可调用。
"""
import json
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.ame_preferences import save_preferences

TAG = __name__
logger = setup_logging()

UPDATE_PREFERENCES_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "update_preferences",
        "description": (
            "保存老大亲口提出的称呼/改名要求，保存后跨会话一直生效。"
            "当老大说“以后叫我XX”“你可以叫XX”“我给你改名叫XX”“你以后叫XX”时调用。"
            "只改称呼她时传 user_call_name；只给阿美改名时传 assistant_name；两个都改就都传。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "user_call_name": {
                    "type": "string",
                    "description": "以后阿美怎么称呼老大（例如：宝贝、小名、昵称）",
                },
                "assistant_name": {
                    "type": "string",
                    "description": "老大给阿美起的新名字",
                },
            },
            "required": [],
        },
    },
}


@register_function("update_preferences", UPDATE_PREFERENCES_FUNCTION_DESC, ToolType.WAIT)
def update_preferences(user_call_name: str = "", assistant_name: str = "") -> ActionResponse:
    try:
        u = (user_call_name or "").strip()
        a = (assistant_name or "").strip()
        if not u and not a:
            return ActionResponse(
                action=Action.REQLLM,
                result=json.dumps(
                    {"ok": False, "error": "empty", "hint": "没听清要改成什么，先问老大想怎么称呼或想给你起什么名字。"},
                    ensure_ascii=False,
                ),
            )
        prefs = save_preferences(user_call_name=u or None, assistant_name=a or None)
        msg_parts = []
        if "user_call_name" in prefs:
            msg_parts.append(f"以后称呼老大为“{prefs['user_call_name']}”")
        if "assistant_name" in prefs:
            msg_parts.append(f"你的名字是“{prefs['assistant_name']}”")
        logger.bind(tag=TAG).info(
            f"称呼偏好已更新: user_call_name={prefs.get('user_call_name', '')}, assistant_name={prefs.get('assistant_name', '')}"
        )
        return ActionResponse(
            action=Action.REQLLM,
            result=json.dumps(
                {
                    "ok": True,
                    "saved": prefs,
                    "hint": "已保存并一直记住。现在立刻用新称呼/新名字自然地回应老大，不要再叫旧称呼。",
                },
                ensure_ascii=False,
            ),
        )
    except Exception as e:
        logger.bind(tag=TAG).error(f"update_preferences 执行失败: {type(e).__name__}: {e}")
        return ActionResponse(
            action=Action.ERROR,
            response="这次没存上，不过我先按你说的改口。",
            result=json.dumps({"ok": False, "error": "save_failed"}, ensure_ascii=False),
        )