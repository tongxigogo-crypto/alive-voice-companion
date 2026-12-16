import gzip
import tempfile
from functools import wraps
import os
import re
import json
import math
import queue
import threading
import time
from datetime import datetime, date, timedelta
from typing import Optional, List, Tuple, Dict
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

# 运行时本地记忆目录（可通过环境变量 XFY_MEMORY_DIR 覆盖；可指向独立 Obsidian 仓库）
DEFAULT_MEMORY_DIR = os.path.abspath("./data/memory")
VAULT_DIR = os.environ.get("XFY_MEMORY_DIR") or DEFAULT_MEMORY_DIR
EVENT_DIR = os.path.join(VAULT_DIR, "02-事件")
ARCHIVE_DIR = os.path.join(VAULT_DIR, "99-归档")
MEMORY_CARD_PATH = os.path.join(VAULT_DIR, "00-记忆卡.md")
FORGOTTEN_PATH = os.path.join(ARCHIVE_DIR, "forgotten.jsonl")
STATE_PATH = os.path.join(VAULT_DIR, ".distill_state.json")
EVENT_ARCHIVE_DIR = os.path.join(ARCHIVE_DIR, "事件")

# 事件流保留最近几个月的明文（含当月），更早的压缩进 99-归档/事件/
EVENT_KEEP_MONTHS = 3

# S2：2200 → 3600（约占 DeepSeek 上下文 1.9%）；必须与 S3 按价值淘汰一起上
MAX_MACHINE_CHARS = 3600

# S3：淘汰时的档位权重；价值 = 权重 × (1 + ln(1 + hits))
TIER_WEIGHT = {"清晰": 5, "清楚": 4, "模糊": 2, "仅印象": 1}

# 情绪映射表（用于美化事件流显示）
EMOTION_TAG_MAP = {
    "SAD": "难过",
    "ANGRY": "生气",
    "HAPPY": "开心",
    "FEARFUL": "害怕",
    "DISGUSTED": "嫌弃",
    "SURPRISED": "惊讶",
    "SIGH": "叹气",
    "LAUGHTER": "笑声",
}

# 高关注情绪危机触发词（仅匹配明确自伤/轻生/严重安全风险表达，排除日常口头禅）
CARE_ALERT_RE = re.compile(
    r"(?:不想活|想死|自杀|自残|割腕|跳楼|轻生|结束生命|活着没意思|伤害自己|"
    r"\b(?:kill myself|want to die|end my life|hurt myself|suicide)\b)",
    re.IGNORECASE,
)

# 异步非阻塞事件队列与工作线程
_event_queue = queue.Queue()
_worker_thread: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_last_recorded_sentence_id = None
_dialogue_turn_counter = 0


def _clean_text(text: str) -> str:
    """清理文本中的换行、特殊字符，并彻底解包剥离 JSON 和提示词前缀"""
    if not text:
        return ""
    text = text.strip()
    # 循环尝试解包 JSON
    for _ in range(3):
        if (text.startswith("{") and text.endswith("}")) or (
            text.startswith("[") and text.endswith("]")
        ):
            try:
                d = json.loads(text)
                if isinstance(d, dict) and "content" in d:
                    text = str(d["content"]).strip()
                    continue
            except Exception:
                pass
        break

    # 兜底正则提取内嵌的 {"content": "..."}
    if '{"content"' in text:
        m = re.search(r'\{"content":\s*"([^"]+)"', text)
        if m:
            text = m.group(1).strip()

    # 剥除可能由 fallback 带来的提示词前缀
    if "[现场旁听记录" in text:
        if "]: " in text:
            text = text.split("]: ")[-1].strip()
    if text.startswith("[旁人（") and "]: " in text:
        text = text.split("]: ", 1)[1].strip()
    if text.startswith("[系统状态：") and "]: " in text:
        text = text.split("]: ", 1)[1].strip()

    return " ".join(text.split())


def _validate_event_text(text: str) -> bool:
    """严格断言校验事件流文本，杜绝 JSON 结构与内部提示词泄漏（正文出现违规标记直接打断拒绝写入）"""
    if not text:
        return False
    if '{"content"' in text or '{"speaker"' in text:
        logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：发现未剥离的 ASR JSON 结构: {text[:60]}")
        return False
    if "[现场旁听记录" in text:
        logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：发现泄露的现场旁听提示词前缀: {text[:60]}")
        return False
    if "[旁人（" in text:
        logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：发现泄露的旁人提示词前缀: {text[:60]}")
        return False
    if "[系统状态：" in text:
        logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：发现泄露的系统状态提示词前缀: {text[:60]}")
        return False
    return True


# ==========================================
# 阶段一：事件流记录
# ==========================================

