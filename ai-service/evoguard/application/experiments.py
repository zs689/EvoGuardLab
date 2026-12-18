"""Shared experiment service for HTTP and job workers."""
import runtime
import sim


def validate_run_payload(body):
    """参数校验集中一处，避免同步与异步两条路径口径漂移。"""
    if not isinstance(body, dict):
        raise ValueError("expected an object")
    at = body.get("agent_type", "order")
    ft = body.get("fault_type", "silent_corruption")
    mode = body.get("mode", "D")
    if at not in sim.AGENT_TYPES or mode not in ("baseline", "A", "B", "C", "D", "R"):
        raise ValueError("agent_type 或 mode 不合法")
    has_chain = bool(body.get("fault_chain"))
    if ft not in sim.FAULT_TYPES and ft != "none" and not has_chain:
        raise ValueError("未知故障类型：%s" % ft)
    if has_chain:
        for f in body["fault_chain"]:
            if not isinstance(f, dict) or f.get("type") not in sim.FAULT_TYPES:
                raise ValueError("fault_chain 里有未知故障类型")


def run_experiment(tenant_id, body, get_store):
    """真正跑一次实验。同步接口与 worker 都调它 —— 不复制第二份实现。"""
    validate_run_payload(body)
    at = body.get("agent_type", "order")
    tid = body.get("task_id", "A1001")
    ft = body.get("fault_type", "silent_corruption")
    mode = body.get("mode", "D")
    store = get_store(tenant_id)
    exp = store.create_experiment("web/%s/%s/%s/%s" % (at, tid, ft, mode),
                                  at, tid, ft, 0, 7, mode)
    if body.get("fault_chain"):
        exp["fault_chain"] = body["fault_chain"]
    runtime.FORCED_SKILL = None
    run = runtime.run_once(store, exp, mode)
    return {
        "run": run,
        "steps": store.list_steps(run["id"]),
        "diagnoses": store.list_diagnoses(run["id"]),
        "recoveries": store.list_recoveries(run["id"]),
    }
