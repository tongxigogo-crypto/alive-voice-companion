"""记录设备最近一次上报的固件版本，供系统提示词引用。

动机（2026-11-07）：老大问「现在什么版本」，小肥鱼去查知识库，答成 2.5.6。
知识库文档会过期，设备自己上报的版本才是准的。

写入点：OTA 请求（设备每次开机都会带 device-version 头）。
读取点：prompt_manager.build_enhanced_prompt 注入一行「设备自报固件版本」。
存储：<server>/data/device_versions.json
"""

import json
import os
import tempfile
import threading
from datetime import datetime

_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "device_versions.json",
)

_LOCK = threading.Lock()
_CACHE = {"mtime": None, "data": {}}


def _load():
    try:
        st = os.stat(_PATH)
    except OSError:
        return {}
    if _CACHE["mtime"] == st.st_mtime:
        return _CACHE["data"]
    try:
        with open(_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _CACHE["mtime"] = st.st_mtime
    _CACHE["data"] = data
    return data


def get_device_version(device_id):
    """返回 {'version': '2.5.7', 'at': '2026-11-07T00:57:07', 'source': 'ota'} 或 None。"""
    if not device_id:
        return None
    rec = _load().get(device_id)
    return rec if isinstance(rec, dict) else None


def record_device_version(device_id, version, source="ota"):
    """设备上报版本时调用。只记有效版本，不覆盖成 0.0.0。"""
    if not device_id:
        return
    ver = str(version or "").strip()
    if not ver or ver in ("0.0.0", "unknown"):
        return
    with _LOCK:
        data = dict(_load())
        # 同一个版本也刷新时间戳：设备每次开机都会上报，时间本身是有效信息
        data[device_id] = {
            "version": ver,
            "at": datetime.now().isoformat(timespec="seconds"),
            "source": source,
        }
        folder = os.path.dirname(_PATH)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".devver-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, _PATH)
        _CACHE["mtime"] = os.stat(_PATH).st_mtime
        _CACHE["data"] = data