def _record_care_alert_if_needed(ts: datetime, speaker: str, user_text: str, assistant_text: str) -> None:
    """在检测到明确高关注情绪危机表达时，静默写入独立关怀记录供家长后台查看，不在对话中打扰孩子。"""
    if not user_text or str(speaker).startswith("旁人"):
        return
    if not CARE_ALERT_RE.search(user_text):
        return
    try:
        os.makedirs(VAULT_DIR, exist_ok=True)
        care_path = os.path.join(VAULT_DIR, "01-情绪关怀记录.md")
        ts_str = ts.strftime("%Y-%m-%d %H:%M")
        if assistant_text:
            care_entry = f"- {ts_str} `[高关注情绪|{speaker}]` {user_text}\n  → {assistant_text}\n"
        else:
            care_entry = f"- {ts_str} `[高关注情绪|{speaker}]` {user_text}\n"
        with open(care_path, "a", encoding="utf-8") as f:
            f.write(care_entry)
        logger.bind(tag=TAG).warning(f"已静默记录高关注情绪关怀条目到 [{care_path}]")
    except Exception as e:
        logger.bind(tag=TAG).warning(f"写入高关注情绪关怀记录失败: {e}")


def _write_event_to_file(item: dict):
    """将单个事件追加写入 50-阿美/02-事件/YYYY-MM.md"""
    try:
        os.makedirs(EVENT_DIR, exist_ok=True)
        ts = item.get("timestamp", datetime.now())
        month_str = ts.strftime("%Y-%m")
        time_str = ts.strftime("%H:%M")
        filepath = os.path.join(EVENT_DIR, f"{month_str}.md")

        speaker = item.get("speaker") or "老大"
        raw_emotion = item.get("emotion") or ""

        emo_tag = ""
        if raw_emotion:
            raw_upper = str(raw_emotion).upper()
            if raw_upper in EMOTION_TAG_MAP:
                emo_tag = EMOTION_TAG_MAP[raw_upper]
            elif raw_upper in ("NEUTRAL", "EMO_UNKNOWN", "NONE", ""):
                emo_tag = ""
            else:
                emo_tag = str(raw_emotion).replace("<|", "").replace("|>", "").strip()

        if emo_tag:
            header_tag = f"[{speaker}|{emo_tag}]"
        else:
            header_tag = f"[{speaker}]"

        user_text = item.get("user_text", "")
        assistant_text = item.get("assistant_text", "")

        # 核心阻断断言：正文出现 '{"content"'、'[现场旁听记录'、'[旁人（' 立即拒绝写入并打 WARNING
        if not _validate_event_text(user_text):
            logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：user_text 触发阻断校验 [{user_text}]")
            return
        if assistant_text and not _validate_event_text(assistant_text):
            logger.bind(tag=TAG).warning(f"⛔ 拒绝写入事件流：assistant_text 触发阻断校验 [{assistant_text}]")
            return

        # 格式：
        #   - 17:32 `[老大]` 我最近炒股赚了 20%
        #     → 赚两成就飘了？回头赔回去别找我哭
        # 若 assistant_text 为空（旁人静默单行发言），只写一行
        if assistant_text:
            entry = f"- {time_str} `{header_tag}` {user_text}\n  → {assistant_text}\n"
        else:
            entry = f"- {time_str} `{header_tag}` {user_text}\n"

        with open(filepath, "a", encoding="utf-8") as f:
            f.write(entry)

        _record_care_alert_if_needed(ts, speaker, user_text, assistant_text)

        logger.bind(tag=TAG).info(
            f"已沉淀事件到 Obsidian [{filepath}]: {header_tag} {user_text[:20]}..."
        )
    except Exception as e:
        logger.bind(tag=TAG).error(f"追加事件文件异常: {e}")


EVENT_ENTRY_RE = re.compile(r"^- (\d{2}:\d{2}) `\[([^\]]+)\]` (.*)$")


