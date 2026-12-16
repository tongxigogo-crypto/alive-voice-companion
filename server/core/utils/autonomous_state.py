"""小肥鱼单版升级核心契约与统一状态管理器 (Autonomous State Manager)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单1返修与硬化)

核心设计与安全红线:
1. 不可变来源快照 (SourceSnapshot): 底层只读对象，禁止在调用链中篡改 source 或伪造 is_master，携带不可伪造的回合ID (turn_id)。
2. 严格 Fail-Closed 防御: 状态文件损坏、不完整或版本不符时，保留现场备份，全面暂停并收回所有自主权限，拒绝放权。
3. 全面覆盖的暂停与临界区原子检查 (Kill-Switch): 加载、检查、修改、提交置于同一锁内，彻底杜绝并发空隙。
4. 事务性发布防幽灵操作: 磁盘持久化成功后才发布为内存状态；持久化失败时保留原内存缓存，不留幽灵数据。
5. 深度防御数据隔离: 读取接口一律返回深拷贝或只读元组，彻底杜绝白名单与运行时字典被原地污染。
6. 事项与谈资状态机合法跃迁: 严格遵循状态转移表，终态（已完成/已取消/已分享/已丢弃/已过期）禁止逆向反跳，拒绝未知状态；事项对齐规格 running 并在加载时自动迁移旧值。
7. 分布式全局唯一 ID: 采用时间戳 + UUID 双保险，解决截断与高频并发下的 ID 碰撞问题。
8. 明确用户事实分流: 用户事实严格走现有记忆库机制，私有状态库严禁另建 user_facts。
"""

import copy
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple


class ExecutionSource(str, Enum):
    """不可伪造的执行来源枚举"""
    MASTER = "master"          # 主人 / 老大 (唯一可信主人身份)
    BYSTANDER = "bystander"    # 旁人 / 客人 / 朋友
    AUTONOMOUS = "autonomous"  # 机器人自发后台任务
    TOUCH = "touch"            # 硬件物理触碰


class TodoStatus(str, Enum):
    """事项五状态状态机 (执行规格: pending, running, deferred, completed, cancelled)"""
    PENDING = "pending"        # 待办
    RUNNING = "running"        # 执行中 (规格标准值)
    DEFERRED = "deferred"      # 延期 (规格标准值)
    COMPLETED = "completed"    # 完成 (终态)
    CANCELLED = "cancelled"    # 取消 (终态)
    IN_PROGRESS = "running"    # 执行中 (别名兼容)
    POSTPONED = "deferred"     # 延期 (别名兼容)

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("running", "in_progress"):
                return cls.RUNNING
            if v in ("deferred", "postponed"):
                return cls.DEFERRED
        return None


# 事项合法状态转移表 (Terminal 状态禁止逆向转移)
VALID_TODO_TRANSITIONS: Dict[TodoStatus, Set[TodoStatus]] = {
    TodoStatus.PENDING: {
        TodoStatus.RUNNING,
        TodoStatus.DEFERRED,
        TodoStatus.COMPLETED,
        TodoStatus.CANCELLED,
    },
    TodoStatus.RUNNING: {
        TodoStatus.DEFERRED,
        TodoStatus.COMPLETED,
        TodoStatus.CANCELLED,
    },
    TodoStatus.DEFERRED: {
        TodoStatus.PENDING,
        TodoStatus.RUNNING,
        TodoStatus.CANCELLED,
    },
    TodoStatus.COMPLETED: set(),  # 终态：已完成不可再退回
    TodoStatus.CANCELLED: set(),  # 终态：已取消不可再退回
}


class TopicStatus(str, Enum):
    """谈资五状态状态机"""
    CANDIDATE = "candidate"    # 候选
    SHARED = "shared"          # 已分享 (终态)
    DEFERRED = "deferred"      # 延期
    DISCARDED = "discarded"    # 丢弃 (终态)
    EXPIRED = "expired"        # 过期 (终态)

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            v = value.strip().lower()
            for member in cls:
                if member.value == v:
                    return member
        return None


# 谈资合法状态转移表 (终态禁止逆向转移)
VALID_TOPIC_TRANSITIONS: Dict[TopicStatus, Set[TopicStatus]] = {
    TopicStatus.CANDIDATE: {
        TopicStatus.SHARED,
        TopicStatus.DEFERRED,
        TopicStatus.DISCARDED,
        TopicStatus.EXPIRED,
    },
    TopicStatus.DEFERRED: {
        TopicStatus.CANDIDATE,
        TopicStatus.SHARED,
        TopicStatus.DISCARDED,
        TopicStatus.EXPIRED,
    },
    TopicStatus.SHARED: set(),     # 终态：已分享不可再变
    TopicStatus.DISCARDED: set(),  # 终态：已丢弃不可再变
    TopicStatus.EXPIRED: set(),    # 终态：已过期不可再变
}


class NoteCategory(str, Enum):
    """私有笔记分类 (注意：用户事实严格走现有记忆库，不在此存私有库)"""
    AGENT_OBSERVATION = "agent_observation"    # 机器人自发推测与观察 (私有状态)
    AGENT_TODO = "agent_todo"                  # 待办计划与自设目标 (私有状态)


