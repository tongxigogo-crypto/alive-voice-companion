import json
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
TAG = __name__


async def handleAbortMessage(conn: "ConnectionHandler"):
    conn.logger.bind(tag=TAG).info("Abort message received")
    # 设置成打断状态，会自动打断llm、tts任务
    conn.close_after_chat = False
    conn.client_abort = True
    conn.abort_generation = (
        getattr(conn, "abort_generation", 0)
        if isinstance(getattr(conn, "abort_generation", 0), int)
        else 0
    ) + 1
    conn.last_abort_time = time.time()
    cur_sid = getattr(conn, "sentence_id", None)
    if cur_sid and cur_sid in getattr(conn, "proactive_sentence_ids", set()):
        if hasattr(conn, "get_proactive_status") and conn.get_proactive_status(cur_sid) == "pending":
            if hasattr(conn, "set_proactive_status"):
                conn.set_proactive_status(cur_sid, "aborted")
    conn.clear_queues()
    # 打断客户端说话状态
    await conn.websocket.send(
        json.dumps({"type": "tts", "state": "stop", "session_id": conn.session_id})
    )
    conn.clearSpeakStatus()
    conn.logger.bind(tag=TAG).info("Abort message received-end")
