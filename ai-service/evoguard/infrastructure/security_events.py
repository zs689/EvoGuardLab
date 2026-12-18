"""Security findings and observed effects in the store."""
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS security_events(
  id TEXT PRIMARY KEY, ts REAL, run_id TEXT, where_ TEXT, code TEXT,
  severity TEXT, action TEXT, match TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS idx_sec_run ON security_events(run_id);
CREATE INDEX IF NOT EXISTS idx_sec_code ON security_events(code);
"""

# 执行后果单独一张表：security_events 记「发现了什么」，这里记「真的做了什么」。
# 两者靠 run_id + where 关联，避免把检测建议混进拦截统计。
EFFECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS security_effects(
  id TEXT PRIMARY KEY, ts REAL, run_id TEXT, where_ TEXT, tool TEXT,
  detected INTEGER, decision TEXT, action TEXT,
  attempted INTEGER, executed INTEGER, effect TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS idx_seff_run ON security_effects(run_id);
"""

# ---------------- 记账 ----------------
def ensure_schema(store):
    with store.conn() as c:
        c.executescript(SCHEMA)
        c.executescript(EFFECT_SCHEMA)


def record(store, run_id, where, result):
    """把发现落到 security_events。audit 模式只记录，不改任何行为。"""
    if not result or not result.get("findings"):
        return 0
    ensure_schema(store)
    now = round(time.time(), 3)
    n = 0
    with store.conn() as c:
        for f in result["findings"]:
            c.execute("INSERT INTO security_events(id,ts,run_id,where_,code,severity,"
                      "action,match,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                      ("sec_" + uuid.uuid4().hex[:10], now, run_id, where,
                       f["code"], f["severity"], result.get("action"),
                       f.get("match"), f.get("detail")))
            n += 1
    return n


def record_effect(store, run_id, where, result, tool=None, override=None):
    """在**真实执行点**落一条后果记录，返回写入条数。

    guard 层给的是「建议层面」的契约；调用方必须用 override 改成实际发生了
    什么（例如把 executed=False 改成 True、effect 改成 call_stopped）。
    缺字段时按「没执行、没效果」兜底，绝不默认成拦截成功。
    """
    c = dict(result)
    c.update(override or {})
    defaults = {"detected": False, "decision": "none", "action": "none",
                "attempted": False, "executed": False,
                "effect": "unchanged", "reason": "调用方未说明后果"}
    for k, v in defaults.items():
        c.setdefault(k, v)
    ensure_schema(store)
    with store.conn() as conn:
        conn.execute(
            "INSERT INTO security_effects(id,ts,run_id,where_,tool,detected,"
            "decision,action,attempted,executed,effect,reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("eff_" + uuid.uuid4().hex[:10], round(time.time(), 3), run_id, where, tool,
             1 if c["detected"] else 0, c["decision"], c["action"],
             1 if c["attempted"] else 0, 1 if c["executed"] else 0,
             c["effect"], c["reason"]))
    return 1


def list_effects(store, run_id=None, limit=200):
    """按时间倒序列出执行后果；供报告把检测日志与真实后果逐条对上。"""
    ensure_schema(store)
    sql = "SELECT * FROM security_effects"
    args = ()
    if run_id:
        sql += " WHERE run_id=?"
        args = (run_id,)
    sql += " ORDER BY ts DESC, rowid DESC LIMIT %d" % int(limit)
    with store.conn() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    # 列名 where_ 是 SQL 保留字避让；对外统一暴露 where，和 events 口径一致。
    for r in rows:
        r["where"] = r["where_"]
    return rows


def list_events(store, run_id=None, limit=200):
    ensure_schema(store)
    sql = "SELECT * FROM security_events"
    args = ()
    if run_id:
        sql += " WHERE run_id=?"
        args = (run_id,)
    sql += " ORDER BY ts DESC LIMIT %d" % int(limit)
    with store.conn() as c:
        return [dict(r) for r in c.execute(sql, args)]


def summary(store, run_id=None):
    ensure_schema(store)
    sql = "SELECT code, severity, COUNT(*) n FROM security_events"
    args = ()
    if run_id:
        sql += " WHERE run_id=?"
        args = (run_id,)
    sql += " GROUP BY code, severity ORDER BY n DESC"
    with store.conn() as c:
        return [dict(r) for r in c.execute(sql, args)]