class SourceSnapshot:
    """不可变且不可篡改的执行来源快照"""
    __slots__ = ("_source", "_session_id", "_speaker_label", "_turn_id", "_metadata", "_timestamp", "_generation")

    def __init__(
        self,
        source: ExecutionSource,
        session_id: str = "",
        speaker_label: str = "",
        turn_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        timestamp: Optional[str] = None,
        generation: Optional[int] = None,
    ):
        if not isinstance(source, ExecutionSource):
            try:
                source = ExecutionSource(str(source).lower())
            except ValueError:
                source = ExecutionSource.AUTONOMOUS
        object.__setattr__(self, "_source", source)
        object.__setattr__(self, "_session_id", str(session_id or ""))
        object.__setattr__(self, "_speaker_label", str(speaker_label or ""))
        object.__setattr__(self, "_turn_id", str(turn_id or ""))
        object.__setattr__(
            self,
            "_metadata",
            copy.deepcopy(dict(metadata or {})),
        )
        object.__setattr__(
            self,
            "_timestamp",
            str(timestamp) if timestamp else datetime.now().isoformat(timespec="seconds"),
        )
        if generation is None:
            try:
                from core.utils.autonomous_state import get_state_manager
                generation = get_state_manager().get_generation()
            except Exception:
                generation = 1
        object.__setattr__(self, "_generation", int(generation))

    def __setattr__(self, key, value):
        raise AttributeError("SourceSnapshot 是不可变对象，禁止在调用链中篡改执行来源")

    def __delattr__(self, key):
        raise AttributeError("SourceSnapshot 是不可变对象，禁止删除属性")

    @property
    def generation(self) -> int:
        return getattr(self, "_generation", 1)

    @property
    def source(self) -> ExecutionSource:
        return self._source

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def speaker_label(self) -> str:
        return self._speaker_label

    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def metadata(self) -> Dict[str, Any]:
        return copy.deepcopy(self._metadata)

    @property
    def timestamp(self) -> str:
        return self._timestamp

    @property
    def is_master(self) -> bool:
        """严格依据不可变来源判定，严禁根据模型输入伪造"""
        return self._source == ExecutionSource.MASTER

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self._source.value,
            "session_id": self._session_id,
            "speaker_label": self._speaker_label,
            "turn_id": self._turn_id,
            "is_master": self.is_master,
            "generation": getattr(self, "_generation", 1),
            "metadata": copy.deepcopy(self._metadata),
            "timestamp": self._timestamp,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SourceSnapshot":
        if not isinstance(data, dict):
            return cls(source=ExecutionSource.AUTONOMOUS)
        source_str = data.get("source", "autonomous")
        try:
            source = ExecutionSource(source_str)
        except ValueError:
            source = ExecutionSource.AUTONOMOUS
        return cls(
            source=source,
            session_id=data.get("session_id", ""),
            speaker_label=data.get("speaker_label", ""),
            turn_id=data.get("turn_id", ""),
            metadata=data.get("metadata", {}),
            timestamp=data.get("timestamp"),
            generation=data.get("generation", 1),
        )

    def __repr__(self) -> str:
        return (
            f"<SourceSnapshot source={self._source.value} "
            f"speaker={self._speaker_label} turn={self._turn_id} is_master={self.is_master}>"
        )


@dataclass(frozen=True)
class VoiceProfileContext:
    """不可变声音快照机制 (VoiceProfileContext)
    音色、语气上下文、语速、音高在每句开始时形成不可变快照。
    该句全部请求与重试使用同一快照，下一句才能生效。
    """
    speaker: str
    context_texts: Optional[Tuple[str, ...]] = None
    speech_rate: int = 0
    pitch: int = 0
    scene: str = "默认"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "speaker": self.speaker,
            "context_texts": list(self.context_texts) if self.context_texts else None,
            "speech_rate": self.speech_rate,
            "pitch": self.pitch,
            "scene": self.scene,
        }


# 默认合法音色池 (不可变元组常量，保护执行端白名单)
DEFAULT_VOICE = "multi_male_jamie_v3_uranus_bigtts"
ALLOWED_VOICE_POOL: Tuple[str, ...] = (
    "multi_male_jamie_v3_uranus_bigtts",
    "zh_male_sophie_uranus_bigtts",     # 备选：魅力苏菲 2.0（年轻男声，中英混说）
    "zh_male_yangguangqingnian_uranus_bigtts",  # 备选：阳光青年 2.0
    "zh_male_m191_uranus_bigtts",       # 备选：云舟 2.0
    "zh_female_xiaohe_uranus_bigtts",   # 旧版：小何
)

# 默认初始权限
DEFAULT_PERMISSIONS: Dict[str, bool] = {
    "P1_speaking_style": True,     # 语气与语速自主
    "P2_voice_choice": True,        # 音色池自主切换
    "P3_device_adjust": True,       # 音量与亮度自主调节
    "P4_manage_notes": True,        # 管理私有观察与事项
    "P5_explore_public": True,      # 自主探索公开资料
    "P6_schedule_activity": True,   # 安排活动与学习节奏
    "P7_apply_capability": True,    # 主动申请新能力
}

# 状态文件必需的关键结构顶层键
REQUIRED_STATE_FIELDS: Set[str] = {
    "version",
    "is_paused",
    "permissions",
    "voice_profile",
    "todos",
    "topics",
    "notes",
}


