"""One local companion, separate budgets per paired device. No speech or identity in state."""
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

_lock = threading.RLock()


def window(now):
    local = time.localtime(now)
    date = time.strftime("%Y-%m-%d", local)
    minute = local.tm_hour * 60 + local.tm_min
    return date, ("morning" if 420 <= minute < 480 else "evening" if minute >= 1050 else "quiet")


class ProactiveBudget:
    def __init__(self, device, directory=None):
        root = Path(directory or os.environ.get("XFY_STATE_DIR") or "./data/state/private")
        digest = hashlib.sha256(device.encode()).hexdigest()[:24]
        self.path = root / ("ame-activity-" + digest + ".json")
        self.data = {}
        self.available = True
        with _lock:
            try:
                if self.path.exists():
                    data = json.loads(self.path.read_text())
                    for key in ("owner", "spoke", "count", "probes"):
                        if not isinstance(data.get(key, 0), (int, float)) or data.get(key, 0) < 0:
                            raise ValueError(key)
                    self.data = data
            except (OSError, ValueError, AttributeError, TypeError):
                self.data = {}
                self.available = True
                logging.warning("Activity state unreadable; resetting to empty state.")

    def _save(self):
        if not self.available:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self.data, f)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as exc:
            logging.warning("Activity state could not be saved (%s); keeping in-memory state.", type(exc).__name__)

    def snapshot(self, now):
        day, slot = window(now)
        data = self.data
        owner = data.get("owner", 0)
        same_day = day == data.get("day")
        return (owner if 0 <= now - owner < 21600 else 0,
                data.get("spoke", 0),
                data.get("count", 0) if same_day else 0,
                data.get("probes", 0) if same_day and slot == data.get("window") else 0)

    def heard(self, now):
        with _lock:
            self.data.update(owner=now, probes=0)
            self._save()

    def sent(self, now):
        with _lock:
            day, slot = window(now)
            _, _, count, probes = self.snapshot(now)
            self.data.update(day=day, window=slot, count=count+1, probes=probes+1, spoke=now)
            self._save()
            return count+1, probes+1
