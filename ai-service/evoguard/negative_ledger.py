# -*- coding: utf-8 -*-
"""自进化负证据账本（negatives.jsonl，纯标准库零依赖）。

第一性原理：
  自进化/技能合成循环如果不记录「什么策略在什么任务签名下已被证伪」，
  就会在重复失败路径上白烧 token；反过来，如果盲目根据历史跳过候选，
  又会产生隧道视野（错过新场景下的有效策略）。

因此本模块强制 4 道防隧道视野门禁：
  1. 模式门控：strict / paranoid 模式下**完全忽略**负证据（全量覆盖，绝不跳过）。
  2. 绝不跳过未见组合：只对同一 (task_sig, skill_hash) 积累 >= min_failures 次
     明确负证据的候选给出跳过建议；未见过的一律不跳。
  3. 绝不静默跳过：每次决策返回结构化 reason 与历史失败次数，供调用方明文计数。
  4. 有界存储：单文件超过 max_bytes 自动轮转，防止长期运行撑爆磁盘。
"""
import json
import os
import threading
import time

SCHEMA_VERSION = 1
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_KEEP_BACKUPS = 2
STRICT_MODES = ("strict", "paranoid")

_LOCK = threading.Lock()


def task_signature(skill):
    """构造规范化任务签名：task_type|fault_type|scope。"""
    t = str((skill or {}).get("task_type") or "").strip().lower()
    f = str((skill or {}).get("fault_type") or "").strip().lower()
    s = str((skill or {}).get("scope") or "single").strip().lower()
    return "%s|%s|%s" % (t, f, s)


def _rotate_if_needed(path, max_bytes=DEFAULT_MAX_BYTES, keep=DEFAULT_KEEP_BACKUPS):
    if not path or max_bytes <= 0 or not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) < max_bytes:
            return False
        for i in range(keep, 0, -1):
            src = path if i == 1 else "%s.%d" % (path, i - 1)
            dst = "%s.%d" % (path, i)
            if os.path.isfile(src):
                os.replace(src, dst)
        return True
    except OSError:
        return False


def record_negative(path, *, task_sig, skill_hash, verdict="REJECT",
                    gain_pp=0.0, neg_transfer_rate=0.0,
                    delta_tokens=None, reason="",
                    max_bytes=DEFAULT_MAX_BYTES):
    """追加一条负证据到 negatives.jsonl（线程安全、自动轮转）。"""
    if not path or not task_sig or not skill_hash:
        return None
    row = {
        "schema_version": SCHEMA_VERSION,
        "ts": round(time.time(), 3),
        "task_sig": str(task_sig),
        "skill_hash": str(skill_hash),
        "verdict": str(verdict or "REJECT"),
        "gain_pp": round(float(gain_pp or 0.0), 3),
        "neg_transfer_rate": round(float(neg_transfer_rate or 0.0), 4),
        "delta_tokens": (int(delta_tokens) if delta_tokens is not None else None),
        "reason": str(reason or "")[:240],
    }
    line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    parent = os.path.dirname(os.path.abspath(path))
    with _LOCK:
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        _rotate_if_needed(path, max_bytes=max_bytes)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
    return row


def _iter_rows(path):
    if not path or not os.path.isfile(path):
        return []
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("task_sig") and d.get("skill_hash"):
                    rows.append(d)
    except OSError:
        return []
    return rows


def should_skip(path, *, task_sig, skill_hash, mode="standard", min_failures=2):
    """基于负证据决定是否跳过重复合成/评估。

    返回 {skip, reason, failures, min_failures, mode, last_verdict}。
    """
    m = str(mode or "standard").strip().lower()
    req = max(1, int(min_failures or 2))
    if m in STRICT_MODES:
        return {
            "skip": False,
            "reason": "strict_mode_ignores_ledger",
            "failures": 0,
            "min_failures": req,
            "mode": m,
            "last_verdict": None,
        }
    hits = [
        r for r in _iter_rows(path)
        if r.get("task_sig") == str(task_sig) and r.get("skill_hash") == str(skill_hash)
    ]
    n = len(hits)
    last_v = hits[-1].get("verdict") if hits else None
    if n < req:
        return {
            "skip": False,
            "reason": "unseen_pair" if n == 0 else "insufficient_negative_evidence",
            "failures": n,
            "min_failures": req,
            "mode": m,
            "last_verdict": last_v,
        }
    return {
        "skip": True,
        "reason": "repeated_negative_evidence",
        "failures": n,
        "min_failures": req,
        "mode": m,
        "last_verdict": last_v,
    }


def summary(path):
    """返回账本摘要：总记录数、去重死路组合数、文件体积。"""
    rows = _iter_rows(path)
    pairs = {(r["task_sig"], r["skill_hash"]) for r in rows}
    size = os.path.getsize(path) if (path and os.path.isfile(path)) else 0
    return {
        "path": path,
        "entries": len(rows),
        "unique_dead_ends": len(pairs),
        "bytes": size,
    }
