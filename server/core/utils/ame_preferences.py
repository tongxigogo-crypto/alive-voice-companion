"""称呼和名字偏好持久化（用户设定后跨会话记住）。

默认存储：./data/state/ame_preferences.json（可通过环境变量 AME_PREF_PATH 覆盖）
仅保存两个短字段：
  - user_call_name：以后怎么称呼用户
  - assistant_name：用户给伙伴起的新名字
"""
import json
import os
import tempfile
import threading

TAG = __name__

PREF_PATH = os.environ.get(
    "AME_PREF_PATH",
    os.path.abspath("./data/state/ame_preferences.json"),
)
_LOCK = threading.Lock()
_MAX_LEN = 20


def _clean(value) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split()).strip()[:_MAX_LEN]


def load_preferences() -> dict:
    """读取已保存的称呼偏好；文件不存在或损坏时返回空偏好。"""
    try:
        with _LOCK:
            if not os.path.exists(PREF_PATH):
                return {}
            with open(PREF_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        if not isinstance(data, dict):
            return {}
        out = {}
        for key in ("user_call_name", "assistant_name"):
            val = _clean(data.get(key))
            if val:
                out[key] = val
        return out
    except Exception:
        return {}


def save_preferences(user_call_name: str = None, assistant_name: str = None) -> dict:
    """保存老大定下的称呼/名字；只更新传入的非空字段，原子写入。"""
    prefs = load_preferences()
    if user_call_name is not None:
        v = _clean(user_call_name)
        if v:
            prefs["user_call_name"] = v
    if assistant_name is not None:
        v = _clean(assistant_name)
        if v:
            prefs["assistant_name"] = v
    os.makedirs(os.path.dirname(PREF_PATH), exist_ok=True)
    with _LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".ame_pref_", dir=os.path.dirname(PREF_PATH))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(prefs, f, ensure_ascii=False, indent=2)
            os.replace(tmp, PREF_PATH)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return prefs


def get_preferences_prompt() -> str:
    """供每轮对话/主动搭话注入的称呼偏好提示；没有保存过则返回空串。"""
    prefs = load_preferences()
    if not prefs:
        return ""
    lines = []
    if prefs.get("user_call_name"):
        lines.append(f"- 称呼老大为“{prefs['user_call_name']}”（替代默认称呼“老大”）")
    if prefs.get("assistant_name"):
        lines.append(f"- 你自己的名字是“{prefs['assistant_name']}”（替代默认名字“阿美”）")
    if not lines:
        return ""
    return "以下是老大亲口定下的称呼偏好，必须遵守，不要改回默认：\n" + "\n".join(lines)