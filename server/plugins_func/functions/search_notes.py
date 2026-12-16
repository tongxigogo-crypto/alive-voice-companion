"""
search_notes: Obsidian 与项目知识库全库检索工具
- 纯本地、无向量 RAG、无 embedding 模型、有界文件读取、3 秒检索预算（合作式检查；grep 独立超时）
- 基于系统 grep 快速过滤候选，结合标题/文件名与词频打分，提取高密度 snippet
"""

import os
import time
import json
import subprocess
from typing import List, Dict, Any, Optional
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action

TAG = __name__
logger = setup_logging()

VAULT_DIR = os.environ.get("NOTES_VAULT_DIR", "").strip()
ROBOT_DIR = os.environ.get("NOTES_PROJECT_DIR", "").strip()

ROBOT_DOC_DIRS = [
    os.path.join(ROBOT_DIR, d)
    for d in ("00-现行基线", "10-交付与验收", "20-调研与审查", "30-硬件资料")
] if ROBOT_DIR else []

AUTHORITY_FILES = [
    os.path.join(ROBOT_DIR, "runtime/xiaozhi-esp32/.agent/PROJECT_STATE.md"),
] if ROBOT_DIR else []
AUTHORITY_BOOST = 6.0
AUTHORITY_ABS = {os.path.abspath(p) for p in AUTHORITY_FILES}

SEARCH_NOTES_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "search_notes",
        "description": "检索知识库与本地项目笔记文档。当老大问起以前的事、以前写过的文档、项目细节时调用此工具。",
        "parameters": {
            "type": "object",
            "properties": {
                "keywords": {
                    "type": "string",
                    "description": "由 LLM 自己拆好的关键词，空格分隔，2–5 个（不要整句）。例如：'TTS 延迟 首包'"
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回几个最相关的片段，默认 3",
                    "default": 3
                }
            },
            "required": ["keywords"]
        }
    }
}


EXCLUDE_DIRS = (".obsidian", ".trash", ".git", "node_modules", "50-小肥鱼")


class SearchDeadlineExceeded(TimeoutError):
    pass


def _check_deadline(deadline):
    if time.perf_counter() >= deadline:
        raise SearchDeadlineExceeded("local notes search exceeded 3-second budget")


def _get_scannable_files(deadline=None) -> List[str]:
    """递归列出所有符合规则的 .md 文件列表（排除隐藏目录、非文档目录、50-小肥鱼记忆层）"""
    files = []
    deadline = deadline if deadline is not None else time.perf_counter() + 3.0
    _check_deadline(deadline)
    # 1. 主知识库
    if VAULT_DIR and os.path.exists(VAULT_DIR):
        for root, dirs, filenames in os.walk(VAULT_DIR):
            _check_deadline(deadline)
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in EXCLUDE_DIRS and not d.startswith("50-小肥鱼")]
            if any(ex in root for ex in ("50-小肥鱼", "/.")):
                continue
            for f in filenames:
                if f.endswith(".md") and not f.startswith("."):
                    files.append(os.path.join(root, f))

    # 2. 机器人项目文档目录
    for doc_dir in ROBOT_DOC_DIRS:
        if os.path.exists(doc_dir):
            for root, dirs, filenames in os.walk(doc_dir):
                _check_deadline(deadline)
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in EXCLUDE_DIRS and not d.startswith("50-小肥鱼")]
                if any(ex in root for ex in ("50-小肥鱼", "/.")):
                    continue
                for f in filenames:
                    if f.endswith(".md") and not f.startswith("."):
                        files.append(os.path.join(root, f))

    # 3. 机器人项目根目录下的 .md
    if ROBOT_DIR and os.path.exists(ROBOT_DIR):
        for f in os.listdir(ROBOT_DIR):
            if f.endswith(".md") and not f.startswith("."):
                files.append(os.path.join(ROBOT_DIR, f))

    # 4. 唯一事实源（在 .agent/ 点目录里，遍历被跳过，这里单独补）
    for f in AUTHORITY_FILES:
        if os.path.isfile(f):
            files.append(f)

    return sorted(list(set(files)))


