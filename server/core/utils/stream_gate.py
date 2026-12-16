"""Bounded stream control-prefix parsing shared by text and direct_answer."""
import concurrent.futures
import re
from plugins_func.register import Action, ActionResponse
from core.utils.textUtils import EMOTIONS, SCENE_EMOTIONS, WIRE_EMOTION_ALIASES

_TRANSLATE = str.maketrans("【】［］：｜", "[][]:|")
_TAG = re.compile(r"^\[\s*(T(?:\s*:\s*[^\]\n]{0,24})?|S)\s*\]$")
_SCENES = {"吵架", "嫌弃", "压抑", "耳语", "轻快"}
_SCENES_PATTERN = "|".join(sorted(_SCENES | {"默认"}, key=len, reverse=True))
_EMOTIONS_PATTERN = "|".join(sorted(EMOTIONS, key=len, reverse=True))

# Matches malformed leading tags where the LLM dropped '[' or '[T:'
# e.g. "轻快|confident]", "T:轻快|happy]", "[轻快|confident]"
_MALFORMED_HEAD_TAG = re.compile(
    rf"^(?:\[\s*)?(?:T\s*:\s*)?(?P<scene>{_SCENES_PATTERN})\s*\|\s*(?P<emotion>{_EMOTIONS_PATTERN})(?:\s*\]|\s+(?P<first>[^\s\]]))$",
    re.IGNORECASE,
)

# Hard sanitizer for any complete or malformed control tag remnants before TTS / history storage
_LEAKED_TAG_RE = re.compile(
    rf"(?:"
    rf"\[\s*(?:T(?:\s*:\s*[^\]\n]{{0,32}})?|S)\s*\]"
    rf"|(?:\[\s*)?(?:T\s*:\s*)?(?:{_SCENES_PATTERN})\s*\|\s*(?:{_EMOTIONS_PATTERN})(?:\s*\]|(?=\s|[.,!?，。！？]|$))"
    rf"|\bT\s*:\s*(?:{_SCENES_PATTERN})(?:\s*\|\s*(?:{_EMOTIONS_PATTERN}))?\s*\]"
    rf")",
    re.IGNORECASE,
)


def strip_control_tags(text: str) -> str:
    """Remove any complete or malformed [T:scene|emotion] / [S] control tag remnants."""
    if not text:
        return text
    normalized = text.translate(_TRANSLATE)
    if not _LEAKED_TAG_RE.search(normalized):
        return text
    cleaned = _LEAKED_TAG_RE.sub("", normalized)
    return cleaned.lstrip(" \t")


def _norm(s):
    return s.translate(_TRANSLATE)


def _possible(s):
    s = _norm(s).lstrip()
    if not s:
        return False
    if s.startswith("["):
        inner = s[1:].lstrip()
        if re.fullmatch(r"(?:T\s*(?::[^\]\n]*)?|S\s*)?", inner) is not None:
            return True
        for scene in _SCENES | {"默认"}:
            if scene.startswith(inner) or inner.startswith(scene):
                return True
        return False
    if re.fullmatch(r"T\s*(?::\s*[^\]\n]*)?", s) is not None:
        return True
    for scene in _SCENES | {"默认"}:
        if re.match(re.escape(scene) + r"\s*(?:\||$)", s) or (len(s) <= len(scene) and scene.startswith(s)):
            return True
    return False


class GateStream:
    LIMIT = 32

    def __init__(self, allow_unmarked=False):
        self.allow_unmarked = allow_unmarked
        self.pending = ""
        self.decided = False
        self.speak = True
        self.marked = False
        self.scene = "默认"
        self.emotion = None
        self.stopped = False

    def _unmarked(self):
        self.decided = True
        self.speak = self.allow_unmarked

    def _apply_scene_emotion(self, raw_scene: str, raw_emotion):
        self.scene = raw_scene if raw_scene in _SCENES else "默认"
        explicit = raw_emotion.lower() if isinstance(raw_emotion, str) else None
        self.emotion = (
            WIRE_EMOTION_ALIASES.get(explicit, explicit)
            if explicit in EMOTIONS
            else SCENE_EMOTIONS.get(self.scene)
        )

    def feed(self, chunk):
        output = []
        for ch in chunk:
            if self.stopped or (self.decided and not self.speak):
                break
            if not self.decided:
                self.pending += ch
                head = _norm(self.pending).lstrip("\ufeff \t\r\n")
                match = _TAG.fullmatch(head)
                malformed = None if match else _MALFORMED_HEAD_TAG.fullmatch(head)
                if match:
                    inner = re.sub(r"\s+", "", match.group(1))
                    self.decided = self.marked = True
                    self.speak = inner != "S"
                    metadata = inner[2:].split("|", 1) if inner.startswith("T:") else [""]
                    self._apply_scene_emotion(
                        metadata[0], metadata[1] if len(metadata) == 2 else None
                    )
                    self.pending = ""
                elif malformed:
                    self.decided = self.marked = True
                    self.speak = True
                    self._apply_scene_emotion(
                        malformed.group("scene"), malformed.group("emotion")
                    )
                    self.pending = ""
                    if malformed.group("first"):
                        output.append(self._body(ch))
                elif (not head or _possible(head)) and len(self.pending) < self.LIMIT and "]" not in head:
                    continue
                else:
                    held = self.pending
                    norm_head = _norm(head)
                    control_fragment = norm_head.startswith("[") and _possible(head)
                    self.pending = ""
                    self._unmarked()
                    if self.speak and not control_fragment:
                        output.append(self._body(held))
            else:
                output.append(self._body(ch))
        return "".join(output)

    def _body(self, text):
        out = []
        for ch in text:
            if self.stopped:
                break
            if not self.pending and ch not in "[【［":
                out.append(ch)
                continue
            self.pending += ch
            norm = _norm(self.pending)
            if _TAG.fullmatch(norm) or _MALFORMED_HEAD_TAG.fullmatch(norm):
                self.pending = ""
                self.stopped = True
            elif _possible(norm) and "]" not in norm and len(self.pending) < self.LIMIT:
                continue
            else:
                if not (norm.startswith("[") and _possible(norm)):
                    out.append(self.pending)
                self.pending = ""
        return "".join(out)

    def finish(self):
        held = self.pending
        self.pending = ""
        if not self.decided:
            self._unmarked()
            norm_held = _norm(held.lstrip())
            if re.match(rf"^(?:T\s*:\s*)?(?:{_SCENES_PATTERN})\s*\|", norm_held):
                return ""
            is_bracket_frag = norm_held.startswith("[") and _possible(norm_held)
            return held if self.speak and not is_bracket_frag else ""
        if self.speak and not self.stopped:
            norm_held = _norm(held)
            is_bracket_frag = norm_held.startswith("[") and _possible(norm_held)
            return held if held in ("[", "【", "［") or not is_bracket_frag else ""
        return ""


def wait_tool_result(future, timeout, tool_name):
    """Cancel timed-out loop work; caller cancellation remains cancellation."""
    try:
        return future.result(timeout=max(0, timeout))
    except concurrent.futures.TimeoutError:
        future.cancel()
        message = ("本地笔记检索超时，这次没有查到结果，请稍后重试。"
                   if tool_name == "search_notes" else "工具处理超时，这次没有完成，请稍后重试。")
        return ActionResponse(action=Action.ERROR, response=message)
    except concurrent.futures.CancelledError:
        raise
    except Exception:
        return ActionResponse(action=Action.ERROR, response="工具处理失败，这次没有完成，请稍后重试。")
