"""记忆目录迁移回归：可配置目录、跨月读事件不漏、旧月份按月压缩归档。全部在临时目录里跑，不碰真实记忆。

用法（在 main/xiaozhi-server 下）：.venv/bin/python test_memory_dir.py
"""
import gzip
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.utils import memory_obsidian as M  # noqa: E402

failures = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


# 1. 默认目录已不在共享知识库；环境变量可覆盖
check("ObsidianVaults" not in M.DEFAULT_MEMORY_DIR, f"默认记忆目录不在知识库：{M.DEFAULT_MEMORY_DIR}")
out = subprocess.run(
    [sys.executable, "-c", "from core.utils import memory_obsidian as M; print(M.VAULT_DIR); print(M.MEMORY_CARD_PATH)"],
    cwd=os.path.dirname(os.path.abspath(__file__)), env={**os.environ, "XFY_MEMORY_DIR": "/tmp/xfy-x"},
    capture_output=True, text=True,
).stdout.split("\n")
check(out[0] == "/tmp/xfy-x" and out[1] == "/tmp/xfy-x/00-记忆卡.md", "XFY_MEMORY_DIR 覆盖生效")

root = tempfile.mkdtemp(prefix="xfy-memdir-")
M.VAULT_DIR = root
M.EVENT_DIR = os.path.join(root, "02-事件")
M.ARCHIVE_DIR = os.path.join(root, "99-归档")
M.EVENT_ARCHIVE_DIR = os.path.join(M.ARCHIVE_DIR, "事件")
M.STATE_PATH = os.path.join(root, ".distill_state.json")
os.makedirs(M.EVENT_DIR)


def write(month, n, tag):
    with open(os.path.join(M.EVENT_DIR, f"{month}.md"), "a", encoding="utf-8") as f:
        for i in range(n):
            f.write(f"{tag}-{i}\n")


class FakeDT(datetime):
    now_value = datetime(2026, 11, 30, 23, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.now_value


with mock.patch.object(M, "datetime", FakeDT):
    # 2. 旧状态（无 month 字段）兼容：当月从记录的行号接着读
    write("2026-11", 100, "nov")
    with open(M.STATE_PATH, "w") as f:
        json.dump({"last_line_idx": 90}, f)
    got = M._read_undistilled_events()
    check(got.count("nov-") == 10, f"旧状态兼容：接着读当月剩余 10 行（实际 {got.count('nov-')}）")

    # 3. 跨月：11 月又写 5 行，12 月写 3 行 → 两部分都读到
    write("2026-11", 5, "late")
    FakeDT.now_value = datetime(2026, 12, 1, 1, 0)
    write("2026-12", 3, "dec")
    got = M._read_undistilled_events()
    check(got.count("late-") == 5 and got.count("dec-") == 3, f"跨月：读到 11 月剩余 5 行 + 12 月 3 行（实际 {got.count('late-')}+{got.count('dec-')}）")
    st = json.load(open(M.STATE_PATH))
    check(st["month"] == "2026-12" and st["last_line_idx"] == 3, f"状态记到 12 月第 3 行：{st}")

    # 4. 旧逻辑在同一场景会漏掉 12 月事件（证明问题真实存在）
    old_idx, dec_lines = 105, 3
    check(len(list(range(dec_lines))[old_idx:]) == 0, "旧逻辑：12 月只有 3 行而行号停在 105，读不到任何新事件")

    # 5. 再读一次：无新事件
    check(M._read_undistilled_events() == "", "无新事件时返回空")

# 6. 按月归档：保留含当月在内 3 个月，更早的压缩
for mth in ("2026-07", "2026-08", "2026-09", "2026-10"):
    write(mth, 4, mth)
n = M.archive_old_event_months(today=date(2026, 12, 1))
left = sorted(os.listdir(M.EVENT_DIR))
check(n == 3 and left == ["2026-10.md", "2026-11.md", "2026-12.md"], f"12 月时归档 7–9 月，保留 10–12 月：{left}")
with gzip.open(os.path.join(M.EVENT_ARCHIVE_DIR, "2026-08.md.gz"), "rt", encoding="utf-8") as g:
    check(g.read().count("2026-08-") == 4, "压缩包内容完整可读")

# 7. 目标已存在时不覆盖、不删原文件
write("2026-09", 2, "again")
n = M.archive_old_event_months(today=date(2026, 12, 1))
check(n == 0 and os.path.exists(os.path.join(M.EVENT_DIR, "2026-09.md")), "归档已存在：跳过，原文件保留")

print(f"\n结果：{'全部通过' if not failures else str(len(failures)) + ' 项失败'}")
sys.exit(1 if failures else 0)