def execute_search_notes(keywords: str, top_k: int = 3) -> Dict[str, Any]:
    """核心搜索实现"""
    t0 = time.perf_counter()
    deadline = t0 + 3.0

    if not keywords or not isinstance(keywords, str):
        return {"hits": [], "total_files_scanned": 0, "elapsed_ms": 0}

    # 1. 拆分关键词（空格分隔，2–5 个，case-insensitive），自动扩展复合词
    raw_words = [w.strip() for w in keywords.split() if w.strip()]
    if not raw_words:
        return {"hits": [], "total_files_scanned": 0, "elapsed_ms": 0}

    words = []
    for rw in raw_words:
        words.append(rw)
        for sub in ["首包", "延迟", "实测", "实施计划", "TTS", "雷达"]:
            if sub in rw and rw != sub:
                words.append(sub)
    words = list(dict.fromkeys(words))
    words_lower = [w.lower() for w in words]

    # 获取全库所有有效 md 文件
    all_files = _get_scannable_files(deadline)
    total_files_scanned = len(all_files)
    _check_deadline(deadline)

    # 2. 利用系统 grep 快速过滤包含关键词的候选文件（比 Python 逐个遍历轻量快速）
    search_roots = [d for d in ([VAULT_DIR] if VAULT_DIR else []) + ROBOT_DOC_DIRS if os.path.exists(d)]
    search_roots += [f for f in AUTHORITY_FILES if os.path.isfile(f)]
    if not search_roots:
        return {
            "hits": [], "total_files_scanned": total_files_scanned,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }
    cmd = [
        "/usr/bin/grep", "-ril", "-F",
        "--include=*.md",
        "--exclude-dir=.*",
        "--exclude-dir=50-小肥鱼",
    ]
    for w in words:
        cmd.extend(["-e", w])
    cmd.extend(search_roots)

    candidate_set = set()
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=max(0.001, deadline - time.perf_counter()))
        if proc.stdout:
            for line in proc.stdout.splitlines():
                p = line.strip()
                if p.endswith(".md") and os.path.isfile(p):
                    if not any(ex in p for ex in ("50-小肥鱼", "/.obsidian/", "/.trash/", "/.git/")):
                        candidate_set.add(p)
    except subprocess.TimeoutExpired:
        raise SearchDeadlineExceeded("local notes search grep timed out") from None
    except Exception as e:
        logger.error(f"search_notes grep 异常: {e}")

    # 同时补充：文件名直接命中任意关键词的文件（防止内容字少被漏）
    for fpath in all_files:
        _check_deadline(deadline)
        fn_low = os.path.basename(fpath).lower()
        if any(w in fn_low for w in words_lower):
            candidate_set.add(fpath)

    # 3. 对候选文件进行打分
    # 规则：打分 = Σ(每个关键词命中次数) + 标题/文件名命中 × 5
    scored = []
    for fpath in candidate_set:
        _check_deadline(deadline)
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(1024 * 1024)
        except Exception:
            continue

        fname = os.path.basename(fpath).lower()
        lines = content.splitlines()

        # 提取标题（前 15 行找 # 标题 或 frontmatter title）
        title = ""
        for line in lines[:15]:
            ls = line.strip()
            if ls.startswith("#"):
                title = ls.lstrip("#").strip().lower()
                break
            elif ls.startswith("title:"):
                title = ls[6:].strip().lower()
                break

        fn_matches = 0
        title_matches = 0
        content_matches = 0
        words_hit = 0

        content_lower = content.lower()
        word_counts = {}
        for w in words_lower:
            in_fn = fname.count(w)
            in_title = title.count(w) if title else 0
            cnt = content_lower.count(w)
            word_counts[w] = cnt

            if in_fn > 0:
                fn_matches += in_fn
            if in_title > 0:
                title_matches += in_title
            content_matches += cnt

            if in_fn > 0 or in_title > 0 or cnt > 0:
                words_hit += 1

        if words_hit == 0:
            continue

        # 基础分 = Σ(每个关键词命中次数) + 标题/文件名命中 × 5
        base_score = content_matches + ((fn_matches + title_matches) * 5)

        # 组合命中增强：若文件名或标题同时命中了多个独立关键词，加 25 分
        bonus = 0
        if fn_matches >= 2:
            bonus += 25
        if title_matches >= 2:
            bonus += 25

        # 关键词覆盖率加权（多词共现权重指数级增加）
        cov_ratio = words_hit / len(words_lower)
        final_score = (base_score + bonus) * (cov_ratio ** 2.5)

        # 降权非主体文档与事件记录
        if "切片索引" in fname or "产出/" in fpath or "02-事件/" in fpath:
            final_score *= 0.001

        # 唯一事实源加权：状态类问题必须优先命中当前状态，而不是历史日志
        if os.path.abspath(fpath) in AUTHORITY_ABS:
            final_score *= AUTHORITY_BOOST

        scored.append({
            "path": fpath,
            "score": final_score,
            "matches": content_matches + fn_matches + title_matches,
            "content": content,
            "lines": lines,
            "word_counts": word_counts
        })

    # 4. 按分数排序，取 top_k 个文件
    scored.sort(key=lambda x: x["score"], reverse=True)
    top_candidates = scored[:top_k]

    hits = []
    for item in top_candidates:
        fpath = item["path"]
        content = item["content"]
        lines = item["lines"]
        word_counts = item["word_counts"]

        # 查找所有命中行，并记录每行命中的词集合
        hit_indices = []
        for idx, line in enumerate(lines):
            line_lower = line.lower()
            hit_words_in_line = [w for w in words_lower if w in line_lower]
            if hit_words_in_line:
                hit_indices.append((idx, hit_words_in_line))

        if os.path.abspath(fpath) in AUTHORITY_ABS:
            # 唯一事实源固定给首节表格，避免片段挑到下面的历史段落当成现状
            start = 8
            snippet = "\n".join(lines[start : start + 18]).strip()[:700]
            line_no = start + 1
        elif not hit_indices:
            # 仅文件名或标题命中
            snippet = content[:300].strip()
            line_no = 1
        else:
            # 智能选定最佳核心命中行 best_idx：
            # 1. 优先考虑命中最具判别度（全文出现频次较低/特征最强）关键词的行（如 T5, 0.48s）
            # 2. 其次考虑同时出现多个关键词共现的行
            line_scores = []
            import re
            for idx, hit_words_in_line in hit_indices:
                line_str = lines[idx].strip()
                # 关键词稀有度评分
                rarity_score = sum(10.0 / (word_counts.get(w, 1) + 1.0) for w in hit_words_in_line)
                cooccur_bonus = len(hit_words_in_line) * 15.0
                # 若行内包含量化数据指标（数字、秒数、百分比等数据点），在技术/实测问答中权重大幅提升
                num_bonus = 15.0 if re.search(r'\d+(\.\d+)?\s*(s|ms|秒|%|分)?', line_str) else 0.0
                is_header = line_str.startswith("#")
                score_line = rarity_score + cooccur_bonus + num_bonus - (8.0 if is_header and len(hit_indices) > 1 else 0.0)
                line_scores.append((score_line, idx, hit_words_in_line))

            line_scores.sort(key=lambda x: x[0], reverse=True)
            best_idx = line_scores[0][1]
            line_no = best_idx + 1

            # 要点 3 & 4：每个文件取命中密度最高的一段（±200 字）
            # 原文里如果命中行超过 3 条，只取前 3 条拼成 snippet
            if len(hit_indices) > 3:
                # 选取打分最高的 3 个最具特征的命中行
                top3_indices = [idx for _, idx, _ in line_scores[:3]]
                snippet_lines = [lines[idx].strip() for idx in sorted(top3_indices)]
                snippet = "\n".join(snippet_lines)
                if len(snippet) > 400:
                    snippet = snippet[:400] + "..."
            else:
                char_pos = 0
                for i in range(best_idx):
                    char_pos += len(lines[i]) + 1
                char_pos += len(lines[best_idx]) // 2

                start_char = max(0, char_pos - 200)
                end_char = min(len(content), char_pos + 200)
                snippet = content[start_char:end_char].strip()

        # 转换相对路径
        if fpath.startswith(ROBOT_DIR):
            rel_file = os.path.relpath(fpath, ROBOT_DIR)
        elif fpath.startswith(VAULT_DIR):
            rel_file = os.path.relpath(fpath, VAULT_DIR)
        else:
            rel_file = os.path.basename(fpath)

        hits.append({
            "file": rel_file,
            "line": line_no,
            "snippet": snippet,
            "matches": item["matches"]
        })

    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    return {
        "hits": hits,
        "total_files_scanned": total_files_scanned,
        "elapsed_ms": elapsed_ms
    }


@register_function("search_notes", SEARCH_NOTES_FUNCTION_DESC, ToolType.WAIT)
def search_notes(keywords: str = "", top_k: int = 3) -> ActionResponse:
    """注册进统一工具链的插件函数"""
    try:
        res = execute_search_notes(keywords=keywords, top_k=top_k)
        json_str = json.dumps(res, ensure_ascii=False)
        return ActionResponse(action=Action.REQLLM, result=json_str)
    except (SearchDeadlineExceeded, subprocess.TimeoutExpired):
        logger.warning("search_notes exceeded its local search budget")
        return ActionResponse(
            action=Action.ERROR,
            response="本地笔记检索超时，这次没有查到结果，请稍后重试。",
            result=json.dumps({"hits": [], "error": "local_search_timeout"}),
        )
    except Exception as e:
        logger.error(f"search_notes 执行失败: {type(e).__name__}")
        return ActionResponse(
            action=Action.ERROR,
            response="本地笔记检索失败，这次没有查到结果，请稍后重试。",
            result=json.dumps({"hits": [], "error": "local_search_failed"}),
        )
