"""
control_computer: 本机 Mac 电脑受控操作插件
- 严格遵循白名单：open_app, volume_up, volume_down, mute, screenshot, lock_screen, system_status
- 硬红线：绝对不执行 rm/mv、不执行任意 shell、不用 shell=True、敏感路径不可触碰
- 写操作二次确认：open_app, screenshot, lock_screen 首次调用需老大口头确认，记录到 conn.pending_action
- 拒绝与确认保持阿美阳光机敏的口吻，杜绝机械客服腔
"""

import os
import re
import time
import subprocess
from datetime import datetime
from typing import TYPE_CHECKING
from config.logger import setup_logging
from plugins_func.register import (
    register_function,
    ToolType,
    ActionResponse,
    Action,
)

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

CONTROL_COMPUTER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "control_computer",
        "description": "控制老大的 Mac 电脑（注意：仅限老大明确要求控制 Mac 电脑时使用！如果老大说'你声音太小/阿美调大音量'，绝对不要调用此工具，必须调用 self_audio_speaker_set_volume 调阿美自己的板子喇叭）。白名单：打开应用、调节Mac电脑音量、Mac电脑截图、Mac电脑锁屏、查看Mac电脑系统状态、打开网页(open_url)、在当前应用输入文字(type_text)、快捷键(key_press)、回车确认(press_enter)。写操作（打开应用/截图/锁屏/打开网页/输入文字/按快捷键/按回车）需二次确认，其他操作一律拒绝。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "动作名，必须严格在白名单内：open_app（打开应用）, volume_up（调大音量）, volume_down（调小音量）, mute（切换静音）, screenshot（屏幕截图）, lock_screen（锁屏）, system_status（查看系统状态）, open_url（打开网址）, type_text（输入文字）, key_press（快捷键如cmd+c/cmd+v/cmd+f等）, press_enter（回车）",
                    "enum": [
                        "open_app",
                        "volume_up",
                        "volume_down",
                        "mute",
                        "screenshot",
                        "lock_screen",
                        "system_status",
                        "open_url",
                        "type_text",
                        "key_press",
                        "press_enter",
                    ],
                },
                "target": {
                    "type": "string",
                    "description": "目标参数，如应用名称（open_app 时填写如微信/Safari）、网页URL（open_url 时填写如https://www.taobao.com）、文字内容（type_text 时填写如搜索词/输入内容）、快捷键名（key_press 时填写如cmd+c/cmd+v/cmd+f）",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "写操作（打开应用/截图/锁屏/打开网址/输入文字/快捷键/回车）是否已经过老大口头明确确认。第一次提出时必须为 false；老大明确确认（如'开吧'、'好的'、'同意'、'嗯'、'输吧'）后再调时为 true。",
                },
            },
            "required": ["action"],
        },
    },
}

# 常见中文应用名称映射到 macOS 真实名称或 Bundle 名称
APP_NAME_MAP = {
    "微信": "WeChat",
    "wechat": "WeChat",
    "谷歌浏览器": "Google Chrome",
    "chrome": "Google Chrome",
    "网易云音乐": "NeteaseMusic",
    "网易云": "NeteaseMusic",
    "音乐": "Music",
    "计算器": "Calculator",
    "备忘录": "Notes",
    "日历": "Calendar",
    "提醒事项": "Reminders",
    "访达": "Finder",
    "终端": "Terminal",
    "飞书": "Lark",
    "钉钉": "DingTalk",
    "系统设置": "System Settings",
    "设置": "System Settings",
    "safari": "Safari",
    "qq": "QQ",
    "vscode": "Visual Studio Code",
}

# 白名单集合
ALLOWED_ACTIONS = {
    "open_app",
    "volume_up",
    "volume_down",
    "mute",
    "screenshot",
    "lock_screen",
    "system_status",
    "open_url",
    "type_text",
    "key_press",
    "press_enter",
}

WRITE_ACTIONS = {
    "open_app",
    "screenshot",
    "lock_screen",
    "open_url",
    "type_text",
    "key_press",
    "press_enter",
}


