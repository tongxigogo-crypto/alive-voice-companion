import os
import httpx
from config.logger import setup_logging
from plugins_func.register import (
    register_function,
    ToolType,
    ActionResponse,
    Action,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

_DEFAULT_DESCRIPTION = (
    "联网搜索工具。用于查询互联网实时信息（如今日新闻、最新事件、时事资讯、价格等）。"
    "注意：如果是老大问起以前的事、项目文档、本地笔记或代号，必须使用 search_notes 而非此工具。"
)

WEB_SEARCH_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": _DEFAULT_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词或问题",
                }
            },
            "required": ["query"],
        },
    },
}


def _usable_api_key(value) -> str:
    """过滤模板占位符，返回可用的 key；占位符返回空串，让调用方回退到环境变量 / .env / LLM 配置。

    2026-11-06：公开 config.yaml 的占位符变体（含 xxx）曾漏过旧的精确匹配，导致每次真实搜索都带占位符请求 DeepSeek 而 401。
    """
    if not isinstance(value, str):
        return ""
    value = value.strip()
    lowered = value.lower()
    if lowered in {"sk-xxx", "your_api_key", "your-api-key", "api_key", "placeholder"}:
        return ""
    if "xxx" in lowered or "你的" in value or "your" in lowered or "placeholder" in lowered:
        return ""
    if value.startswith("${") and value.endswith("}"):
        return ""
    return value