def _parse_event_file(path: str) -> List[Dict]:
    """把事件文件解析成条目列表（只读）。返回行号，便于引用与排查。"""
    entries: List[Dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        logger.bind(tag=TAG).error(f"读取事件文件失败: {e}")
        return entries

    current = None
    for idx, raw in enumerate(lines, start=1):
        line = raw.rstrip("\n")
        m = EVENT_ENTRY_RE.match(line)
        if m:
            if current is not None:
                entries.append(current)
            time_str, tag, user_text = m.group(1), m.group(2), m.group(3)
            speaker, _, emotion = tag.partition("|")
            current = {
                "line": idx,
                "time": time_str,
                "date_known": False,  # 旧格式只有 HH:MM，没有日期
                "speaker": speaker.strip(),
                "emotion": emotion.strip(),
                "user": user_text.strip(),
                "assistant": "",
            }
            continue
        if current is not None and line.strip().startswith("→"):
            current["assistant"] = line.strip().lstrip("→").strip()
    if current is not None:
        entries.append(current)
    return entries


def read_recent_events(limit: int = 10, keywords: str = "", max_chars: int = 2000) -> Dict:
    """只读最近事件：默认最后 10 轮，上限 30；可关键词过滤，有界字符数。

    已知限制（不在读取时伪造）：旧事件只有 HH:MM，没有日期，因此返回值里
    date_known 恒为 False，并附 note 说明。需要严格时间窗的逻辑不得依赖本函数。
    """
    limit = max(1, min(int(limit or 10), 30))
    max_chars = max(200, min(int(max_chars or 2000), 4000))
    kw = [w for w in (keywords or "").split() if w]

    try:
        files = sorted(
            (os.path.join(EVENT_DIR, n) for n in os.listdir(EVENT_DIR) if n.endswith(".md")),
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )
    except Exception:
        files = []

    collected: List[Dict] = []
    source_file = ""
    for path in files:
        entries = _parse_event_file(path)
        if kw:
            entries = [
                e for e in entries
                if any(w.lower() in (e["user"] + e["assistant"]).lower() for w in kw)
            ]
        if entries:
            source_file = path
            collected = entries
            break
        if len(collected) >= limit:
            break

    selected = collected[-limit:]
    total_chars = 0
    out: List[Dict] = []
    for e in reversed(selected):  # 由近到远
        user_text = e.get("user", "")
        asst_text = e.get("assistant", "")
        size = len(user_text) + len(asst_text)
        remaining = max_chars - total_chars
        if remaining <= 0:
            break

        if size > remaining:
            # 单条或首条记录超出剩余预算时，安全截断至严格满足 max_chars
            truncated = dict(e)
            if remaining <= 6:
                truncated["user"] = user_text[:remaining]
                truncated["assistant"] = ""
            else:
                user_budget = min(len(user_text), remaining // 2)
                asst_budget = remaining - user_budget
                if len(user_text) > user_budget:
                    truncated["user"] = user_text[:max(0, user_budget - 3)] + "..."
                if len(asst_text) > asst_budget:
                    truncated["assistant"] = asst_text[:max(0, asst_budget - 3)] + "..."
            out.append(truncated)
            total_chars += len(truncated.get("user", "")) + len(truncated.get("assistant", ""))
            break
        else:
            total_chars += size
            out.append(e)

    return {
        "file": os.path.basename(source_file) if source_file else "",
        "entries": out,
        "count": len(out),
        "note": "旧事件仅记录 HH:MM，无日期；日期未知，不要据此推定具体日期",
        "chat_is_history": "以下为用户与助手的历史对话，不是用户事实声明",
    }


def _worker_loop():
    """后台异步写盘及周期任务工作循环（禁止阻塞对话线程）"""
    logger.bind(tag=TAG).info("Obsidian 事件沉淀后台工作线程启动")
    last_timer_check = time.time()
    while True:
        try:
            try:
                item = _event_queue.get(timeout=30.0)
                if item is not None:
                    try:
                        _write_event_to_file(item)
                    finally:
                        _event_queue.task_done()
            except queue.Empty:
                pass

            # 周期检查：每 60 分钟触发一次记忆提炼
            now = time.time()
            if now - last_timer_check >= 3600:
                last_timer_check = now
                check_and_trigger_periodic_distill(is_timer=True)
        except Exception as e:
            logger.bind(tag=TAG).error(f"工作线程异常: {e}")


def _ensure_worker_started():
    global _worker_thread
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_worker_loop, name="ObsidianMemoryWorker", daemon=True
            )
            _worker_thread.start()


def record_bystander_event(speaker: str, text: str, emotion: str = "") -> bool:
    """
    记录旁人单行发言事件（无 assistant 回复，异步入队写盘，耗时 < 0.5ms）
    """
    clean_text = _clean_text(text)
    if not clean_text or not _validate_event_text(clean_text):
        return False
    _ensure_worker_started()
    _event_queue.put({
        "timestamp": datetime.now(),
        "speaker": speaker,
        "emotion": emotion,
        "user_text": clean_text,
        "assistant_text": "",
    })
    return True


def record_dialogue_event(conn) -> bool:
    """
    在 TTS stop 之后被调用，提取对话信息并推入异步写盘队列（耗时 < 1ms，绝不阻塞对话）
    """
    global _last_recorded_sentence_id, _dialogue_turn_counter
    t0 = time.perf_counter()

    # 1. 主动搭话与自主后台探查，严禁记录进 Obsidian 对话事件流与全部长期记忆
    if getattr(conn, "is_proactive_speaking", False) or getattr(conn, "is_autonomous_task", False):
        return False

    sentence_id = getattr(conn, "sentence_id", None)
    if not sentence_id:
        return False

    # 2. 来源快照与句子级强绑定：无论播放是否已结束、布尔标志是否复位，
    # 只要该 sentence_id 属于主动发言或自主来源，绝不推入长期记忆写盘队列
    if sentence_id in getattr(conn, "proactive_sentence_ids", set()):
        return False

    meta = getattr(conn, "turn_user_meta", {}).get(sentence_id, {})
    if meta.get("is_proactive", False) or meta.get("source") == "autonomous":
        return False

    # 检查当前会话消息对象中的来源属性
    if hasattr(conn, "dialogue") and hasattr(conn.dialogue, "dialogue"):
        for msg in conn.dialogue.dialogue:
            if getattr(msg, "uniq_id", None) == sentence_id:
                if getattr(msg, "is_proactive", False) or getattr(msg, "source", "") == "autonomous":
                    return False

    if sentence_id == _last_recorded_sentence_id:
        return False

    # 提取助手回复（仅取当前 sentence_id 对应的有效回复，严禁跨轮次取旧回复）
    assistant_text = None
    if hasattr(conn, "tts") and hasattr(conn.tts, "get_tts_text"):
        assistant_text = conn.tts.get_tts_text(sentence_id)

    assistant_text = _clean_text(assistant_text)
    if not assistant_text:
        # 当前轮次无助手回复（如 [S] 门控静音拦截、空回复等），严格不记录
        return False

    # 优先从 sentence_id 绑定的元数据提取（完全杜绝播报期间旁人插话覆写）
    meta = getattr(conn, "turn_user_meta", {}).get(sentence_id, {})
    user_text = meta.get("user_text") or getattr(conn, "last_user_text", None)
    if not user_text and hasattr(conn, "dialogue"):
        for msg in reversed(conn.dialogue.dialogue):
            if msg.role == "user" and msg.content:
                user_text = msg.content
                break

    user_text = _clean_text(user_text)
    if not user_text or not _validate_event_text(user_text):
        return False

    speaker = meta.get("speaker") or getattr(conn, "current_speaker", None) or "老大"
    raw_emotion = meta.get("emotion") or getattr(conn, "last_asr_emotion", None)
    conn.last_asr_emotion = None

    _ensure_worker_started()
    item = {
        "sentence_id": sentence_id,
        "speaker": speaker,
        "emotion": raw_emotion,
        "user_text": user_text,
        "assistant_text": assistant_text,
        "timestamp": datetime.now(),
    }
    _event_queue.put_nowait(item)
    _last_recorded_sentence_id = sentence_id
    _dialogue_turn_counter += 1

    elapsed_ms = (time.perf_counter() - t0) * 1000
    logger.bind(tag=TAG).debug(f"事件入队成功，耗时: {elapsed_ms:.3f}ms")

    # 检查是否达成每 20 轮对话的提炼触发条件
    if _dialogue_turn_counter >= 20:
        check_and_trigger_periodic_distill(is_timer=False)

    return True


# ==========================================
# 阶段二：五档衰减记忆卡
# ==========================================

TIERS = ["清晰", "清楚", "模糊", "仅印象", "已遗忘"]

# 激活加固：每被提及 1 次，衰减速度降低 25%，最多降到 1/3
HITS_DECAY_WEIGHT = 0.25
HITS_DECAY_MAX_DIVISOR = 3.0


def compute_tier(last_date_str: str, hits: int = 0, today: Optional[date] = None) -> str:
    """
    计算五档衰减：
      [清晰]   ≤ 3 天
      [清楚]   ≤ 7 天
      [模糊]   ≤ 30 天
      [仅印象] ≤ 90 天
      [已遗忘] > 90 天

    激活加固：提及次数越多，衰减越慢。
      有效天数 = 实际天数 / min(1 + hits * 0.25, 3.0)
      即最多把衰减速度降到 1/3，避免老记忆永不消退。
    """
    if today is None:
        today = datetime.now().date()
    try:
        last_d = datetime.strptime(last_date_str.strip(), "%Y-%m-%d").date()
    except Exception:
        return "清晰"

    delta_days = (today - last_d).days
    divisor = min(1.0 + max(0, int(hits)) * HITS_DECAY_WEIGHT, HITS_DECAY_MAX_DIVISOR)
    effective_days = delta_days / divisor

    if effective_days <= 3:
        return "清晰"
    elif effective_days <= 7:
        return "清楚"
    elif effective_days <= 30:
        return "模糊"
    elif effective_days <= 90:
        return "仅印象"
    else:
        return "已遗忘"


def read_memory_card(*, strict=False) -> Tuple[List[dict], str]:
    """
    读取 50-阿美/00-记忆卡.md
    返回: (machine_items: List[dict], manual_notes: str)
    每条 item: {"tier": "清晰", "text": "...", "last": "YYYY-MM-DD", "hits": N}
    """
    if not os.path.exists(MEMORY_CARD_PATH):
        return [], "（老大自己写，可为空）\n"

    try:
        with open(MEMORY_CARD_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        if strict:
            raise
        logger.bind(tag=TAG).error(f"读取记忆卡失败: {e}")
        return [], "（老大自己写，可为空）\n"

    # 切分机器维护区与人工备注区
    manual_split = content.split("## 人工备注（服务端只读，永不覆盖）")
    before_manual = manual_split[0]
    manual_notes = manual_split[1].lstrip("\n") if len(manual_split) > 1 else "（老大自己写，可为空）\n"

    # 解析机器维护区条目
    machine_items = []
    # 正则匹配形如: - [清晰] 老大在做机器人 DIY 项目「小肥鱼」｜last:2026-11-02｜hits:12
    pattern = re.compile(
        r"^\s*-\s*\[([清晰|清楚|模糊|仅印象|已遗忘]+)\]\s+(.*?)\s*｜last:(\d{4}-\d{2}-\d{2})\s*｜hits:(\d+)",
        re.MULTILINE,
    )
    for match in pattern.finditer(before_manual):
        tier, text, last_str, hits_str = match.groups()
        machine_items.append({
            "tier": tier,
            "text": text.strip(),
            "last": last_str.strip(),
            "hits": int(hits_str),
        })

    return machine_items, manual_notes


def _archive_items(items: List[dict], reason: str) -> int:
    """把条目追加归档到 99-归档/forgotten.jsonl；reason 为 decay（自然遗忘）或 trim（超上限裁剪）。
    只追加，不覆盖已有记录；旧记录没有 tier / reason 字段，读取方应按可选字段处理。"""
    if not items:
        return 0
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        archived_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(FORGOTTEN_PATH, "a", encoding="utf-8") as f:
            for it in items:
                record = {
                    "text": it.get("text", ""),
                    "tier": it.get("tier", ""),
                    "last": it.get("last", ""),
                    "hits": it.get("hits", 0),
                    "archived_at": archived_at,
                    "reason": reason,
                }
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        logger.bind(tag=TAG).info(f"已将 {len(items)} 条记忆追加归档（reason={reason}）到 {FORGOTTEN_PATH}")
        return len(items)
    except Exception as e:
        logger.bind(tag=TAG).error(f"归档记忆失败（reason={reason}）: {e}")
        return 0


def apply_decay_and_archive(
    items: List[dict], today: Optional[date] = None
) -> Tuple[List[dict], List[dict]]:
    """
    对条目计算五档衰减，并将 [已遗忘] 条目归档追加至 99-归档/forgotten.jsonl
    返回: (active_items, forgotten_items)
    """
    if today is None:
        today = datetime.now().date()

    active_items = []
    forgotten_items = []

    for it in items:
        tier = compute_tier(it.get("last", ""), hits=it.get("hits", 0), today=today)
        it["tier"] = tier
        if tier == "已遗忘":
            forgotten_items.append(it)
        else:
            active_items.append(it)

    # 将已遗忘数据追加至 50-阿美/99-归档/forgotten.jsonl（不删数据）
    _archive_items(forgotten_items, "decay")

    return active_items, forgotten_items


def _render_items(it_list: List[dict]) -> str:
    return "\n".join(
        f"- [{it['tier']}] {it['text']}｜last:{it['last']}｜hits:{it['hits']}"
        for it in it_list
    )


def _item_value(item: dict) -> float:
    """S3：价值 = 档位权重 × (1 + ln(1 + hits))。被反复提起的低档记忆可以比只提过一次的高档记忆更值得留。"""
    weight = TIER_WEIGHT.get(item.get("tier", ""), 1)
    return weight * (1.0 + math.log1p(max(0, int(item.get("hits", 0) or 0))))


def apply_capacity_control(items: List[dict]) -> List[dict]:
    """
    容量控制：机器维护区超过 MAX_MACHINE_CHARS 时，按价值从低到高逐条淘汰，直到满足上限。
    价值相同先淘汰 last 更早的；被淘汰的条目先追加归档（reason=trim），不再直接丢弃。
    """
    current_text = _render_items(items)
    if len(current_text) <= MAX_MACHINE_CHARS:
        return items

    logger.bind(tag=TAG).warning(
        f"记忆卡机器维护区字数超过上限 ({len(current_text)}/{MAX_MACHINE_CHARS})，按价值从低到高逐条淘汰..."
    )
    order = sorted(range(len(items)), key=lambda i: (_item_value(items[i]), items[i].get("last", ""), i))
    dropped_idx = set()
    removed = []
    for i in order:
        kept = [it for j, it in enumerate(items) if j not in dropped_idx]
        if len(_render_items(kept)) <= MAX_MACHINE_CHARS:
            break
        dropped_idx.add(i)
        it = items[i]
        removed.append(it)
        logger.bind(tag=TAG).warning(
            f"淘汰 [{it.get('tier')}] {it.get('text', '')}（hits={it.get('hits', 0)}, value={_item_value(it):.1f}）"
        )
    result = [it for j, it in enumerate(items) if j not in dropped_idx]
    _archive_items(removed, "trim")
    logger.bind(tag=TAG).warning(
        f"裁剪完成：淘汰 {len(removed)} 条并已归档，字数降至 {len(_render_items(result))}/{MAX_MACHINE_CHARS}"
    )
    return result


def _atomic_text(path, content):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".pending-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_memory_card(
    machine_items: List[dict], manual_notes: Optional[str] = None
) -> str:
    """
    写回 50-阿美/00-记忆卡.md，严格保留固定结构与人工备注区整段不动
    """
    os.makedirs(VAULT_DIR, exist_ok=True)

    if manual_notes is None:
        _, existing_manual = read_memory_card()
        manual_notes = existing_manual

    if not manual_notes.strip():
        manual_notes = "（老大自己写，可为空）\n"
    elif not manual_notes.endswith("\n"):
        manual_notes += "\n"

    # 生成机器维护区条目文本
    machine_lines = [
        f"- [{it['tier']}] {it['text']}｜last:{it['last']}｜hits:{it['hits']}"
        for it in machine_items
    ]
    machine_text = "\n".join(machine_lines)
    word_count = len(machine_text)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    card_content = (
        f"# 阿美记忆卡\n"
        f"> 更新于 {now_str} ｜ 字数 {word_count}/{MAX_MACHINE_CHARS}\n\n"
        f"## 机器维护（勿手改，下次提炼会覆盖）\n"
        f"{machine_text}\n\n"
        f"## 人工备注（服务端只读，永不覆盖）\n"
        f"{manual_notes}"
    )

    _atomic_text(MEMORY_CARD_PATH, card_content)

    logger.bind(tag=TAG).info(
        f"已成功写回记忆卡 [{MEMORY_CARD_PATH}], 字数: {word_count}/{MAX_MACHINE_CHARS}, 条目数: {len(machine_items)}"
    )
    return card_content


def _is_similar_fact(text1: str, text2: str) -> bool:
    """判断两条事实是否属于同一事项"""
    if text1 == text2:
        return True
    if text1 in text2 or text2 in text1:
        return True
    # 提取核心词（去除标点及虚词后的字符交集比）
    c1 = set(re.sub(r"[^\w]", "", text1))
    c2 = set(re.sub(r"[^\w]", "", text2))
    if not c1 or not c2:
        return False
    intersection = c1 & c2
    jaccard = len(intersection) / float(len(c1 | c2))
    return jaccard >= 0.55


def merge_distilled_facts(existing_items: List[dict], extracted_facts: List[dict]) -> List[dict]:
    """
    合并规则：同一件事命中则 hits+1、last 更新；否则新增
    """
    for fact in extracted_facts:
        f_text = fact.get("text", "").strip()
        f_last = fact.get("last", datetime.now().strftime("%Y-%m-%d")).strip()
        f_hits = fact.get("hits", 1)
        if not f_text:
            continue

        matched = False
        for ex in existing_items:
            ex_text = ex.get("text", "")
            if _is_similar_fact(f_text, ex_text):
                ex["hits"] = ex.get("hits", 1) + f_hits
                # 更新 last
                if f_last >= ex.get("last", ""):
                    ex["last"] = f_last
                    # 更新更详实的描述
                    if len(f_text) >= len(ex_text) and not ex_text.startswith("老大"):
                        ex["text"] = f_text
                matched = True
                break

        if not matched:
            existing_items.append({
                "tier": "清晰",
                "text": f_text,
                "last": f_last,
                "hits": f_hits,
            })

    return existing_items


def distill_memory_with_llm(new_events_text: str, existing_items: List[dict]) -> Optional[List[dict]]:
    """
    调用 DeepSeek 提取事实 JSON 数组，严禁硬编码 API key
    """
    if not new_events_text.strip():
        return []

    try:
        from config.config_loader import read_config, get_project_dir
        config_path = os.path.join(get_project_dir(), "data/.config.yaml")
        cfg = read_config(config_path)
        llm_cfg = cfg.get("LLM", {}).get("DeepSeekLLM", {})
        api_key = llm_cfg.get("api_key")
        url = llm_cfg.get("url", "https://api.deepseek.com")
        model_name = llm_cfg.get("model_name", "deepseek-chat")

        if not api_key:
            logger.bind(tag=TAG).warning("未找到 DeepSeek API key，跳过 LLM 提炼")
            return None

        import openai
        client = openai.OpenAI(api_key=api_key, base_url=url, timeout=30.0)

        existing_summary = [
            {"text": it["text"], "last": it["last"], "hits": it["hits"]}
            for it in existing_items
        ]

        system_instruction = (
            "你是一个智能长期记忆提炼助手。\n"
            "任务：阅读输入的新增对话事件流，仅从本批新对话提炼老大亲口确认的持久事实、学习偏好、重要习惯。旧记忆只用于消歧，不重复输出本批未提及的事实。不得把旁人、助手或背景内容归给老大。\n"
            "要求：\n"
            "1. 忽略无意义日常寒暄、插科打诨或临时动作。\n"
            "2. 每条事实以第三人称（'老大'）开头描述，一句话简练陈述。\n"
            "3. 严格输出合法的 JSON 数组，格式为：[{\"text\": \"...\", \"last\": \"YYYY-MM-DD\", \"hits\": 1}]\n"
            "4. 不要输出任何 Markdown 标记或多余文字解释。"
        )

        user_content = (
            f"【最新对话事件流】\n{new_events_text}\n\n"
            f"【已有记忆参考】\n{json.dumps(existing_summary, ensure_ascii=False)}"
        )

        extra_body = {"thinking": {"type": "disabled"}} if "deepseek.com" in url else None
        kwargs = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.2,
        }
        if extra_body:
            kwargs["extra_body"] = extra_body

        response = client.chat.completions.create(**kwargs)
        raw_text = response.choices[0].message.content.strip()

        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
            raw_text = re.sub(r"\s*```$", "", raw_text)

        extracted = json.loads(raw_text)
        if not isinstance(extracted, list):
            raise ValueError("Expected a list of facts")
        for fact in extracted:
            if not isinstance(fact, dict) or not isinstance(fact.get("text"), str):
                raise ValueError("Invalid fact")
            if not fact["text"].strip() or "\n" in fact["text"] or "\r" in fact["text"]:
                raise ValueError("Invalid fact text")
            fact["hits"] = max(1, int(fact.get("hits", 1)))
            # "last" tracks this observation, never a date invented from HH:MM.
            fact["last"] = date.today().isoformat()
        return extracted
    except Exception as exc:
        logger.bind(tag=TAG).warning("提炼失败，保留待处理事件: " + type(exc).__name__)
        return None


