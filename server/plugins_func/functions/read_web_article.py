"""正文读取工具 (Read Web Article)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)
安全要求:
1. 仅限公开 HTTP(S)，严禁探测内网私网地址 (防 SSRF)
2. 5秒总超时，最多 2MiB 响应，截取前 6000 字符纯文本
3. 记录探索额度，保留真实 URL 与阅读字数
"""

from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.web_article_fetcher import fetch_web_article
from core.utils.autonomous_state import get_state_manager, SourceSnapshot, ExecutionSource
from core.utils.tool_guard import ToolExecutionGuard

read_web_article_desc = {
    "type": "function",
    "function": {
        "name": "read_web_article",
        "description": (
            "用于阅读公开网页的正文内容。当在搜索中找到具体文章链接、想了解详细内容并向老大汇报或整理谈资时调用。"
            "本工具会自动过滤广告代码，提取纯文本正文（最多阅读6000字）。严禁编造未读到的内容。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要读取正文的公开网页完整 URL（以 http:// 或 https:// 开头）",
                },
            },
            "required": ["url"],
        },
    },
}


@register_function("read_web_article", read_web_article_desc, ToolType.SYSTEM_CTL)
def read_web_article(conn=None, url: str = None):
    # 兼容直接传 url 的调用
    if isinstance(conn, str) and url is None:
        url = conn
        conn = None

    url = str(url or "").strip()
    if not url:
        return ActionResponse(Action.REQLLM, "请提供要阅读的公开网页 URL。", None)

    mgr = get_state_manager()
    if conn is not None and not isinstance(conn, str):
        source = ToolExecutionGuard.resolve_source(conn)
    else:
        source = SourceSnapshot(source=ExecutionSource.AUTONOMOUS)

    # 检查自主探索权限
    if source.source == ExecutionSource.AUTONOMOUS and not mgr.check_permission("P5_explore_public"):
        return ActionResponse(Action.REQLLM, "自主探索公开资料权限 (P5) 未开启或系统处于暂停状态，无法阅读网页。", None)

    # 执行安全正文读取
    res = fetch_web_article(url=url, timeout=5.0, max_bytes=2 * 1024 * 1024, max_chars=6000)

    if res.get("status") != "success":
        err_msg = res.get("error", "未知网络错误")
        return ActionResponse(Action.REQLLM, f"阅读网页失败: {err_msg} (URL: {url})", None)

    final_url = res.get("url", url)
    title = res.get("title", "无标题")
    chars_count = res.get("read_chars", 0)
    is_partial = res.get("is_partial", False)
    content = res.get("content", "")

    import json
    summary_header = f"【成功阅读网页】标题: {title}\n真实URL: {final_url}\n阅读字数: {chars_count} 字{' (已截取前6000字)' if is_partial else ''}\n\n正文内容:\n"
    return ActionResponse(
        action=Action.REQLLM,
        result=json.dumps(res, ensure_ascii=False),
        response=summary_header + content,
    )