def _get_frontmost_app() -> str:
    """获取当前处于前台活跃焦点的应用名称"""
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", 'tell application "System Events" to get name of first process whose frontmost is true'],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _sanitize_app_name(target: str) -> str:
    """清理并映射应用名称，严格防止注入"""
    if not target:
        return ""
    clean = target.strip()
    # 优先查映射表
    if clean in APP_NAME_MAP:
        return APP_NAME_MAP[clean]
    lower_clean = clean.lower()
    if lower_clean in APP_NAME_MAP:
        return APP_NAME_MAP[lower_clean]

    # 仅允许合法字符（汉字、字母、数字、点、空格、减号、下划线）
    if not re.match(r"^[\w\u4e00-\u9fa5\.\-\s]+$", clean):
        return ""
    return clean


def _get_system_status() -> str:
    """获取 Mac 本机系统状态摘要（CPU/内存/磁盘）"""
    # 1. CPU 负载
    try:
        load1, load5, load15 = os.getloadavg()
        cpu_summary = f"CPU负载: {load1:.2f}, {load5:.2f}, {load15:.2f}"
    except Exception:
        cpu_summary = "CPU负载获取失败"

    # 2. 根分区磁盘
    try:
        res_df = subprocess.run(
            ["/bin/df", "-h", "/"],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
        )
        lines = res_df.stdout.strip().split("\n")
        if len(lines) >= 2:
            parts = lines[1].split()
            # Filesystem Size Used Avail Capacity
            size, used, avail, cap = parts[1], parts[2], parts[3], parts[4]
            disk_summary = f"磁盘: 剩余 {avail} (总 {size}, 已用 {cap})"
        else:
            disk_summary = "磁盘状态获取失败"
    except Exception:
        disk_summary = "磁盘状态获取失败"

    # 3. 内存情况 (top -l 1 -n 0)
    try:
        res_top = subprocess.run(
            ["/usr/bin/top", "-l", "1", "-n", "0"],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
        )
        mem_line = [
            l.strip()
            for l in res_top.stdout.split("\n")
            if "PhysMem:" in l
        ]
        mem_str = mem_line[0] if mem_line else ""
    except Exception:
        mem_str = ""

    parts = [cpu_summary, disk_summary]
    if mem_str:
        parts.append(mem_str)
    return "【Mac系统状态】" + " | ".join(parts)