async def _search_deepseek(api_key: str, query: str, max_results: int) -> str:
    """调用DeepSeek官方搜索API"""
    url = "https://api.deepseek.com/v1/tools/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "count": max_results,
    }
    logger.bind(tag=TAG).debug(f"DeepSeek搜索请求 | URL: {url} | query: {query} | count: {max_results}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    logger.bind(tag=TAG).debug(f"DeepSeek搜索响应 | status: {response.status_code}")

    if response.status_code != 200:
        logger.bind(tag=TAG).error(
            f"DeepSeek搜索失败 | status: {response.status_code} | body: {response.text}"
        )
        return ""

    data = response.json()
    results = data.get("results", [])
    if not results:
        return ""

    lines = ["【联网搜索结果】"]
    for i, item in enumerate(results[:max_results], 1):
        title = item.get("title", "无标题")
        snippet = item.get("summary", "")
        date = item.get("date", "")
        lines.append(f"{i}. 标题：{title}")
        if date:
            lines.append(f"   日期：{date}")
        if snippet:
            lines.append(f"   摘要：{snippet}")

    return "\n".join(lines)


async def _search_metaso(api_key: str, query: str, max_results: int) -> str:
    """调用秘塔搜索API"""
    url = "https://metaso.cn/api/v1/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "q": query,
        "size": max_results,
        "stream": False,
        "scope": "webpage",
        "includeSummary": True,
        "includeRawContent": False,
        "conciseSnippet": False,
    }
    logger.bind(tag=TAG).debug(f"秘塔搜索请求 | URL: {url} | payload: {payload}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"秘塔搜索响应 | status: {response.status_code}")

    webpages = data.get("webpages", [])
    if not webpages:
        return "未找到相关搜索结果。"

    lines = ["【联网搜索结果】"]
    for i, item in enumerate(webpages, 1):
        title = item.get("title", "无标题")
        snippet = item.get("summary", "")
        date = item.get("date", "")
        lines.append(f"{i}. 标题：{title}")
        if date:
            lines.append(f"   日期：{date}")
        if snippet:
            lines.append(f"   摘要：{snippet}")

    return "\n".join(lines)


async def _search_tavily(api_key: str, query: str, max_results: int) -> str:
    """调用Tavily搜索API"""
    url = "https://api.tavily.com/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "max_results": max_results,
        "search_depth": "advanced",
        "include_answer": "advanced",
    }
    logger.bind(tag=TAG).debug(f"Tavily搜索请求 | URL: {url} | payload: {payload}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"Tavily搜索响应 | status: {response.status_code} | data: {data}")

    results = data.get("results", [])
    if not results:
        return "未找到相关搜索结果。"

    answer = data.get("answer", "")
    lines = [f"【联网搜索结果】\n总结：{answer}"]
    return "\n".join(lines)


async def _search_serply(api_key: str, query: str, max_results: int) -> str:
    """调用Serply搜索API"""
    url = "https://api.serply.io/v1/search"
    headers = {
        "X-Api-Key": api_key,
        "User-Agent": "xiaozhi-esp32-server",
    }
    # Serply单页最多返回10条，且返回条数可能略多于num，需要本地再截断一次
    params = {"q": query, "num": min(max_results, 10)}
    logger.bind(tag=TAG).debug(f"Serply搜索请求 | URL: {url} | params: {params}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0)) as client:
        response = await client.get(url, params=params, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"Serply搜索响应 | status: {response.status_code}")

    if response.status_code != 200:
        detail = data.get("detail", "") if isinstance(data, dict) else ""
        logger.bind(tag=TAG).error(
            f"Serply搜索失败 | status: {response.status_code} | detail: {detail}"
        )
        return "联网搜索请求失败，请检查API Key是否正确。"

    results = data.get("results", [])
    if not results:
        return "未找到相关搜索结果。"

    lines = ["【联网搜索结果】"]
    for i, item in enumerate(results[:max_results], 1):
        title = item.get("title", "无标题")
        snippet = item.get("description", "")
        lines.append(f"{i}. 标题：{title}")
        if snippet:
            lines.append(f"   摘要：{snippet}")

    return "\n".join(lines)


async def _search_bing(query: str, max_results: int = 3) -> str:
    """调用 Bing 搜索获取实时中文资讯（无需 API Key，毫秒级响应）"""
    url = f"https://cn.bing.com/search?q={query}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    logger.bind(tag=TAG).debug(f"Bing搜索请求 | URL: {url} | query: {query}")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.0, connect=3.0), follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            logger.bind(tag=TAG).warning(f"Bing搜索状态异常: {resp.status_code}")
            return "联网搜索请求失败，请稍后重试。"

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for li in soup.find_all("li", class_="b_algo"):
            h2 = li.find("h2")
            p = li.find("p")
            title = h2.get_text(strip=True) if h2 else ""
            snippet = p.get_text(strip=True) if p else ""
            if title:
                results.append((title, snippet))
            if len(results) >= max_results:
                break

        if not results:
            return f"搜索【{query}】未找到有效结果。"

        lines = [f"【联网搜索结果：{query}】"]
        for i, (t, s) in enumerate(results, 1):
            lines.append(f"{i}. 标题：{t}")
            if s:
                lines.append(f"   摘要：{s}")
        return "\n".join(lines)
    except Exception as e:
        logger.bind(tag=TAG).error(f"Bing搜索异常: {e}")
        return f"联网搜索发生异常: {e}"


@register_function("web_search", WEB_SEARCH_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def web_search(conn: "ConnectionHandler", query: str = None):
    logger.bind(tag=TAG).info(f"web_search 被调用 | query={query}")
    if not query:
        return ActionResponse(Action.REQLLM, "请提供搜索关键词。", None)

    web_search_config = conn.config.get("plugins", {}).get("web_search", {})
    provider = web_search_config.get("provider", "deepseek").lower()
    max_results = int(web_search_config.get("max_results", 3))
    logger.bind(tag=TAG).info(f"web_search 配置 | provider={provider} | max_results={max_results}")

    # Bing 搜索无需 API Key，如果指定为 bing 则直接执行
    if provider == "bing":
        try:
            result_text = await _search_bing(query, max_results)
            logger.bind(tag=TAG).info(f"搜索结果组装完成:\n{result_text}")
            return ActionResponse(Action.REQLLM, result_text, None)
        except Exception as e:
            logger.bind(tag=TAG).error(f"Bing搜索失败: {e}")

    # 获取对应provider的API Key：优先显式配置，其次对应环境变量/全局LLM Key/.env文件
    api_key = _usable_api_key(web_search_config.get("api_key", ""))
    if not api_key:
        if provider == "deepseek":
            api_key = _usable_api_key(os.environ.get("DEEPSEEK_API_KEY", ""))
            if not api_key:
                # 尝试从 .env 读取
                server_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                env_path = os.path.join(server_dir, ".env")
                if os.path.exists(env_path):
                    try:
                        import dotenv
                        env_vals = dotenv.dotenv_values(env_path)
                        api_key = _usable_api_key(env_vals.get("DEEPSEEK_API_KEY", ""))
                    except Exception:
                        pass
            if not api_key:
                # 尝试从全局配置中的 LLM.DeepSeekLLM.api_key 读取
                api_key = _usable_api_key(conn.config.get("LLM", {}).get("DeepSeekLLM", {}).get("api_key", ""))
        elif provider == "metaso":
            api_key = _usable_api_key(os.environ.get("METASO_API_KEY", ""))
        elif provider == "tavily":
            api_key = _usable_api_key(os.environ.get("TAVILY_API_KEY", ""))
        elif provider == "serply":
            api_key = _usable_api_key(os.environ.get("SERPLY_API_KEY", ""))

    if not api_key:
        # 无 API Key 时统一降级为 Bing 搜索
        logger.bind(tag=TAG).warning(f"未找到 {provider} API Key，自动降级为 Bing 搜索")
        result_text = await _search_bing(query, max_results)
        return ActionResponse(Action.REQLLM, result_text, None)

    result_text = ""
    try:
        if provider == "deepseek":
            result_text = await _search_deepseek(api_key, query, max_results)
        elif provider == "metaso":
            result_text = await _search_metaso(api_key, query, max_results)
        elif provider == "tavily":
            result_text = await _search_tavily(api_key, query, max_results)
        elif provider == "serply":
            result_text = await _search_serply(api_key, query, max_results)

        if not result_text:
            logger.bind(tag=TAG).warning(f"{provider} 搜索未返回有效结果，降级为 Bing 搜索")
            result_text = await _search_bing(query, max_results)

        logger.bind(tag=TAG).info(f"搜索结果组装完成:\n{result_text}")
    except Exception as e:
        logger.bind(tag=TAG).error(f"联网搜索异常: {e}，自动降级为 Bing 搜索")
        result_text = await _search_bing(query, max_results)

    return ActionResponse(Action.REQLLM, result_text, None)
