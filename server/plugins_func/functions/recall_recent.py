"""
recall_recent: 只读召回最近的对话事件（观测流），用于"刚才聊了什么"这类问题。

与 search_notes 的分工：
- search_notes 查知识库与项目文档；
- recall_recent 读运行时记忆库的 02-事件/，按最近追加顺序返回，不查文档、不做全文打分。

已知限制：现有事件文件每条只有 HH:MM，没有日期。本工具如实返回 date_known=False，
不推定具体日期。需要严格时间窗的逻辑不得依赖本工具。
"""

import json
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.memory_obsidian import read_recent_events

TAG = __name__
logger = setup_logging()

RECALL_RECENT_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "recall_recent",
        "description": (
            "读取最近几轮真实对话记录（用户与助手分别标注）。"
            "当老大问「刚才聊了什么」「重启前说到哪」「最近说过的事」时调用。"
            "返回的是历史对话，不是用户事实；记录只有时分、没有日期，不要推定日期。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "读最近几轮，默认 10，上限 30",
                    "default": 10,
                },
                "keywords": {
                    "type": "string",
                    "description": "可选，空格分隔的关键词过滤，如：重启 记忆",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最大字符数预算，默认 2000，严格截断",
                    "default": 2000,
                },
            },
            "required": [],
        },
    },
}


@register_function("recall_recent", RECALL_RECENT_FUNCTION_DESC, ToolType.WAIT)
def recall_recent(limit: int = 10, keywords: str = "", max_chars: int = 2000) -> ActionResponse:
    try:
        res = read_recent_events(limit=limit, keywords=keywords, max_chars=max_chars)
        return ActionResponse(
            action=Action.REQLLM, result=json.dumps(res, ensure_ascii=False)
        )
    except Exception as e:
        logger.error(f"recall_recent 执行失败: {type(e).__name__}")
        return ActionResponse(
            action=Action.ERROR,
            response="读取最近对话失败，这次没有拿到内容，请稍后重试。",
            result=json.dumps({"entries": [], "error": "recall_failed"}),
        )