@register_function("control_computer", CONTROL_COMPUTER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def control_computer(
    conn: "ConnectionHandler",
    action: str = None,
    target: str = None,
    confirmed: bool = False,
):
    """
    控制本机电脑执行白名单动作
    """
    # This identity is assigned by WebSocketServer after credential validation.
    # Never trust a client feature flag or an LLM's confirmed=True for access.
    authenticated_id = getattr(conn, "authenticated_device_id", None)
    headers = {str(k).lower(): v for k, v in getattr(conn, "headers", {}).items()}
    if not authenticated_id or authenticated_id != headers.get("device-id"):
        return ActionResponse(Action.REQLLM, "当前连接未通过设备认证，不能控制电脑。", None)

    logger.bind(tag=TAG).info(
        f"control_computer 被调用 | action={action} | target={target} | confirmed={confirmed}"
    )

    if not action or action not in ALLOWED_ACTIONS:
        logger.bind(tag=TAG).warning(f"control_computer 拒绝非法动作 | action={action}")
        return ActionResponse(
            Action.REQLLM,
            "这个我不干！老大你想把电脑折腾坏也别找我呀，我就管管开应用、调音量、截屏、锁屏和查状态。",
            None,
        )

    # 检查待确认队列及二次确认逻辑
    is_confirmed = bool(confirmed)

    if action in WRITE_ACTIONS:
        if not is_confirmed:
            # 记录待确认动作，设置 120 秒有效期
            pending_info = {
                "action": action,
                "target": target,
                "time": time.time(),
            }
            setattr(conn, "pending_action", pending_info)
            logger.bind(tag=TAG).info(f"写操作未确认，暂存 pending_action: {pending_info}")

            if action == "open_app":
                app_disp = target or "这个应用"
                return ActionResponse(
                    Action.REQLLM,
                    f"【需要确认】要开{app_disp}啊？真要开点个头我就动。",
                    None,
                )
            elif action == "open_url":
                url_disp = target or "这个网页"
                return ActionResponse(
                    Action.REQLLM,
                    f"【需要确认】要在浏览器打开【{url_disp}】吗？点个头我就开。",
                    None,
                )
            elif action == "type_text":
                front_app = _get_frontmost_app() or "当前软件"
                text_disp = target or ""
                return ActionResponse(
                    Action.REQLLM,
                    f"【需要确认】要在【{front_app}】里输入“{text_disp}”吗？确认的话我就输。",
                    None,
                )
            elif action == "key_press":
                key_disp = target or "快捷键"
                return ActionResponse(
                    Action.REQLLM,
                    f"【需要确认】要在当前窗口执行快捷键【{key_disp}】吗？确认的话我就按。",
                    None,
                )
            elif action == "press_enter":
                return ActionResponse(
                    Action.REQLLM,
                    "【需要确认】要在当前窗口按回车键吗？点个头我就按。",
                    None,
                )
            elif action == "screenshot":
                return ActionResponse(
                    Action.REQLLM,
                    "【需要确认】真要现在截屏？点个头我就拍。",
                    None,
                )
            elif action == "lock_screen":
                return ActionResponse(
                    Action.REQLLM,
                    "【需要确认】真要锁屏啦？点个头我就锁。",
                    None,
                )

        # 走到这里表示 is_confirmed == True：必须由服务端状态机校验 pending_action，绝不能相信客户端/LLM单方声称
        pending = getattr(conn, "pending_action", None)
        if not pending:
            logger.bind(tag=TAG).warning(f"写操作被拦截：LLM试图直接传 confirmed=True 绕过确认 | action={action}")
            # 此时如果用户提供了目标，安全降级转化为未确认流程发起首次确认，否则拒绝
            if action in WRITE_ACTIONS and target:
                pending_info = {
                    "action": action,
                    "target": target,
                    "time": time.time(),
                }
                setattr(conn, "pending_action", pending_info)
                return ActionResponse(
                    Action.REQLLM,
                    f"【需要确认】要执行{action}啊？真要动点个头我再做。",
                    None,
                )
            return ActionResponse(
                Action.REQLLM,
                "没确认过的事我不干，先说清楚要我做什么。",
                None,
            )

        # 检查待确认动作是否与当前请求动作匹配
        if pending.get("action") != action:
            logger.bind(tag=TAG).warning(
                f"写操作被拦截：待确认动作不匹配 | pending={pending.get('action')} vs current={action}"
            )
            return ActionResponse(Action.REQLLM, "你刚才说的不是这个事。", None)

        # 严格检查 120 秒有效期
        pending_time = pending.get("time", 0)
        if time.time() - pending_time > 120:
            logger.bind(tag=TAG).warning(
                f"写操作待确认记录超时 | elapsed={time.time() - pending_time:.1f}s"
            )
            setattr(conn, "pending_action", None)
            return ActionResponse(
                Action.REQLLM,
                "刚才那事都过去两分钟了，重新说一遍。",
                None,
            )

        # 若当前调用未传 target，从 pending 中恢复 target
        if not target and pending.get("target"):
            target = pending.get("target")

        # 若两个 target 都有且不一致，拦截
        if action == "open_app" and target and pending.get("target"):
            if _sanitize_app_name(target) != _sanitize_app_name(pending.get("target")):
                logger.bind(tag=TAG).warning(
                    f"open_app target 不匹配: {target} vs pending {pending.get('target')}"
                )
                return ActionResponse(Action.REQLLM, "你刚才想开的不是这个应用吧？", None)

        # 确认校验通过，清除 pending 状态
        setattr(conn, "pending_action", None)

    # 执行白名单动作
    try:
        if action == "open_app":
            safe_app = _sanitize_app_name(target)
            if not safe_app:
                return ActionResponse(
                    Action.REQLLM,
                    "应用名字怪怪的，我可不敢乱开。",
                    None,
                )

            logger.bind(tag=TAG).info(f"执行打开应用: {safe_app} (原参数: {target})")
            cmd = ["/usr/bin/osascript", "-e", f'tell application "{safe_app}" to activate']
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).warning(f"打开应用失败: {proc.stderr}")
                return ActionResponse(
                    Action.REQLLM,
                    f"电脑里好像没找到{target or safe_app}呢，老大你确认装了吗？",
                    None,
                )
            return ActionResponse(
                Action.REQLLM,
                f"已经帮你把{target or safe_app}打开啦！",
                None,
            )

        elif action == "screenshot":
            desktop_dir = os.path.expanduser("~/Desktop")
            ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"screenshot_{ts_str}.png"
            filepath = os.path.join(desktop_dir, filename)

            logger.bind(tag=TAG).info(f"执行屏幕截图: {filepath}")
            cmd = ["/usr/sbin/screencapture", "-x", filepath]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).error(f"截图失败: {proc.stderr}")
                return ActionResponse(
                    Action.REQLLM,
                    "哎呀截屏失败了，可能没给截屏权限呢。",
                    None,
                )
            return ActionResponse(
                Action.REQLLM,
                f"截屏搞定啦，图片存到桌面了：{filename}",
                None,
            )

        elif action == "lock_screen":
            logger.bind(tag=TAG).info("执行锁屏操作")
            cmd = ["/usr/bin/pmset", "displaysleepnow"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                # 尝试备选方案
                subprocess.run(
                    ["/usr/bin/osascript", "-e", 'tell application "System Events" to sleep'],
                    capture_output=True,
                    timeout=5,
                    shell=False,
                )
            return ActionResponse(
                Action.REQLLM,
                "屏幕锁好啦，谁也别想偷看！",
                None,
            )

        elif action == "volume_up":
            logger.bind(tag=TAG).info("执行调大音量")
            cmd = [
                "/usr/bin/osascript",
                "-e",
                "set volume output volume ((output volume of (get volume settings)) + 10)",
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            return ActionResponse(Action.REQLLM, "音量已经调大啦！", None)

        elif action == "volume_down":
            logger.bind(tag=TAG).info("执行调小音量")
            cmd = [
                "/usr/bin/osascript",
                "-e",
                "set volume output volume ((output volume of (get volume settings)) - 10)",
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            return ActionResponse(Action.REQLLM, "音量已经调小啦！", None)

        elif action == "mute":
            logger.bind(tag=TAG).info("执行切换静音")
            cmd = [
                "/usr/bin/osascript",
                "-e",
                "set volume output muted (not (output muted of (get volume settings)))",
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=5, shell=False)
            return ActionResponse(Action.REQLLM, "静音状态切换好啦！", None)

        elif action == "system_status":
            logger.bind(tag=TAG).info("执行查看系统状态")
            status_text = _get_system_status()
            return ActionResponse(Action.REQLLM, status_text, None)

        elif action == "open_url":
            if not target:
                return ActionResponse(Action.REQLLM, "你还没告诉我打开什么网址呢。", None)
            url = target.strip()
            # 禁止非 HTTP/HTTPS 协议（如 file://, javascript:, smb:// 等）
            if re.match(r"^[a-zA-Z0-9\-\+]+:", url) and not (url.startswith("http://") or url.startswith("https://")):
                return ActionResponse(Action.REQLLM, "这个网址协议看起来不太对劲，我可不敢乱打开。", None)
            if not url.startswith("http://") and not url.startswith("https://"):
                url = "https://" + url
            # 严格校验 URL 字符，禁止任意注入
            if not re.match(r"^https?://[a-zA-Z0-9\-\._~:/\?#\[\]@!$&'\(\)\*\+,;=%]+$", url):
                return ActionResponse(Action.REQLLM, "这个网址看起来不太对劲，我可不敢乱打开。", None)
            logger.bind(tag=TAG).info(f"执行打开网址: {url}")
            proc = subprocess.run(["/usr/bin/open", url], capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).warning(f"打开网址失败: {proc.stderr}")
                return ActionResponse(Action.REQLLM, "网址打开失败了，老大你检查下链接？", None)
            return ActionResponse(Action.REQLLM, f"网页已经帮你打开啦：{url}", None)

        elif action == "type_text":
            if not target:
                return ActionResponse(Action.REQLLM, "你想输入什么字呀？还没告诉我呢。", None)
            front_app = _get_frontmost_app()
            if not front_app:
                return ActionResponse(Action.REQLLM, "不知道当前哪个软件在前台，我不敢瞎按键盘。", None)
            # 限制单次输入长度并安全转义
            text_to_type = target[:200]
            safe_text = text_to_type.replace("\\", "\\\\").replace('"', '\\"')
            logger.bind(tag=TAG).info(f"在前台应用【{front_app}】中执行文本输入: {text_to_type}")
            script = f'tell application "System Events" to keystroke "{safe_text}"'
            proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).warning(f"文本输入失败: {proc.stderr}")
                if "1002" in proc.stderr or "不允许" in proc.stderr or "not allowed" in proc.stderr.lower():
                    return ActionResponse(Action.REQLLM, "输入失败：Mac 系统未开放辅助功能按键权限，请在系统设置中允许控制。", None)
                return ActionResponse(Action.REQLLM, f"文字输入遇到了点问题：{proc.stderr.strip()[:30]}", None)
            return ActionResponse(Action.REQLLM, f"已经在【{front_app}】里帮你输入好啦！", None)

        elif action == "key_press":
            if not target:
                return ActionResponse(Action.REQLLM, "你想按什么快捷键呀？还没告诉我呢。", None)
            key_raw = target.lower().strip()
            parts = [p.strip() for p in key_raw.split("+")]
            base_key = parts[-1]
            modifiers = parts[:-1]
            mod_strs = []
            for m in modifiers:
                if m in ("cmd", "command"):
                    mod_strs.append("command down")
                elif m in ("shift",):
                    mod_strs.append("shift down")
                elif m in ("opt", "option", "alt"):
                    mod_strs.append("option down")
                elif m in ("ctrl", "control"):
                    mod_strs.append("control down")
            mod_clause = f" using {{{', '.join(mod_strs)}}}" if mod_strs else ""
            if base_key in ("enter", "return"):
                script = f'tell application "System Events" to key code 36{mod_clause}'
            elif base_key == "tab":
                script = f'tell application "System Events" to key code 48{mod_clause}'
            elif base_key in ("esc", "escape"):
                script = f'tell application "System Events" to key code 53{mod_clause}'
            elif base_key == "space":
                script = f'tell application "System Events" to key code 49{mod_clause}'
            else:
                safe_k = base_key[:10].replace("\\", "\\\\").replace('"', '\\"')
                script = f'tell application "System Events" to keystroke "{safe_k}"{mod_clause}'

            logger.bind(tag=TAG).info(f"执行快捷键: {key_raw} (script: {script})")
            proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).warning(f"快捷键执行失败: {proc.stderr}")
                if "1002" in proc.stderr or "不允许" in proc.stderr or "not allowed" in proc.stderr.lower():
                    return ActionResponse(Action.REQLLM, "快捷键执行失败：Mac 系统辅助功能按键权限未开放。", None)
                return ActionResponse(Action.REQLLM, f"快捷键没按成功：{proc.stderr.strip()[:30]}", None)
            return ActionResponse(Action.REQLLM, f"快捷键【{key_raw}】已经帮你按啦！", None)

        elif action == "press_enter":
            logger.bind(tag=TAG).info("执行按下回车键")
            script = 'tell application "System Events" to key code 36'
            proc = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=5, shell=False)
            if proc.returncode != 0:
                logger.bind(tag=TAG).warning(f"回车执行失败: {proc.stderr}")
                if "1002" in proc.stderr or "不允许" in proc.stderr or "not allowed" in proc.stderr.lower():
                    return ActionResponse(Action.REQLLM, "回车执行失败：Mac 系统辅助功能按键权限未开放。", None)
                return ActionResponse(Action.REQLLM, "回车键按下失败了。", None)
            return ActionResponse(Action.REQLLM, "回车已经按好啦！", None)

    except subprocess.TimeoutExpired:
        logger.bind(tag=TAG).error(f"执行命令超时 | action={action}")
        return ActionResponse(Action.REQLLM, "电脑卡住半天没动静，超时了。", None)
    except Exception as e:
        logger.bind(tag=TAG).error(f"执行动作异常: {e} | action={action}")
        return ActionResponse(Action.REQLLM, "电脑闹脾气了，执行出了点岔子。", None)
