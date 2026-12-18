"""Read published evaluation reports without importing training code."""
import json
import os


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def evaluation_status(metrics_path, checkpoint_path, progress_path, report_paths):
    """真实模型评测的状态判定（EG-019）。

    以前只靠「runs.jsonl 比 metrics.json 新」推断，两个进程同时跑时
    会把进行中的评测当成已完成，前端就会显示上一轮的旧数字。
    现在优先读**显式进度文件**（原子发布）；没有才回退到 mtime 推断，
    并明确标注 `source=mtime_legacy`，不假装那是可信状态。
    """
    n_done = 0
    ck_mtime = 0
    if os.path.exists(checkpoint_path):
        ck_mtime = os.path.getmtime(checkpoint_path)
        with open(checkpoint_path, encoding="utf-8") as f:
            n_done = sum(1 for line in f if line.strip())

    metrics = _read_json(metrics_path, None)
    progress = None
    if os.path.exists(progress_path):
        try:
            with open(progress_path, encoding="utf-8") as f:
                progress = json.load(f)
        except (OSError, ValueError) as exc:
            # 损坏的进度文件不能被当成「没有进度」而回退到 mtime 猜 ——
            # 那等于把不可信状态伪装成可用状态。
            progress = {"__corrupt__": repr(exc)}
    out = {
        "checkpoint_runs": n_done,
        "metrics": None,
        "report": "",
        "analysis": "",
        "attribution": "",
        "stale_metrics_runs": (metrics or {}).get("runs_completed"),
        "run_id": None,
        "progress": None,
        "source": "none",
        "error": "",
    }

    if isinstance(progress, dict) and progress.get("__corrupt__"):
        out["error"] = "progress.json 损坏：%s" % progress["__corrupt__"]
        # 只要文件存在但读不懂，就保持 not ready，不按 mtime 猜
        out.update({"source": "progress_corrupt", "ready": False,
                    "running": False, "status": "unknown"})
        return out

    if isinstance(progress, dict) and progress.get("status"):
        # 显式进度是唯一可信来源：status 不是 completed 就一律 not ready，
        # 不管 metrics.json 有多新。
        status = str(progress.get("status"))
        ready = status == "completed"
        out.update({
            "source": "progress",
            "run_id": progress.get("run_id"),
            "progress": progress,
            "ready": ready,
            "running": status in ("running", "starting", "resuming"),
            "status": status,
            "completed": progress.get("completed"),
            "total": progress.get("total"),
            "protocol": progress.get("protocol"),
            "config_hash": progress.get("config_hash"),
            "library_hash": progress.get("library_hash"),
        })
        if ready and metrics is not None:
            out["metrics"] = metrics
            for k, p in report_paths.items():
                out[k] = _read_text(p, "")
        return out

    if isinstance(progress, dict) and not progress.get("status"):
        out["error"] = "progress.json 存在但缺 status 字段"
        out.update({"source": "progress_corrupt", "ready": False,
                    "running": False, "status": "unknown"})
        return out

    # 回退：旧产物没有显式进度，只能按 mtime 推断，并如实标注来源
    if metrics is not None:
        mt = os.path.getmtime(metrics_path)
        legacy_running = n_done > int(metrics.get("runs_completed") or 0) \
            or ck_mtime > mt
    else:
        legacy_running = n_done > 0
    out.update({
        "source": "mtime_legacy",
        "ready": metrics is not None and not legacy_running,
        "running": legacy_running,
        "status": "unknown",
    })
    if out["ready"]:
        out["metrics"] = metrics
        for k, p in report_paths.items():
            out[k] = _read_text(p, "")
    return out


def _read_text(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return default
