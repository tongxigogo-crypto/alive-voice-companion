import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
EMOJI_MAP = {
    "😂": "funny",
    "😭": "crying",
    "😠": "angry",
    "😔": "sad",
    "😍": "loving",
    "😲": "surprised",
    "😱": "shocked",
    "🤔": "thinking",
    "😌": "relaxed",
    "😴": "sleepy",
    "😜": "silly",
    "🙄": "confused",
    "😶": "neutral",
    "🙂": "happy",
    "😆": "laughing",
    "😳": "embarrassed",
    "😉": "winking",
    "😎": "cool",
    "🤤": "delicious",
    "😘": "kissy",
    "😏": "confident",
}
# 阿美伴学版（CH 美利坚）12 核心表情；固件 2.5.9 起只认这套显示 id。
AME_CORE_EMOTIONS = frozenset("""
neutral happy laughing winking confident thinking surprised embarrassed confused sad sleepy cool
""".split())
# Accepted inputs: the 12 core ids plus the legacy 24/39-key superset from 小肥鱼 2.5.x.
# Anything accepted here must be mapped by WIRE_EMOTION_ALIASES into one of the 12 core ids.
EMOTIONS = frozenset("""
happy playful smirk whisper heartache worried roast annoyed pout idle listening speaking
jealous protect emo sleepy sulk laugh curious smug sad surprised thinking goodnight
neutral funny crying angry loving shocked relaxed silly confused laughing embarrassed
winking cool delicious kissy confident
""".split()) | AME_CORE_EMOTIONS
# Wire output sent to firmware is always one of the 12 core ids (2.5.9 AmeDisplay pack).
# Legacy ids from cached prompts / old firmware emote.json fold into the closest core emotion.
WIRE_EMOTION_ALIASES = {
    # neutral
    "neutral": "neutral",
    "whisper": "neutral",
    "idle": "neutral",
    "listening": "neutral",
    "speaking": "neutral",
    "relaxed": "neutral",
    # happy
    "happy": "happy",
    "loving": "happy",
    "delicious": "happy",
    # laughing
    "laughing": "laughing",
    "laugh": "laughing",
    "funny": "laughing",
    # winking
    "winking": "winking",
    "playful": "winking",
    "jealous": "winking",
    "silly": "winking",
    "kissy": "winking",
    # confident
    "confident": "confident",
    "protect": "confident",
    # thinking
    "thinking": "thinking",
    "curious": "thinking",
    # surprised
    "surprised": "surprised",
    "shocked": "surprised",
    # embarrassed
    "embarrassed": "embarrassed",
    "pout": "embarrassed",
    # confused
    "confused": "confused",
    "annoyed": "confused",
    "angry": "confused",
    # sad
    "sad": "sad",
    "heartache": "sad",
    "worried": "sad",
    "emo": "sad",
    "sulk": "sad",
    "crying": "sad",
    # sleepy
    "sleepy": "sleepy",
    "goodnight": "sleepy",
    # cool
    "cool": "cool",
    "smirk": "cool",
    "smug": "cool",
    "roast": "cool",
}
assert set(WIRE_EMOTION_ALIASES) == set(EMOTIONS)
assert set(WIRE_EMOTION_ALIASES.values()) == set(AME_CORE_EMOTIONS)
SCENE_EMOTIONS = {"轻快": "happy", "耳语": "neutral", "压抑": "sad",
                  "嫌弃": "cool", "吵架": "confused"}
EMOJI_RANGES = [
    (0x1F600, 0x1F64F),
    (0x1F300, 0x1F5FF),
    (0x1F680, 0x1F6FF),
    (0x1F900, 0x1F9FF),
    (0x1FA70, 0x1FAFF),
    (0x2600, 0x26FF),
    (0x2700, 0x27BF),
]


def get_string_no_punctuation_or_emoji(s):
    """去除字符串首尾的空格、标点符号和表情符号"""
    chars = list(s)
    # 处理开头的字符
    start = 0
    while start < len(chars) and is_punctuation_or_emoji(chars[start]):
        start += 1
    # 处理结尾的字符
    end = len(chars) - 1
    while end >= start and is_punctuation_or_emoji(chars[end]):
        end -= 1
    return "".join(chars[start : end + 1])


def is_punctuation_or_emoji(char):
    """检查字符是否为空格、指定标点或表情符号"""
    # 定义需要去除的中英文标点（包括全角/半角）
    punctuation_set = {
        "，",
        ",",  # 中文逗号 + 英文逗号
        "。",
        ".",  # 中文句号 + 英文句号
        "！",
        "!",  # 中文感叹号 + 英文感叹号
        "“",
        "”",
        '"',  # 中文双引号 + 英文引号
        "：",
        ":",  # 中文冒号 + 英文冒号
        "-",
        "－",  # 英文连字符 + 中文全角横线
        "、",  # 中文顿号
        "[",
        "]",  # 方括号
        "【",
        "】",  # 中文方括号
    }
    if char.isspace() or char in punctuation_set:
        return True
    return is_emoji(char)


async def get_emotion(conn: "ConnectionHandler", text, emotion=None):
    """获取文本内的情绪消息"""
    emoji = ""
    explicit = emotion if emotion in EMOTIONS else None
    emotion = explicit or "neutral"
    if not explicit:
        for char in text:
            if char in EMOJI_MAP:
                emoji = char
                emotion = EMOJI_MAP[char]
                break
    emotion = WIRE_EMOTION_ALIASES.get(emotion, emotion)
    try:
        await conn.websocket.send(
            json.dumps(
                {
                    "type": "llm",
                    "text": emoji,
                    "emotion": emotion,
                    "session_id": conn.session_id,
                }
            )
        )
    except Exception as e:
        conn.logger.bind(tag=TAG).warning(f"发送情绪表情失败，错误:{e}")
    return


def is_emoji(char):
    """检查字符是否为emoji表情"""
    code_point = ord(char)
    return any(start <= code_point <= end for start, end in EMOJI_RANGES)


def check_emoji(text):
    """去除文本中的所有emoji表情"""
    return "".join(char for char in text if not is_emoji(char) and char != "\n")
