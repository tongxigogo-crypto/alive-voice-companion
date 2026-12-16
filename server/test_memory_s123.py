"""S1–S3 验收：裁剪前归档 / 上限 3600 / 按价值淘汰。只在临时目录里跑，不碰模拟记忆卡与 forgotten.jsonl。

用法（在 main/xiaozhi-server 下）：.venv/bin/python test_memory_s123.py
"""
import json
import os
import shutil
from datetime import date
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core.utils.memory_obsidian as M  # noqa: E402

tmp = tempfile.mkdtemp(prefix="xfy-mem-test-")
failures = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


def point_to(mod, root):
    mod.VAULT_DIR = root
    mod.ARCHIVE_DIR = os.path.join(root, "99-归档")
    mod.FORGOTTEN_PATH = os.path.join(mod.ARCHIVE_DIR, "forgotten.jsonl")
    mod.MEMORY_CARD_PATH = os.path.join(root, "00-记忆卡.md")


try:
    point_to(M, tmp)
    os.makedirs(M.ARCHIVE_DIR)
    # 旧归档副本：验证只追加、不覆盖
    with open(M.FORGOTTEN_PATH, "w", encoding="utf-8") as fixture:
        fixture.write('{"text":"existing synthetic record"}\n')
    old_lines = open(M.FORGOTTEN_PATH, encoding="utf-8").read().splitlines()

    # —— S2 ——
    check(M.MAX_MACHINE_CHARS == 3600, f"S2 上限为 3600（实际 {M.MAX_MACHINE_CHARS}）")

    # —— S3：五条测试记忆，价值顺序应为 E(仅印象,1) < B(模糊,1) < C(清楚,1) < A(模糊,20) < D(清晰,5)
    items = [
        {"tier": "模糊", "text": "A 被反复提起的模糊事" + "甲" * 60, "last": "2026-10-01", "hits": 20},
        {"tier": "模糊", "text": "B 只提过一次的模糊事" + "乙" * 60, "last": "2026-10-02", "hits": 1},
        {"tier": "清楚", "text": "C 只提过一次的清楚事" + "丙" * 60, "last": "2026-11-01", "hits": 1},
        {"tier": "清晰", "text": "D 最近常提的清晰事" + "丁" * 60, "last": "2026-11-06", "hits": 5},
        {"tier": "仅印象", "text": "E 很久以前的印象" + "戊" * 60, "last": "2026-08-20", "hits": 1},
    ]
    values = {it["text"][0]: round(M._item_value(it), 2) for it in items}
    print("价值：", values)
    expected_order = sorted(values, key=lambda k: values[k])
    check(expected_order == ["E", "B", "C", "A", "D"], f"价值排序 E<B<C<A<D（实际 {expected_order}）")
    M.MAX_MACHINE_CHARS = len(M._render_items(items[:3])) + 5  # 只容得下约 3 条，逼出淘汰
    kept = M.apply_capacity_control([dict(it) for it in items])
    kept_ids = [it["text"][0] for it in kept]
    check(kept_ids == ["A", "C", "D"], f"淘汰 E、B 后保留 A、C、D 且原顺序不变（实际 {kept_ids}）")
    check(len(M._render_items(kept)) <= M.MAX_MACHINE_CHARS, "淘汰后满足上限")

    # —— S1：归档只追加、带 reason、中文可读
    new_lines = open(M.FORGOTTEN_PATH, encoding="utf-8").read().splitlines()
    check(new_lines[:len(old_lines)] == old_lines, f"已有 {len(old_lines)} 条旧归档原样保留")
    added = [json.loads(l) for l in new_lines[len(old_lines):]]
    check([a["text"][0] for a in added] == ["E", "B"], f"新增归档为被淘汰的 E、B（实际 {[a['text'][0] for a in added]}）")
    check(all(a.get("reason") == "trim" and a.get("tier") for a in added), "新增归档带 reason=trim 与 tier")
    check(all("印象" in a["text"] or "模糊" in a["text"] for a in added), "归档中文可读、无乱码")

    # decay 路径补 reason=decay
    before = len(new_lines)
    M.apply_decay_and_archive([{"tier": "仅印象", "text": "F 超期老记忆", "last": "2025-01-01", "hits": 0}])
    last = json.loads(open(M.FORGOTTEN_PATH, encoding="utf-8").read().splitlines()[before])
    check(last.get("reason") == "decay", "自然遗忘归档带 reason=decay")

    # 隔离测试，禁止读取旧用户的事件或记忆卡。
    real_items = [
        dict(text=f"测试事实{i}" + "甲" * 50, tier="清晰", hits=i+1, last=date.today().isoformat())
        for i in range(12)
    ]
    rendered = len(M._render_items(real_items))
    print(f"模拟记忆卡：{len(real_items)} 条，机器维护区 {rendered} 字")
    M.MAX_MACHINE_CHARS = 3600
    after = M.apply_capacity_control([dict(it) for it in real_items])
    check(len(after) == len(real_items), f"改后（上限 3600）：模拟记忆卡 {rendered} 字不再触发裁剪，{len(after)}/{len(real_items)} 条全部保留")

    M.MAX_MACHINE_CHARS = rendered - 100
    lines_before = len(open(M.FORGOTTEN_PATH, encoding="utf-8").read().splitlines())
    new_after = M.apply_capacity_control([dict(it) for it in real_items])
    archived = len(open(M.FORGOTTEN_PATH, encoding="utf-8").read().splitlines()) - lines_before
    check(archived == len(real_items) - len(new_after), "改后被淘汰的条目全部进了归档")
    cap = rendered - 100

    check(len(M._render_items(new_after)) <= cap, "改后裁剪结果满足上限")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n结果：{'全部通过' if not failures else str(len(failures)) + ' 项失败'}")
sys.exit(1 if failures else 0)