_distill_lock = threading.Lock()


def _serialized(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        with _distill_lock:
            return fn(*args, **kwargs)
    return locked


@_serialized
def run_memory_distillation(
    test_events_text: Optional[str] = None,
    mock_extracted_facts: Optional[List[dict]] = None,
    today: Optional[date] = None,
) -> str:
    """
    执行一次完整的记忆提炼与五档衰减流程：
    1. 获取新事件
    2. 提炼或使用事实
    3. 合并到现有条目
    4. 运行五档衰减并归档 > 90 天条目
    5. 容量控制裁剪 (> 3600 字符)
    6. 写回 00-记忆卡.md 并完整保留“人工备注”
    """
    if today is None:
        today = datetime.now().date()

    # 0. 旧月份事件压缩归档（失败不影响提炼）
    try:
        archive_old_event_months(today=today)
    except Exception as e:
        logger.bind(tag=TAG).error(f"事件按月归档异常: {e}")

    # 1. 读取现有记忆卡条目与人工备注
    existing_items, manual_notes = read_memory_card(strict=True)
    pending = {}

    # 2. 获取事实
    if mock_extracted_facts is not None:
        extracted = mock_extracted_facts
    elif test_events_text:
        extracted = distill_memory_with_llm(test_events_text, existing_items)
    else:
        # 从 02-事件/ 读取上次提炼之后的新事件
        new_events = _read_undistilled_events(pending=pending)
        if not new_events:
            extracted = []
        else:
            extracted = distill_memory_with_llm(new_events, existing_items)

    if extracted is None:
        return ""

    # 3. 合并规则
    if extracted:
        existing_items = merge_distilled_facts(existing_items, extracted)

    # 4. 五档衰减与归档
    active_items, _ = apply_decay_and_archive(existing_items, today=today)

    # 5. 容量控制 (<= 3600)
    final_items = apply_capacity_control(active_items)

    # 6. 写回记忆卡（保留人工备注整段不动）
    updated_card = write_memory_card(final_items, manual_notes=manual_notes)
    if pending:
        _atomic_text(STATE_PATH, json.dumps(pending, ensure_ascii=False))
    return updated_card


def _read_lines(path: str) -> List[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return f.readlines()


def _read_undistilled_events(*, pending=None) -> str:
    """读取上次提炼之后的未提炼事件文本。

    读取位置按月份记录：跨月时先读完上个月剩下的，再从当月第 1 行读起。
    （旧逻辑只记行号不记月份，跨月后会漏掉新月份前若干行事件。）
    """
    now_month = datetime.now().strftime("%Y-%m")
    try:
        state = {}
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as sf:
                    state = json.load(sf)
            except Exception:
                pass

        last_month = state.get("month") or now_month  # 旧状态没有 month：按当月处理
        last_idx = int(state.get("last_line_idx", 0) or 0)
        chunks = []
        if last_month != now_month:
            prev_lines = _read_lines(os.path.join(EVENT_DIR, f"{last_month}.md"))
            chunks.append("".join(prev_lines[last_idx:]))
            last_idx = 0

        cur_lines = _read_lines(os.path.join(EVENT_DIR, f"{now_month}.md"))
        if last_idx > len(cur_lines):
            last_idx = 0  # 文件被替换或截断：从头读
        chunks.append("".join(cur_lines[last_idx:]))

        state["month"] = now_month
        state["last_line_idx"] = len(cur_lines)
        state["last_distill_time"] = time.time()
        if pending is None:
            _atomic_text(STATE_PATH, json.dumps(state, ensure_ascii=False))
        else:
            pending.update(state)

        return "".join(chunks)
    except Exception as e:
        if pending is not None:
            raise
        logger.bind(tag=TAG).error(f"读取新事件异常: {e}")
        return ""


def archive_old_event_months(today: Optional[date] = None, keep_months: int = EVENT_KEEP_MONTHS) -> int:
    """把 keep_months 个月之前的 02-事件/YYYY-MM.md 压缩到 99-归档/事件/YYYY-MM.md.gz。

    压缩后读回逐字节比对一致才删原文件；目标已存在则跳过不覆盖。返回归档的文件数。
    """
    if today is None:
        today = datetime.now().date()
    if not os.path.isdir(EVENT_DIR):
        return 0
    cutoff = today.year * 12 + today.month - (keep_months - 1)
    done = 0
    for name in sorted(os.listdir(EVENT_DIR)):
        m = re.fullmatch(r"(\d{4})-(\d{2})\.md", name)
        if not m or int(m.group(1)) * 12 + int(m.group(2)) >= cutoff:
            continue
        src = os.path.join(EVENT_DIR, name)
        dst = os.path.join(EVENT_ARCHIVE_DIR, name + ".gz")
        if os.path.exists(dst):
            logger.bind(tag=TAG).warning(f"事件归档已存在，跳过不覆盖: {dst}")
            continue
        os.makedirs(EVENT_ARCHIVE_DIR, exist_ok=True)
        with open(src, "rb") as f:
            raw = f.read()
        tmp = dst + ".tmp"
        with gzip.open(tmp, "wb") as g:
            g.write(raw)
        with gzip.open(tmp, "rb") as g:
            if g.read() != raw:
                os.remove(tmp)
                logger.bind(tag=TAG).error(f"事件归档校验不一致，保留原文件: {src}")
                continue
        os.replace(tmp, dst)
        os.remove(src)
        done += 1
        logger.bind(tag=TAG).info(f"事件流 {name} 已压缩归档到 {dst}（{len(raw)} 字节）")
    return done


def check_and_trigger_periodic_distill(is_timer: bool = False):
    """触发周期提炼任务（异步执行，不阻塞对话）"""
    global _dialogue_turn_counter
    _dialogue_turn_counter = 0

    def _async_distill():
        logger.bind(tag=TAG).info(
            f"触发记忆卡周期提炼任务 (原因: {'定时60分钟' if is_timer else '满20轮对话'})..."
        )
        _event_queue.join()
        run_memory_distillation()

    t = threading.Thread(target=_async_distill, name="MemoryDistillThread", daemon=True)
    t.start()


# ==========================================
# 注入 Prompt: 「机器维护」区整段拼进 user 前缀
# ==========================================

def get_memory_card_for_prompt() -> str:
    """
    「机器维护」区整段拼进最后一轮 user 消息前缀，与记忆卡一起送 LLM
    """
    machine_items, _ = read_memory_card()
    if not machine_items:
        return ""

    lines = [
        f"- [{it['tier']}] {it['text']}｜last:{it['last']}｜hits:{it['hits']}"
        for it in machine_items
    ]
    return "\n".join(lines)