class AutonomousStateManager:
    """小肥鱼单服务单状态管理器"""

    def __init__(self, state_dir: Optional[str] = None):
        if state_dir:
            self.state_dir = os.path.abspath(state_dir)
        else:
            env_dir = os.environ.get("XFY_STATE_DIR")
            if env_dir:
                self.state_dir = os.path.abspath(env_dir)
            else:
                self.state_dir = os.path.abspath("./data/state/private")

        self.state_file = os.path.join(self.state_dir, "autonomous_state.json")
        self.log_file = os.path.join(self.state_dir, "autonomous_log.jsonl")

        self._lock = threading.RLock()
        self._cache_mtime: Optional[float] = None
        self._data: Dict[str, Any] = {}
        self._is_corrupted = False
        self._last_corrupted_bak_mtime: Optional[float] = None
        self._generation: int = 1
        self._device_cooldowns: Dict[str, Dict[str, float]] = {}
        self._device_mutes: Dict[str, bool] = {}

        # 确保目录存在并完成初始化加载
        os.makedirs(self.state_dir, exist_ok=True)
        self._load_locked()

    def _get_default_data(self) -> Dict[str, Any]:
        return {
            "version": "1.1",
            "is_paused": False,  # 一键全局止血开关 (Kill-Switch)
            "generation": 1,     # 全局运行代次，暂停/恢复自动递增，失效旧任务
            "permissions": dict(DEFAULT_PERMISSIONS),
            "voice_profile": {
                "current": DEFAULT_VOICE,
                "previous": None,
                "default": DEFAULT_VOICE,
                "allowed_pool": list(ALLOWED_VOICE_POOL),
            },
            "manual_overrides": {
                "speaker_volume": False,
                "screen_brightness": False,
            },
            "exploration_quota": {
                "last_round_ts": 0.0,
                "hourly_round_count": 0,
                "current_round_searches": 0,
                "current_round_reads": 0,
            },
            "todos": [],
            "topics": [],
            "notes": {
                # 用户事实严格走现有记忆库，不在此建立私有事实库
                "agent_observations": [],
                "agent_todos": [],
            },
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }

    def _load_locked(self) -> Dict[str, Any]:
        with self._lock:
            if not os.path.exists(self.state_file):
                # 首次初始化：安全生成默认状态并落盘
                self._data = self._get_default_data()
                self._is_corrupted = False
                self._commit_data_locked(self._data)
                return self._data

            try:
                st = os.stat(self.state_file)
                # 若文件自上次检查未被外部修改且已有内存状态，直接复用缓存，绝不频繁读盘或重复备份
                if self._cache_mtime == st.st_mtime and self._data:
                    return self._data

                with open(self.state_file, "r", encoding="utf-8") as f:
                    content = f.read()

                if not content.strip():
                    raise ValueError("状态文件内容为空")

                loaded = json.loads(content)
                if not isinstance(loaded, dict):
                    raise ValueError("状态文件内容不是有效的 JSON 字典")

                # 严格校验已有状态的关键结构与字段完整性 (Fail-Closed 红线)
                missing_fields = REQUIRED_STATE_FIELDS - set(loaded.keys())
                if missing_fields:
                    raise ValueError(f"状态结构损坏: 缺少关键结构字段 {sorted(list(missing_fields))}")

                if not isinstance(loaded.get("version"), str):
                    raise ValueError("状态版本字段类型错误")
                if loaded["version"] not in ("1.0", "1.1"):
                    raise ValueError(f"不支持的状态版本: {loaded['version']}")

                if not isinstance(loaded.get("is_paused"), bool):
                    raise ValueError("is_paused 字段类型错误，必须为布尔值")

                if not isinstance(loaded.get("permissions"), dict):
                    raise ValueError("permissions 字段类型错误，必须为字典")

                if not isinstance(loaded.get("voice_profile"), dict):
                    raise ValueError("voice_profile 字段类型错误，必须为字典")

                if not isinstance(loaded.get("todos"), list):
                    raise ValueError("todos 字段类型错误，必须为列表")

                if not isinstance(loaded.get("topics"), list):
                    raise ValueError("topics 字段类型错误，必须为列表")

                if not isinstance(loaded.get("notes"), dict):
                    raise ValueError("notes 字段类型错误，必须为字典")

                # 【Fail-Closed 核心规则】不完整的已有状态不得补成全权限！
                # 缺失的权限项严格按 Fail-Closed 补 False，决不自动向外部放权
                perms = loaded["permissions"]
                for k in DEFAULT_PERMISSIONS:
                    if k not in perms or not isinstance(perms[k], bool):
                        perms[k] = False

                # 校验与规范化音色配置
                vp = loaded["voice_profile"]
                if "current" not in vp or vp["current"] not in ALLOWED_VOICE_POOL:
                    vp["current"] = DEFAULT_VOICE
                if "allowed_pool" not in vp or not isinstance(vp["allowed_pool"], (list, tuple)):
                    vp["allowed_pool"] = list(ALLOWED_VOICE_POOL)
                if "default" not in vp or vp["default"] not in ALLOWED_VOICE_POOL:
                    vp["default"] = DEFAULT_VOICE

                # 事项状态对齐与迁移：将旧的 in_progress 迁移为 running，postponed 迁移为 deferred
                for item in loaded["todos"]:
                    if not isinstance(item, dict):
                        raise ValueError("todos 列表中包含非字典条目")
                    if "status" in item:
                        s = str(item["status"]).strip().lower()
                        if s in ("running", "in_progress"):
                            item["status"] = TodoStatus.RUNNING.value
                        elif s in ("deferred", "postponed"):
                            item["status"] = TodoStatus.DEFERRED.value
                        elif s not in [st.value for st in TodoStatus]:
                            raise ValueError(f"事项包含未知非法状态: {item['status']}")

                # 谈资状态迁移与合法性校验
                for t in loaded["topics"]:
                    if not isinstance(t, dict):
                        raise ValueError("topics 列表中包含非字典条目")
                    if "status" in t:
                        ts = str(t["status"]).strip().lower()
                        if ts not in [st.value for st in TopicStatus]:
                            raise ValueError(f"谈资包含未知非法状态: {t['status']}")

                # 确保私有笔记中不残留已废弃的 user_facts
                loaded["notes"].pop("user_facts", None)
                if "agent_observations" not in loaded["notes"]:
                    loaded["notes"]["agent_observations"] = []
                if "agent_todos" not in loaded["notes"]:
                    loaded["notes"]["agent_todos"] = []

                # 版本迁移
                if loaded["version"] == "1.0":
                    loaded["version"] = "1.1"

                # 补充非特权运行时容器
                if "manual_overrides" not in loaded or not isinstance(loaded["manual_overrides"], dict):
                    loaded["manual_overrides"] = {"speaker_volume": False, "screen_brightness": False}
                if "exploration_quota" not in loaded or not isinstance(loaded["exploration_quota"], dict):
                    loaded["exploration_quota"] = {
                        "last_round_ts": 0.0,
                        "hourly_round_count": 0,
                        "current_round_searches": 0,
                        "current_round_reads": 0,
                    }

                if "generation" in loaded:
                    try:
                        self._generation = max(self._generation, int(loaded["generation"]))
                    except (ValueError, TypeError):
                        pass

                self._data = loaded
                self._cache_mtime = st.st_mtime
                self._is_corrupted = False
                return self._data

            except Exception as e:
                # 状态文件存在但损坏或不完整：严格触发 Fail-Closed 防御熔断！
                # 1. 仅在首次发现损坏或文件内容更新时备份，绝不因频繁读取刷爆磁盘
                st_mtime = None
                try:
                    if os.path.exists(self.state_file):
                        st_mtime = os.stat(self.state_file).st_mtime
                        if self._last_corrupted_bak_mtime != st_mtime:
                            corrupted_bak = f"{self.state_file}.corrupted.{int(time.time())}"
                            shutil.copy2(self.state_file, corrupted_bak)
                            self._last_corrupted_bak_mtime = st_mtime
                except Exception:
                    pass

                # 2. 标记损坏状态，强制全局暂停，关闭全部自主权限，记录 mtime 缓存
                self._is_corrupted = True
                if st_mtime is not None:
                    self._cache_mtime = st_mtime
                safe_paused_data = self._get_default_data()
                safe_paused_data["is_paused"] = True
                safe_paused_data["permissions"] = {k: False for k in DEFAULT_PERMISSIONS}
                safe_paused_data["corrupted_error"] = str(e)
                self._data = safe_paused_data
                return self._data

    def _commit_data_locked(self, draft: Dict[str, Any], allow_reset: bool = False):
        """原子写入状态文件并发布内存状态。
        【事务性保证】先落盘写入临时文件并原子替换；持久化成功后才发布为当前内存状态。
        若持久化失败（如 os.replace 或 dump 抛错），绝不修改 self._data，彻底根除幽灵操作！
        """
        # 处于损坏熔断态时，除显式 reset_corrupted_state 外，禁止常规提交覆盖损坏文件
        if self._is_corrupted and not allow_reset:
            raise RuntimeError("状态处于损坏熔断态，常规写入被拒绝，请先由主人调用 reset_corrupted_state 修复")

        draft["updated_at"] = datetime.now().isoformat(timespec="seconds")
        os.makedirs(self.state_dir, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(dir=self.state_dir, prefix=".state-tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(draft, f, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp_path, self.state_file)
            self._cache_mtime = os.stat(self.state_file).st_mtime
            # 只有原子替换成功后，才正式发布内存状态
            self._data = draft
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def _save_locked(self):
        """兼容保留的保存入口，调用事务性提交"""
        with self._lock:
            self._commit_data_locked(self._data)

    def _append_log_locked(self, action: str, source: SourceSnapshot, details: Dict[str, Any]):
        """以 JSONL 追加操作审计流水"""
        with self._lock:
            record = {
                "action": str(action),
                "source": source.to_dict(),
                "details": copy.deepcopy(details),
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:
                pass

    # ==================== 状态损坏与健康感知 ====================

    def is_corrupted(self) -> bool:
        """检查状态管理器是否处于文件损坏 Fail-Closed 熔断态"""
        with self._lock:
            return self._is_corrupted

    def reset_corrupted_state(self, source: SourceSnapshot) -> bool:
        """仅主人可显式确认并重置损坏状态；健康状态下调用直接拒绝，防止误清空数据与事项"""
        if not source.is_master:
            return False
        with self._lock:
            if not self._is_corrupted:
                return False
            draft = self._get_default_data()
            try:
                self._commit_data_locked(draft, allow_reset=True)
                self._is_corrupted = False
                self._append_log_locked("reset_corrupted_state", source, {"status": "repaired"})
                return True
            except Exception:
                return False

    # ==================== 权限与全局暂停 (Kill-Switch) 与运行代次 ====================

    def get_generation(self) -> int:
        with self._lock:
            return getattr(self, "_generation", 1)

    def bump_generation(self) -> int:
        with self._lock:
            self._generation = getattr(self, "_generation", 1) + 1
            if self._data and not self._is_corrupted:
                draft = copy.deepcopy(self._data)
                draft["generation"] = self._generation
                try:
                    self._commit_data_locked(draft)
                except Exception:
                    pass
            return self._generation

    def get_device_cooldown(self, device_id: str, action_key: str) -> float:
        with self._lock:
            return getattr(self, "_device_cooldowns", {}).get(str(device_id), {}).get(action_key, 0.0)

    def set_device_cooldown(self, device_id: str, action_key: str, ts: float):
        with self._lock:
            if not hasattr(self, "_device_cooldowns"):
                self._device_cooldowns = {}
            if str(device_id) not in self._device_cooldowns:
                self._device_cooldowns[str(device_id)] = {}
            self._device_cooldowns[str(device_id)][action_key] = float(ts)

    def is_device_muted(self, device_id: str) -> bool:
        with self._lock:
            return bool(getattr(self, "_device_mutes", {}).get(str(device_id), False))

    def set_device_muted(self, device_id: str, muted: bool):
        with self._lock:
            if not hasattr(self, "_device_mutes"):
                self._device_mutes = {}
            self._device_mutes[str(device_id)] = bool(muted)

    def is_paused(self) -> bool:
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return True
            return bool(self._data.get("is_paused", False))

    def set_paused(self, paused: bool, source: SourceSnapshot) -> bool:
        """全局一键止血开关。主人可随时暂停，旁人不可修改。
        任何暂停或恢复跃迁均递增运行代次 (generation)，使等待中的旧任务彻底失效，杜绝恢复后发声！
        """
        if not source.is_master:
            return False
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            draft = copy.deepcopy(self._data)
            draft["is_paused"] = bool(paused)
            self._generation = getattr(self, "_generation", 1) + 1
            draft["generation"] = self._generation
            self._commit_data_locked(draft)
            self._append_log_locked("set_paused", source, {"is_paused": paused, "generation": self._generation})
            return True

    def check_permission(self, perm_key: str) -> bool:
        """检查特定权限，若全局暂停或状态损坏则一律返回 False"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted or self._data.get("is_paused", False):
                return False
            return bool(self._data.get("permissions", {}).get(perm_key, False))

    def set_permission(self, perm_key: str, enable: bool, source: SourceSnapshot) -> bool:
        if not source.is_master:
            return False
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if perm_key in self._data.get("permissions", {}):
                draft = copy.deepcopy(self._data)
                draft["permissions"][perm_key] = bool(enable)
                self._commit_data_locked(draft)
                self._append_log_locked("set_permission", source, {"key": perm_key, "enable": enable})
                return True
            return False

    def get_all_permissions(self) -> Dict[str, bool]:
        with self._lock:
            self._load_locked()
            return copy.deepcopy(self._data.get("permissions", {}))

    # ==================== 音色管理 (Voice Profile) ====================

    def get_voice_profile(self) -> Dict[str, Any]:
        """返回深拷贝的音色配置，防止外部原地篡改 allowed_pool"""
        with self._lock:
            self._load_locked()
            vp = self._data.get("voice_profile", {})
            return copy.deepcopy(vp)

    def set_voice(self, new_voice: str, source: SourceSnapshot) -> bool:
        """设置新音色 (必须处于受控白名单内，同一临界区内完成校验与提交)"""
        # 严格检查受控白名单常量，绝不信任动态可能被修改的列表
        if new_voice not in ALLOWED_VOICE_POOL:
            return False

        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return False
            if not bool(self._data.get("permissions", {}).get("P2_voice_choice", False)) and not source.is_master:
                return False

            draft = copy.deepcopy(self._data)
            vp = draft["voice_profile"]
            if vp.get("current") == new_voice:
                return True

            vp["previous"] = vp.get("current")
            vp["current"] = new_voice
            self._commit_data_locked(draft)
            self._append_log_locked("set_voice", source, {"new_voice": new_voice, "previous": vp["previous"]})
            return True

    def restore_previous_voice(self, source: SourceSnapshot) -> Optional[str]:
        """恢复上一设置的音色 (同一临界区内完成校验与提交)"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return None
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return None
            if not bool(self._data.get("permissions", {}).get("P2_voice_choice", False)) and not source.is_master:
                return None

            draft = copy.deepcopy(self._data)
            vp = draft["voice_profile"]
            prev = vp.get("previous")
            if not prev or prev not in ALLOWED_VOICE_POOL:
                return None
            vp["previous"] = vp["current"]
            vp["current"] = prev
            self._commit_data_locked(draft)
            self._append_log_locked("restore_previous_voice", source, {"restored_to": prev})
            return prev

    def restore_default_voice(self, source: SourceSnapshot) -> Optional[str]:
        """恢复为固定默认音色 (同一临界区内完成校验与提交)"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return None
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return None
            if not bool(self._data.get("permissions", {}).get("P2_voice_choice", False)) and not source.is_master:
                return None

            draft = copy.deepcopy(self._data)
            vp = draft["voice_profile"]
            default_v = vp.get("default", DEFAULT_VOICE)
            vp["previous"] = vp["current"]
            vp["current"] = default_v
            self._commit_data_locked(draft)
            self._append_log_locked("restore_default_voice", source, {"restored_to": default_v})
            return default_v

    def create_voice_context(
        self,
        scene: str = "默认",
        context_texts: Optional[List[str]] = None,
        speech_rate: int = 0,
        pitch: int = 0,
        fallback_speaker: Optional[str] = None,
    ) -> VoiceProfileContext:
        """在每句开始时原子提取当前音色并结合场景参数锁定为不可变快照"""
        with self._lock:
            self._load_locked()
            vp = self._data.get("voice_profile", {})
            cur = vp.get("current", fallback_speaker or DEFAULT_VOICE)
            return VoiceProfileContext(
                speaker=cur,
                context_texts=tuple(context_texts) if context_texts else None,
                speech_rate=int(speech_rate),
                pitch=int(pitch),
                scene=str(scene),
            )

    # ==================== 手动覆盖锁存 (Manual Overrides) ====================

    def is_manual_override(self, property_name: str) -> bool:
        """检查指定属性是否处于主人手动覆盖状态"""
        with self._lock:
            self._load_locked()
            return bool(self._data.get("manual_overrides", {}).get(property_name, False))

    def set_manual_override(self, property_name: str, overridden: bool, source: SourceSnapshot) -> bool:
        """仅主人手动操作能建立覆盖锁存；明确恢复时可解除"""
        if not source.is_master:
            return False
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            draft = copy.deepcopy(self._data)
            mo = draft.setdefault("manual_overrides", {})
            mo[property_name] = bool(overridden)
            self._commit_data_locked(draft)
            self._append_log_locked("set_manual_override", source, {"property": property_name, "overridden": overridden})
            return True

    # ==================== 事项管理 (Todos) ====================

    def add_todo(self, title: str, source: SourceSnapshot, next_check_time: str = "", notes: str = "") -> Optional[str]:
        """添加新事项 (同一临界区完成权限校验与事务落盘)"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return None
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return None
            if not bool(self._data.get("permissions", {}).get("P4_manage_notes", False)) and not source.is_master:
                return None

            draft = copy.deepcopy(self._data)
            # 唯一 ID: 时间戳 + uuid 防并发重合
            todo_id = f"todo_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            todo_item = {
                "id": todo_id,
                "title": str(title).strip(),
                "source": source.to_dict(),
                "status": TodoStatus.PENDING.value,
                "progress": 0,
                "next_check_time": str(next_check_time or ""),
                "notes": str(notes or ""),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            draft["todos"].append(todo_item)
            self._commit_data_locked(draft)
            self._append_log_locked("add_todo", source, {"todo_id": todo_id, "title": title})
            return todo_id

    def update_todo(
        self,
        todo_id: str,
        source: SourceSnapshot,
        status: Optional[Any] = None,
        progress: Optional[int] = None,
        next_check_time: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> bool:
        """更新事项状态，严格校验合法状态转移，失败不留幽灵修改"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return False
            if not bool(self._data.get("permissions", {}).get("P4_manage_notes", False)) and not source.is_master:
                return False

            draft = copy.deepcopy(self._data)
            for item in draft["todos"]:
                if item["id"] == todo_id:
                    # 1. 状态转移合法性校验
                    if status is not None:
                        if isinstance(status, TodoStatus):
                            target_status = status
                        else:
                            try:
                                target_status = TodoStatus(str(status).lower())
                            except ValueError:
                                raise ValueError(f"未知的事项状态: {status}")

                        # 读取当前状态
                        try:
                            current_status = TodoStatus(item["status"])
                        except ValueError:
                            current_status = TodoStatus.PENDING

                        if current_status != target_status:
                            allowed_next = VALID_TODO_TRANSITIONS.get(current_status, set())
                            if target_status not in allowed_next:
                                raise ValueError(
                                    f"非法状态跃迁: 事项处于终态或不允许从 {current_status.value} 转至 {target_status.value}"
                                )
                            item["status"] = target_status.value

                    if progress is not None:
                        item["progress"] = max(0, min(100, int(progress)))
                    if next_check_time is not None:
                        item["next_check_time"] = str(next_check_time)
                    if notes is not None:
                        item["notes"] = str(notes)

                    item["updated_at"] = datetime.now().isoformat(timespec="seconds")
                    self._commit_data_locked(draft)
                    self._append_log_locked("update_todo", source, {"todo_id": todo_id, "status": item["status"]})
                    return True
            return False

    def list_todos(self, status: Optional[Any] = None) -> List[Dict[str, Any]]:
        with self._lock:
            self._load_locked()
            todos = self._data.get("todos", [])
            if status is None:
                return copy.deepcopy(todos)
            if isinstance(status, TodoStatus):
                status_val = status.value
            else:
                try:
                    status_val = TodoStatus(str(status).strip().lower()).value
                except ValueError:
                    status_val = str(status).strip().lower()
            return [copy.deepcopy(t) for t in todos if t.get("status") == status_val]

    # ==================== 谈资池管理 (Topics Pool) ====================

    def add_topic(
        self,
        title: str,
        url: str,
        summary: str,
        source: SourceSnapshot,
        read_chars: int = 0,
        is_partial: bool = False,
        recommend_reason: str = "",
        ttl_days: int = 7,
    ) -> Optional[str]:
        """添加新谈资，保留阅读范围、真实 URL 并去重，ID 绝对唯一"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return None
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return None
            if not bool(self._data.get("permissions", {}).get("P5_explore_public", False)) and not source.is_master:
                return None

            url_clean = str(url).strip()
            # 严格去重 (相同 URL 视为已有)
            for existing in self._data.get("topics", []):
                if existing.get("url") == url_clean and existing.get("status") != TopicStatus.DISCARDED.value:
                    return existing["id"]

            draft = copy.deepcopy(self._data)
            topic_id = f"tp_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            now_ts = time.time()
            topic_item = {
                "id": topic_id,
                "title": str(title).strip(),
                "url": url_clean,
                "summary": str(summary).strip(),
                "read_chars": int(read_chars),
                "is_partial": bool(is_partial),
                "recommend_reason": str(recommend_reason or ""),
                "feedback": "",
                "status": TopicStatus.CANDIDATE.value,
                "source": source.to_dict(),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "expires_at": datetime.fromtimestamp(now_ts + ttl_days * 86400).isoformat(timespec="seconds"),
            }
            draft["topics"].append(topic_item)
            self._cleanup_topics_in_list(draft["topics"], max_count=100)
            self._commit_data_locked(draft)
            self._append_log_locked("add_topic", source, {"topic_id": topic_id, "url": url_clean})
            return topic_id

    def update_topic_status(
        self,
        topic_id: str,
        status: Any,
        source: SourceSnapshot,
        feedback: str = "",
    ) -> bool:
        """更新谈资状态，严格校验状态机合法性与终态约束"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return False

            # 校验 target_status 是否为合法枚举
            if isinstance(status, TopicStatus):
                target_status = status
            else:
                try:
                    target_status = TopicStatus(str(status).lower())
                except ValueError:
                    raise ValueError(f"未知的谈资状态: {status}")

            draft = copy.deepcopy(self._data)
            for item in draft["topics"]:
                if item["id"] == topic_id:
                    try:
                        current_status = TopicStatus(item["status"])
                    except ValueError:
                        current_status = TopicStatus.CANDIDATE

                    if current_status != target_status:
                        allowed_next = VALID_TOPIC_TRANSITIONS.get(current_status, set())
                        if target_status not in allowed_next:
                            raise ValueError(
                                f"非法谈资状态跃迁: 谈资处于终态或不允许从 {current_status.value} 转至 {target_status.value}"
                            )
                        item["status"] = target_status.value

                    if feedback:
                        item["feedback"] = str(feedback)
                    self._commit_data_locked(draft)
                    self._append_log_locked("update_topic_status", source, {"topic_id": topic_id, "status": item["status"]})
                    return True
            return False

    def list_topics(self, status: Optional[Any] = None, include_expired: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            self._load_locked()
            now_iso = datetime.now().isoformat(timespec="seconds")
            results = []
            if status is not None:
                if isinstance(status, TopicStatus):
                    target_status_val = status.value
                else:
                    try:
                        target_status_val = TopicStatus(str(status).strip().lower()).value
                    except ValueError:
                        target_status_val = str(status).strip().lower()
            else:
                target_status_val = None

            for t in self._data.get("topics", []):
                # 检查是否自然过期
                if not include_expired and t.get("expires_at", "") < now_iso:
                    if t.get("status") == TopicStatus.CANDIDATE.value:
                        t["status"] = TopicStatus.EXPIRED.value
                    continue
                if target_status_val is None:
                    results.append(copy.deepcopy(t))
                elif t.get("status") == target_status_val:
                    results.append(copy.deepcopy(t))
            return results

    def _cleanup_topics_in_list(self, topics: List[Dict[str, Any]], max_count: int = 100):
        """淘汰最旧的已分享/过期/候选谈资，确保谈资池不超过 max_count"""
        if len(topics) <= max_count:
            return
        topics.sort(
            key=lambda x: (
                0 if x.get("status") in (TopicStatus.EXPIRED.value, TopicStatus.DISCARDED.value) else 1,
                x.get("created_at", ""),
            )
        )
        del topics[:-max_count]

    # ==================== 探索额度管理 (Exploration Quota) ====================

    def check_exploration_quota(self) -> Dict[str, Any]:
        """检查当前小时内的探索额度。滚动 1 小时最多 1 轮，每轮 3 搜 5 读"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted or self._data.get("is_paused", False):
                return {
                    "can_start_round": False,
                    "can_search": False,
                    "can_read": False,
                    "hourly_round_count": 0,
                    "searches_left": 0,
                    "reads_left": 0,
                }

            quota = self._data.setdefault(
                "exploration_quota",
                {"last_round_ts": 0.0, "hourly_round_count": 0, "current_round_searches": 0, "current_round_reads": 0},
            )
            now_ts = time.time()
            # 滚动 1 小时窗口重置
            if now_ts - quota.get("last_round_ts", 0.0) >= 3600:
                quota["hourly_round_count"] = 0
                quota["current_round_searches"] = 0
                quota["current_round_reads"] = 0

            can_start = (quota["hourly_round_count"] < 1)
            searches_left = max(0, 3 - quota.get("current_round_searches", 0))
            reads_left = max(0, 5 - quota.get("current_round_reads", 0))

            return {
                "can_start_round": can_start,
                "can_search": searches_left > 0,
                "can_read": reads_left > 0,
                "hourly_round_count": quota.get("hourly_round_count", 0),
                "searches_left": searches_left,
                "reads_left": reads_left,
            }

    def can_start_exploration_round(self) -> bool:
        if self.is_paused():
            return False
        return self.check_exploration_quota()["can_start_round"]

    def start_exploration_round(self, source: SourceSnapshot) -> bool:
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return False
            if not bool(self._data.get("permissions", {}).get("P5_explore_public", False)) and not source.is_master:
                return False

            if not self.can_start_exploration_round():
                return False

            draft = copy.deepcopy(self._data)
            now_ts = time.time()
            quota = draft.setdefault(
                "exploration_quota",
                {"last_round_ts": 0.0, "hourly_round_count": 0, "current_round_searches": 0, "current_round_reads": 0},
            )
            quota["last_round_ts"] = now_ts
            quota["hourly_round_count"] += 1
            quota["current_round_searches"] = 0
            quota["current_round_reads"] = 0
            self._commit_data_locked(draft)
            self._append_log_locked("start_exploration_round", source, {"round": quota["hourly_round_count"]})
            return True

    def consume_exploration_quota(
        self,
        is_search: bool = False,
        is_read: bool = False,
        source: Optional[SourceSnapshot] = None,
    ) -> bool:
        """消耗搜索或正文读取额度 (暂停时自主消耗一律拒绝)"""
        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return False
            if bool(self._data.get("is_paused", False)):
                if source is None or not source.is_master:
                    return False

            status = self.check_exploration_quota()
            draft = copy.deepcopy(self._data)
            quota = draft.setdefault(
                "exploration_quota",
                {"last_round_ts": 0.0, "hourly_round_count": 0, "current_round_searches": 0, "current_round_reads": 0},
            )

            if is_search:
                if not status["can_search"]:
                    return False
                quota["current_round_searches"] += 1
            if is_read:
                if not status["can_read"]:
                    return False
                quota["current_round_reads"] += 1

            now_ts = time.time()
            if quota["hourly_round_count"] == 0:
                quota["hourly_round_count"] = 1
                quota["last_round_ts"] = now_ts

            self._commit_data_locked(draft)
            return True

    def consume_search_quota(self) -> bool:
        return self.consume_exploration_quota(is_search=True)

    def consume_read_quota(self) -> bool:
        return self.consume_exploration_quota(is_read=True)

    # ==================== 私有笔记管理 (Notes) ====================

    def add_note(self, category: Any, content: str, source: SourceSnapshot) -> Optional[str]:
        """记录私有观察或思考代办。注意：用户事实严格走现有记忆库，严禁在此建立私有事实库"""
        # 检查是否误存用户事实
        cat_str = str(getattr(category, "value", category)).strip().lower()
        if cat_str in ("user_fact", "user_facts"):
            raise ValueError("用户事实由现有记忆库管理，不在此另建事实库")

        if cat_str not in ("agent_observation", "agent_todo"):
            raise ValueError(f"非法的私有笔记分类: {cat_str}")

        with self._lock:
            self._load_locked()
            if self._is_corrupted:
                return None
            if bool(self._data.get("is_paused", False)) and not source.is_master:
                return None
            if not bool(self._data.get("permissions", {}).get("P4_manage_notes", False)) and not source.is_master:
                return None

            draft = copy.deepcopy(self._data)
            note_id = f"note_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            note_item = {
                "id": note_id,
                "category": cat_str,
                "content": str(content).strip(),
                "source": source.to_dict(),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            # 存入对应分类子列表
            target_list = draft["notes"].setdefault(cat_str + "s", [])
            target_list.append(note_item)
            self._commit_data_locked(draft)
            self._append_log_locked("add_note", source, {"note_id": note_id, "category": cat_str})
            return note_id

    def list_notes(self, category: Optional[NoteCategory] = None) -> List[Dict[str, Any]]:
        with self._lock:
            self._load_locked()
            notes_dict = self._data.get("notes", {})
            if category is None:
                all_notes = []
                for sublist in notes_dict.values():
                    if isinstance(sublist, list):
                        all_notes.extend([copy.deepcopy(n) for n in sublist])
                return all_notes
            cat_val = category.value if isinstance(category, NoteCategory) else str(category)
            return [copy.deepcopy(n) for n in notes_dict.get(cat_val + "s", [])]


# 全局单例管理器
_STATE_MANAGER_INSTANCE: Optional[AutonomousStateManager] = None
_INIT_LOCK = threading.Lock()


def get_state_manager(state_dir: Optional[str] = None) -> AutonomousStateManager:
    """获取单例状态管理器"""
    global _STATE_MANAGER_INSTANCE
    with _INIT_LOCK:
        if _STATE_MANAGER_INSTANCE is None:
            _STATE_MANAGER_INSTANCE = AutonomousStateManager(state_dir=state_dir)
        return _STATE_MANAGER_INSTANCE
