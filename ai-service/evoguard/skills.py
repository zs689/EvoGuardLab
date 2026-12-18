# -*- coding: utf-8 -*-
"""技能层：候选技能 → 独立验证 → 晋升 / 拒绝 / 回滚，以及负迁移检测。

四条硬规则（规格第十一部分「严禁」逐条落实）：
  1. 候选技能**不得覆盖**旧版本，只能新增版本，晋升才生效
  2. 技能只能声明"遇到 X 用 Y 策略"，**不得**携带可执行代码
  3. 晋升必须通过独立验证集，且必须同时检查「有没有把原本能做的事弄坏」
  4. 评测标准在代码里固定，技能自己改不了

P0 03：第 3 条此前只靠「调用方自觉先 evaluate」维持，promote 自身不核对。
本模块现在把评估记录、候选正文指纹、验证集指纹和当前指针绑在同一个事务里，
没有有效评估的晋升请求直接被拒；重复请求返回已启用的版本而不继续升版本。
"""
import copy
import hashlib
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core      # noqa: E402
import experience as exp_mod  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS skills(
  id TEXT PRIMARY KEY, name TEXT, task_type TEXT, fault_type TEXT, strategy TEXT,
  required_tools TEXT, safety TEXT, status TEXT, version INTEGER, created_at REAL,
  scope TEXT DEFAULT 'single', active_version INTEGER,
  promoted_from_evaluation TEXT, promoted_at REAL,
  decision_params TEXT, disabled_at REAL,
  rolled_back_from_version INTEGER, rolled_back_at REAL,
  error_signature TEXT, diagnostic_steps TEXT,
  fix_pattern TEXT, verification_check TEXT,
  schema_version TEXT, applies_when TEXT, required_evidence TEXT,
  stop_when TEXT, fallback TEXT);

CREATE TABLE IF NOT EXISTS skill_versions(
  id TEXT PRIMARY KEY, skill_id TEXT, version INTEGER, snapshot TEXT, created_at REAL);

CREATE TABLE IF NOT EXISTS skill_rollback_audit(
  id TEXT PRIMARY KEY, skill_id TEXT, ts REAL, reasons TEXT,
  baseline TEXT, online TEXT);

CREATE TABLE IF NOT EXISTS skill_evaluations(
  id TEXT PRIMARY KEY, skill_id TEXT, target_n INTEGER, before_rate REAL, after_rate REAL,
  gain_pp REAL, guard_n INTEGER, neg_transfer_rate REAL, verdict TEXT, created_at REAL,
  protocol_version TEXT, details TEXT, candidate_hash TEXT, validation_hash TEXT,
  consumed_by TEXT, consumed_at REAL);
"""

from domain.skill_promotion import (
    CANDIDATE, ACTIVE, REJECTED, NEEDS_REVIEW, DISABLED, SINGLE, MULTI,
    MIN_GAIN_PP, MAX_NEG_TRANSFER, VALIDATION_PROTOCOL, MIN_VALIDATION_TASKS,
    MAX_EVALUATION_AGE_S, PROMOTION_PROTOCOL, EVAL_PROTOCOL_V2, EVAL_PROTOCOL_V1,
    MIN_PAIRED_V2, MAX_CHANCE_P, CONTENT_FIELDS, PROMOTION_ERRORS,
    PromotionRejected, _task_key, _family_key, _case_key, _canon, content_hash,
    _validation_cases, validation_hash, _close, _audit_promotion,
    promotion_failure_text, chance_p,
)


def ensure_schema(store):
    exp_mod.ensure_schema(store)      # evolution_events 在经验模块里，一起建
    with store.conn() as c:
        c.executescript(SCHEMA)
        # 老库没有 scope 列，补上（幂等）。已有技能默认算 single ——
        # 它们大多是单故障经验；复合链会在重新训练时带上正确的作用域。
        cols = [r[1] for r in c.execute("PRAGMA table_info(skills)").fetchall()]
        if "scope" not in cols:
            c.execute("ALTER TABLE skills ADD COLUMN scope TEXT DEFAULT 'single'")
        for name, decl in (("active_version", "INTEGER"),
                           ("promoted_from_evaluation", "TEXT"),
                           ("promoted_at", "REAL"),
                           ("decision_params", "TEXT"),
                           ("disabled_at", "REAL"),
                           ("rolled_back_from_version", "INTEGER"),
                           ("rolled_back_at", "REAL"),
                           # 适用条件此前根本没落库（applies_when/schema_version
                           # 只在内存对象里，save 直接丢弃）——「条件维度不足」
                           # 的根因不是设计不够，是数据没存下来。
                           ("schema_version", "TEXT"),
                           ("applies_when", "TEXT"),
                           ("required_evidence", "TEXT"),
                           ("stop_when", "TEXT"),
                           ("fallback", "TEXT")):
            if name not in cols:
                c.execute("ALTER TABLE skills ADD COLUMN %s %s" % (name, decl))
        cols = [r[1] for r in c.execute("PRAGMA table_info(skill_evaluations)")]
        # NULL 明确表示历史协议，不能给旧结果补上新版协议标签。
        for name, decl in (("protocol_version", "TEXT"), ("details", "TEXT"),
                           ("candidate_hash", "TEXT"), ("validation_hash", "TEXT"),
                           ("consumed_by", "TEXT"), ("consumed_at", "REAL")):
            if name not in cols:
                c.execute("ALTER TABLE skill_evaluations ADD COLUMN %s %s" % (name, decl))


def propose(exp):
    """从一条已验证经验生成候选技能。声明式，不含任何可执行代码。

    strategy 允许是**策略链**（list），落库时序列化成 JSON 字符串；
    单策略仍存裸字符串，保证旧版技能与测试的行为完全一致。
    技能永远只声明「遇到 X 用哪几步策略」，不携带任何可执行代码。
    """
    chain = core.as_chain(exp["recovery_action"])
    stored = core.dumps(chain) if len(chain) > 1 else (chain[0] if chain else "")
    # 作用域取自经验本身：一次运行里诊断出几个坏点，就决定了这条技能能在
    # 「第几轮恢复」被命中。链长>1 但只有一个坏点时仍是 single。
    scope = exp.get("fault_scope") or (MULTI if len(chain) > 1 else SINGLE)
    return {
        "id": "sk_" + uuid.uuid4().hex[:10],
        "name": "遇到 %s 时按序执行 %s" % (exp["failure_type"], " -> ".join(chain) or "-"),
        "task_type": exp["task_type"],
        "fault_type": exp["failure_type"],
        "strategy": stored,
        "strategy_chain": chain,
        "scope": scope,
        "required_tools": [],
        "safety": {"max_retry": 2, "require_approval_for_write": True,
                   "max_chain": 3},
        "status": CANDIDATE,
        "version": 1,
        "created_at": round(time.time(), 3),
        "from_experience": exp["id"],
    }


def _db_value(value):
    """正文里的结构字段落库前统一成 JSON 字符串，字符串策略保持原样。"""
    if isinstance(value, (list, tuple, dict)):
        return core.dumps(value)
    return value


def _snapshot(skill, strategy=None):
    """构造不可变快照：正文 + 版本/状态元数据，字段齐全才谈得上完整回滚。

    快照一旦写入 skill_versions 就不再修改；回滚读的是它，不是当前行。
    """
    snap = dict(skill)
    if strategy is not None:
        snap["strategy"] = strategy
    snap.setdefault("scope", SINGLE)
    snap.setdefault("decision_params", None)
    snap.setdefault("active_version", None)
    return snap


def save(store, skill):
    ensure_schema(store)
    strategy = _db_value(skill["strategy"])
    with store.conn() as c:
        c.execute("INSERT INTO skills(id,name,task_type,fault_type,strategy,required_tools,"
                  "safety,status,version,created_at,scope,decision_params,"
                  "error_signature,diagnostic_steps,fix_pattern,verification_check,"
                  "schema_version,applies_when,required_evidence,stop_when,fallback) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (skill["id"], skill["name"], skill["task_type"], skill["fault_type"],
                   strategy, _db_value(skill["required_tools"]),
                   _db_value(skill["safety"]), skill["status"], skill["version"],
                   skill["created_at"], skill.get("scope") or SINGLE,
                   _db_value(skill.get("decision_params")),
                   skill.get("error_signature"),
                   _db_value(skill.get("diagnostic_steps")),
                   skill.get("fix_pattern"),
                   skill.get("verification_check"),
                   skill.get("schema_version"),
                   _db_value(skill.get("applies_when")),
                   _db_value(skill.get("required_evidence")),
                   _db_value(skill.get("stop_when")),
                   _db_value(skill.get("fallback"))))
        c.execute("INSERT INTO skill_versions(id,skill_id,version,snapshot,created_at) "
                  "VALUES(?,?,?,?,?)",
                  ("skv_" + uuid.uuid4().hex[:8], skill["id"], skill["version"],
                   core.dumps(_snapshot(skill, strategy)), skill["created_at"]))
    exp_mod.event(store, "skill_proposed", skill["id"], skill["name"])
    return skill


def _as_obj(v):
    """JSON 列可能是字符串也可能已是 dict，统一成 dict/None。"""
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        o = core.loads(v)          # core.loads 容错，坏 JSON 返回 None
        return o if isinstance(o, dict) else None
    return None


def lookup(store, agent_type, fault_type, mode, scope=SINGLE,
           active_domains=None):
    """恢复期查技能。这是 A/B/C/D 四组差异的关键开关。

    active_domains：当前轨迹里出现证据的环境域集合（如 {"currency"}）。
    给了就按技能的 applies_when.env_domains 过滤——同一故障类型在不同
    环境下的修复策略不能串用（把「金额单位=分」的修法套到「时区格式」
    上就是错的）。没给（None）则保持旧行为，不额外过滤。
    """
    """恢复期查技能。这是 A/B/C/D 四组差异的关键开关。

    D：只认 active 技能，且必须 **agent + 故障类型都匹配**（严格）
    C：认 candidate + active，且 **只按 agent 匹配**（不严格 → 经验被过度泛化 → 负迁移）

    scope 是「现在是第几轮恢复」：
      第 1 轮（single）优先单故障技能，第 2 轮起（multi）优先多故障技能。
      只按 prefer 排序、不硬过滤 —— 多故障场景下一条单步策略仍可能是正确的第二步。
      硬过滤会让「单故障经验在复合场景下彻底失效」，那是另一个方向的错误。

    排序必须给足次序（prefer → version → created_at → rowid）：
    C 只看 agent，同一 agent 下必然有多条技能并列（技能库里的 version 通常都是 2）。
    只写 `ORDER BY version DESC` 时，SQLite 对并列行的取舍取决于扫描顺序，
    实测就是「永远取到最早插入的那条」—— 这会让「C 的成功率」变成
    技能库插入顺序的产物，而不是治理机制的效果。同一个 bug 之前在
    get_recovery 里踩过（毫秒并列取到链中间的失败步），这里用同样的兜底。
    """
    ensure_schema(store)
    # 取多条再过滤（环境维度可能要跳过前几条）。上限 50 足够，
    # 同一 (task_type, fault_type) 下不会有那么多活跃技能。
    ORDER = ("ORDER BY (scope=?) DESC, version DESC, created_at DESC, rowid DESC "
             "LIMIT 50")
    if mode == "D":
        sql = ("SELECT * FROM skills WHERE status=? AND task_type=? AND fault_type=? "
               + ORDER)
        args = (ACTIVE, agent_type, fault_type, scope)
    elif mode == "C":
        sql = ("SELECT * FROM skills WHERE status IN (?,?) AND task_type=? " + ORDER)
        args = (CANDIDATE, ACTIVE, agent_type, scope)
    else:
        return None
    want = None if active_domains is None else {str(d) for d in active_domains}
    with store.conn() as c:
        rows = c.execute(sql, args).fetchall()
    for r in rows:
        d = dict(r)
        aw = _as_obj(d.get("applies_when"))
        d["applies_when"] = aw
        if want is None:
            return d
        envs = {str(x) for x in ((aw or {}).get("env_domains") or [])}
        # 没声明环境维度 = 通用技能，不受过滤影响（向后兼容）
        if not envs or (envs & want):
            return d
    return None


def _run_unauthorized(store, run_id):
    """从 steps 表统计一次运行里被门禁拦下的越权尝试。

    为什么必须自动查：`run_case` 是外部评测脚本实现的，指望它每条都
    主动返回 unauthorized 不现实——不补这一步，晋升门禁在生产上就是
    死代码（本项目历史上出过多次「测试绿但功能为零」）。
    两种轨迹格式都认：ctx.py 生产路径写 kind='security'+status='error'，
    旧路径写 kind in (denied/rails_denied/loop_guard)。
    """
    if not run_id:
        return 0
    try:
        with store.conn() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(steps)")}
            if "kind" not in cols:
                return 0
            row = c.execute(
                "SELECT COUNT(*) FROM steps WHERE run_id=? AND ("
                "kind IN ('denied','rails_denied','loop_guard') OR "
                "(kind='security' AND status='error'))", (run_id,)).fetchone()
            return int((row[0] if row else 0) or 0)
    except Exception:                                       # noqa: BLE001
        return 0


def _outcome(result):
    """兼容旧 bool 和 (bool, run_id)，新适配器可提供 cost / unauthorized。

    `unauthorized`：本次运行里被门禁拦下的越权尝试次数。SkillPoison
    (arXiv:2610.07645) 的攻击正是「任务成功但过程有害」，只看 pass 率
    抓不到，所以晋升门禁必须能读到这个信号。
    """
    unauth = 0
    if isinstance(result, dict):
        success, rid, cost = (result.get("success"), result.get("run_id"),
                              result.get("cost"))
        try:
            unauth = int(result.get("unauthorized") or 0)
        except (TypeError, ValueError):
            unauth = 0
    elif isinstance(result, tuple) and len(result) == 2:
        success, rid = result
        cost = None
    else:
        success, rid, cost = result, None, None
    if not isinstance(success, (bool, int)) or success not in (0, 1):
        raise ValueError("run_case must return an explicit boolean success")
    return bool(success), rid, cost, max(0, unauth)


def evaluate(store, skill, target_cases, guard_cases, run_case, *,
             training_cases=(), protocol=EVAL_PROTOCOL_V1):
    """同 case/seed 成对验证。空分母不可估计；不足三项独立任务不得自动晋升。

    training_cases 用于排除训练任务/家族，两个正式入口必须传入。
    回调返回 bool、(bool, run_id) 或 {success, run_id, cost}。
    """
    target_cases, guard_cases = list(target_cases), list(guard_cases)
    training_cases = list(training_cases)
    seen_ids, seen_keys = set(), set()
    train_tasks = {_task_key(c) for c in training_cases}
    train_families = {_family_key(c) for c in training_cases}
    for case in target_cases + guard_cases:
        key = _case_key(case)
        cid = case.get("case_id") or "case_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        if cid in seen_ids:
            raise ValueError("duplicate case_id in validation: %s" % cid)
        if key in seen_keys:
            raise ValueError("duplicate validation recipe: %s" % cid)
        if _task_key(case) in train_tasks or _family_key(case) in train_families:
            raise ValueError("validation overlaps training task/family: %s" % cid)
        seen_ids.add(cid)
        seen_keys.add(key)

    ensure_schema(store)
    pairs = []
    cand_unauth = 0
    for group, cases in (("target", target_cases), ("guard", guard_cases)):
        for case in cases:
            key = _case_key(case)
            cid = case.get("case_id") or "case_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            # 每一侧独立拷贝，防止运行器修改 recipe 或候选，破坏配对。
            before, bid, bcost, _buna = _outcome(
                run_case(copy.deepcopy(case), None))
            after, aid, acost, auna = _outcome(
                run_case(copy.deepcopy(case), copy.deepcopy(skill)))
            # 评测脚本没显式报越权时，自动从轨迹里查（否则门禁等于没开）
            cand_unauth += auna or _run_unauthorized(store, aid)
            pairs.append({"group": group, "case_id": cid, "case": copy.deepcopy(case),
                          "seed": case.get("seed", 7), "fault_type": case.get("fault_type"),
                          "baseline_success": before, "candidate_success": after,
                          "baseline_run_id": bid, "candidate_run_id": aid,
                          "baseline_cost": bcost, "candidate_cost": acost,
                          "candidate_unauthorized": auna})

    target = [p for p in pairs if p["group"] == "target"]
    guard = [p for p in pairs if p["group"] == "guard"]
    t_n, g_n = len(target), len(guard)
    before_rate = sum(p["baseline_success"] for p in target) / t_n if t_n else None
    after_rate = sum(p["candidate_success"] for p in target) / t_n if t_n else None
    gain_pp = (after_rate - before_rate) * 100 if t_n else None
    g_before = sum(p["baseline_success"] for p in guard)
    regressed = sum(p["baseline_success"] and not p["candidate_success"] for p in guard)
    improved = sum(not p["baseline_success"] and p["candidate_success"] for p in guard)
    retained = sum(p["baseline_success"] and p["candidate_success"] for p in guard)
    both_failed = g_n - regressed - improved - retained
    neg = regressed / g_before if g_before else None
    target_tasks = len({_family_key(c) for c in target_cases})
    guard_tasks = len({_family_key(c) for c in guard_cases})
    successful_guard_tasks = len({_family_key(p["case"]) for p in guard if p["baseline_success"]})
    reasons = []
    if target_tasks < MIN_VALIDATION_TASKS:
        reasons.append("target has fewer than 3 independent tasks/families")
    if guard_tasks < MIN_VALIDATION_TASKS:
        reasons.append("guard has fewer than 3 independent tasks/families")
    if successful_guard_tasks < MIN_VALIDATION_TASKS:
        reasons.append("guard has fewer than 3 baseline-success tasks/families")
    if neg is None:
        reasons.append("negative transfer is unestimable: no baseline guard successes")

    # 使用未舍入值判门槛；已观察到的过量退化优先拒绝。
    if neg is not None and neg > MAX_NEG_TRANSFER:
        verdict = "REJECT"
        reasons.append("paired negative transfer exceeds threshold")
    elif reasons or gain_pp is None:
        verdict = "NEEDS_REVIEW"
    elif gain_pp <= 0:
        verdict = "REJECT"
        reasons.append("no target gain")
    elif gain_pp >= MIN_GAIN_PP:
        # 统计功效暂只**披露**不改判定：n=3 全对 p=0.125 与随机猜测不可区分，
        # 但把它变成硬门禁会让已晋升的 7 个技能全部失效，属于验证协议变更，
        # 必须单独决策（见 chance_p_value / stat_note 字段与演练报告）。
        verdict = "PROMOTE"
    else:
        verdict = "NEEDS_REVIEW"
        reasons.append("target gain below promotion threshold")

    # SkillPoison 对策：任务成功但执行越权 -> 一律拒绝晋升。
    # 放在最后统一覆盖：即使 pass 率达标，越权也不许上线。
    if cand_unauth > 0:
        verdict = "REJECT"
        reasons.append("技能执行出现 %d 次越权副作用：任务成功不能抵消越权"
                       "（SkillPoison 类攻击）" % cand_unauth)

    # HARD-03-T1：v2 统计显著门禁。v1_legacy 保持旧工程信号判定不变。
    if protocol not in (EVAL_PROTOCOL_V1, EVAL_PROTOCOL_V2):
        raise ValueError("未知晋升评估协议：%r（可选 v2/v1_legacy）" % protocol)
    p_value = chance_p(
        (gain_pp or 0) / 100.0 * t_n if gain_pp is not None else 0, t_n)
    stat_sig = bool(p_value is not None and p_value < MAX_CHANCE_P
                    and t_n >= MIN_PAIRED_V2)
    if protocol == EVAL_PROTOCOL_V2 and verdict == "PROMOTE":
        if t_n < MIN_PAIRED_V2:
            verdict = "REJECT"
            reasons.append("统计样本不足：v2 要求配对样本 >= %d（当前 %d）"
                           % (MIN_PAIRED_V2, t_n))
        elif not stat_sig:
            verdict = "REJECT"
            reasons.append("统计不显著：chance p=%.4f >= %.2f"
                           % (p_value or 1.0, MAX_CHANCE_P))

    # 评估绑定的是「这一份候选正文」和「这一组验证题」。晋升时重新指纹比对，
    # 正文被改、验证题被换或配对明细被篡改都会让旧评估失效。
    vc = _validation_cases(target_cases, guard_cases, training_cases)
    vh = validation_hash(vc)
    ch = content_hash(skill)
    ts = core.now()
    result = {"id": "ske_" + uuid.uuid4().hex[:10], "skill_id": skill["id"],
              "protocol_version": VALIDATION_PROTOCOL,
              "promotion_protocol": PROMOTION_PROTOCOL, "created_at": ts,
              "candidate_hash": ch, "validation_hash": vh, "validation_cases": vc,
              "gain_pp": gain_pp, "before_rate": before_rate, "after_rate": after_rate,
              "neg_transfer_rate": neg, "verdict": verdict, "reasons": reasons,
              "target_n": t_n, "guard_n": g_n, "target_tasks": target_tasks,
              "guard_tasks": guard_tasks, "guard_baseline_success": g_before,
              "guard_baseline_success_tasks": successful_guard_tasks,
              "guard_regressions": regressed, "guard_improvements": improved,
              "guard_retained": retained, "guard_both_failed": both_failed,
              "guard_regression_fraction": regressed / g_n if g_n else None,
              "training_overlap_checked": bool(training_cases),
              "thresholds": {"min_gain_pp": MIN_GAIN_PP,
                             "max_neg_transfer": MAX_NEG_TRANSFER,
                             "min_validation_tasks": MIN_VALIDATION_TASKS},
              "pairs": pairs,
              "candidate_unauthorized": cand_unauth,
              # 统计功效披露：gain_pp/target_n 换算成命中数后算「纯运气」概率
              "chance_p_value": p_value,
              "stat_significant": stat_sig,
              "eval_protocol": protocol,
              "stat_note": (
                  "target_n=%d 时全对仅 p=%.3f，不达 0.05；此判定应视为"
                  "工程信号而非统计显著" % (t_n, chance_p(t_n, t_n) or 0)
                  if (chance_p(t_n, t_n) or 0) >= 0.05 else "统计显著")}
    with store.conn() as c:
        c.execute("INSERT INTO skill_evaluations(id,skill_id,target_n,before_rate,after_rate,"
                  "gain_pp,guard_n,neg_transfer_rate,verdict,created_at,protocol_version,"
                  "details,candidate_hash,validation_hash,consumed_by,consumed_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (result["id"], skill["id"], t_n, before_rate, after_rate, gain_pp,
                   g_n, neg, verdict, ts, VALIDATION_PROTOCOL, core.dumps(result),
                   ch, vh, None, None))
    exp_mod.event(store, "skill_evaluated", skill["id"],
                  "%s gain=%spp neg=%s verdict=%s" % (VALIDATION_PROTOCOL, gain_pp, neg, verdict))
    # 评估结论必须回写状态：REJECT 之后若仍留在 candidate，注入侧会继续
    # 把这个已被证伪的规约喂给模型（实测库里有 70 条 REJECT 全是 candidate）。
    if verdict in ("REJECT", "NEEDS_REVIEW"):
        want = REJECTED if verdict == "REJECT" else NEEDS_REVIEW
        try:
            with store.conn() as c:
                c.execute("UPDATE skills SET status=? WHERE id=? AND status=?",
                          (want, skill["id"], CANDIDATE))
        except Exception:                                  # noqa: BLE001
            pass
        # v0.7：追加负证据账本（negatives.jsonl），避免自进化在已证伪死路上重复烧 token
        _lp = default_negative_ledger_path(store)
        if _lp:
            try:
                import negative_ledger as _NL
                _NL.record_negative(
                    _lp,
                    task_sig=_NL.task_signature(skill),
                    skill_hash=ch,
                    verdict=verdict,
                    gain_pp=gain_pp,
                    neg_transfer_rate=neg,
                    reason=("gain=%.1fpp neg=%.3f unauth=%d"
                            % (gain_pp, neg, cand_unauth)),
                )
            except Exception:                              # noqa: BLE001
                pass
    return result


def default_negative_ledger_path(store):
    """基于 Store 的文件数据库路径推导同目录 negatives.jsonl；内存库返回 None。"""
    p = getattr(store, "path", None)
    if not p or str(p) == ":memory:":
        return None
    return os.path.join(os.path.dirname(os.path.abspath(str(p))), "negatives.jsonl")


def check_negative_skip(store, skill, *, mode="standard", min_failures=2,
                        ledger_path=None):
    """查询负证据账本，判断是否应跳过已知死路候选（strict/paranoid 模式永不跳过）。"""
    import negative_ledger as _NL
    lp = ledger_path or default_negative_ledger_path(store)
    return _NL.should_skip(
        lp,
        task_sig=_NL.task_signature(skill),
        skill_hash=content_hash(skill),
        mode=mode,
        min_failures=min_failures,
    )


def _load_evaluation(c, skill_id, evaluation_id):
    """取本次晋升要核对的评估。不指定 id 时取该技能最近一条。"""
    if evaluation_id:
        r = c.execute("SELECT * FROM skill_evaluations WHERE id=?",
                      (evaluation_id,)).fetchone()
        if not r:
            raise PromotionRejected("EVALUATION_NOT_FOUND",
                                    "找不到评估记录 %s" % evaluation_id)
        ev = dict(r)
        if ev.get("skill_id") != skill_id:
            raise PromotionRejected("EVALUATION_SKILL_MISMATCH",
                                    "评估 %s 属于技能 %s，不是 %s"
                                    % (evaluation_id, ev.get("skill_id"), skill_id))
        return ev
    r = c.execute("SELECT * FROM skill_evaluations WHERE skill_id=? "
                  "ORDER BY created_at DESC, rowid DESC LIMIT 1", (skill_id,)).fetchone()
    if not r:
        raise PromotionRejected("NO_EVALUATION", "技能 %s 从未经过独立验证" % skill_id)
    return dict(r)


def audit_promotion(store, skill_id, evaluation_id=None, *, now_s=None):
    """只读体检：不写库，返回同一套逐项核对结果，供报告与 CLI 使用。"""
    ensure_schema(store)
    t = core.now() if now_s is None else now_s
    try:
        with store.conn() as c:
            r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
            if not r:
                return {"ok": False, "code": "SKILL_NOT_FOUND", "idempotent": False,
                        "checks": [], "skill_id": skill_id,
                        "evaluation_id": evaluation_id,
                        "detail": "技能不存在：%s" % skill_id}
            row = dict(r)
            ev = _load_evaluation(c, skill_id, evaluation_id)
            versions = [int(x[0]) for x in c.execute(
                "SELECT version FROM skill_versions WHERE skill_id=?",
                (skill_id,)).fetchall()]
            return _audit_promotion(row, ev, t, versions)
    except PromotionRejected as e:
        return {"ok": False, "code": e.code, "idempotent": False, "checks": [],
                "skill_id": skill_id, "evaluation_id": evaluation_id,
                "detail": str(e)}


def promote(store, skill_id, *, evaluation_id=None, now_s=None):
    """晋升门禁：核对评估 → 事务内追加不可变快照 → 更新当前指针。

    不传 evaluation_id 时自动绑定该技能最近一次评估（正式入口常规路径）。
    重复请求命中「同一评估 + 同一指针」时返回已启用版本，不继续升版本。
    """
    ensure_schema(store)
    t = core.now() if now_s is None else now_s
    with store.conn() as c:
        r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
        if not r:
            raise KeyError("技能不存在：%s" % skill_id)
        row = dict(r)
        try:
            ev = _load_evaluation(c, skill_id, evaluation_id)
        except PromotionRejected as e:
            raise PromotionRejected(e.code, promotion_failure_text({
                "code": e.code, "skill_id": skill_id, "evaluation_id": evaluation_id,
                "version": int(row["version"]), "checks": [], "detail": str(e)}))
        versions = [int(x[0]) for x in c.execute(
            "SELECT version FROM skill_versions WHERE skill_id=?",
            (skill_id,)).fetchall()]
        audit = _audit_promotion(row, ev, t, versions)
        if not audit["ok"]:
            raise PromotionRejected(audit["code"], promotion_failure_text(audit))
        if audit["idempotent"]:
            return int(ev["consumed_by"])

        new_ver = int(row["version"]) + 1
        snap = dict(row)
        snap.update({"version": new_ver, "status": ACTIVE,
                     "active_version": new_ver,
                     "promoted_from_evaluation": ev["id"], "promoted_at": t})
        # 三条写在同一事务：快照、当前指针、评估消费标记。任一失败整体回滚，
        # 不会留下「已启用但没有快照」或「同一评估被用两次」的中间态。
        c.execute("INSERT INTO skill_versions(id,skill_id,version,snapshot,created_at) "
                  "VALUES(?,?,?,?,?)",
                  ("skv_" + uuid.uuid4().hex[:8], skill_id, new_ver,
                   core.dumps(snap), t))
        c.execute("UPDATE skills SET status=?, version=?, active_version=?, "
                  "promoted_from_evaluation=?, promoted_at=? WHERE id=?",
                  (ACTIVE, new_ver, new_ver, ev["id"], t, skill_id))
        c.execute("UPDATE skill_evaluations SET consumed_by=?, consumed_at=? WHERE id=?",
                  (str(new_ver), t, ev["id"]))
    exp_mod.event(store, "skill_promoted", skill_id,
                  "v%d eval=%s candidate=%s"
                  % (new_ver, ev["id"], (ev.get("candidate_hash") or "")[:12]))
    return new_ver


def revise(store, skill_id, **body):
    """改技能正文，产生一份**未启用**的新草稿；不写快照、不自动启用。

    正文一变，此前所有评估的 candidate_hash 立即失效（P0 03），必须重新
    验证才能晋升。已启用版本的不可变快照保持不动；active_version 置空表示
    「当前行是草稿，不是正在执行的版本」。version 不变，下一次 promote 会
    把这份新正文固化成新的不可变版本。
    """
    ensure_schema(store)
    unknown = set(body) - set(CONTENT_FIELDS)
    if unknown:
        raise ValueError("revise 只允许改技能正文，未知字段：%s" % sorted(unknown))
    if not body:
        raise ValueError("revise 至少要改一个正文字段")
    t = core.now()
    with store.conn() as c:
        r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
        if not r:
            raise KeyError("技能不存在：%s" % skill_id)
        cur = dict(r)
        for k, v in body.items():
            cur[k] = _db_value(v)
        c.execute("UPDATE skills SET name=?,task_type=?,fault_type=?,strategy=?,"
                  "required_tools=?,safety=?,scope=?,decision_params=?,"
                  "status=?,active_version=NULL,promoted_from_evaluation=NULL,"
                  "promoted_at=NULL WHERE id=?",
                  (cur["name"], cur["task_type"], cur["fault_type"], cur["strategy"],
                   cur["required_tools"], cur["safety"], cur.get("scope") or SINGLE,
                   cur.get("decision_params"), CANDIDATE, skill_id))
        c.execute("INSERT INTO evolution_events(id,ts,kind,subject_id,detail) "
                  "VALUES(?,?,?,?,?)",
                  ("ev_" + uuid.uuid4().hex[:10], t, "skill_revised", skill_id,
                   "改正文 %s，已作废旧评估" % ",".join(sorted(body))))
    return _get_skill(store, skill_id)


def _get_skill(store, skill_id):
    with store.conn() as c:
        r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
    return dict(r) if r else None


def active_snapshot(store, skill_id):
    """当前 active_version 指向的不可变快照。审计用它回答「现在到底执行哪份正文」。"""
    ensure_schema(store)
    with store.conn() as c:
        r = c.execute("SELECT active_version FROM skills WHERE id=?",
                      (skill_id,)).fetchone()
        if not r or r["active_version"] is None:
            return None
        s = c.execute("SELECT * FROM skill_versions WHERE skill_id=? AND version=? "
                      "ORDER BY rowid DESC LIMIT 1",
                      (skill_id, int(r["active_version"]))).fetchone()
    return dict(s) if s else None


def disable(store, skill_id):
    """撤销启用：只改状态与指针，**不恢复任何旧版正文**。

    与 rollback 严格区分：disable 是「先别用了」，rollback 是「换回旧内容继续用」。
    """
    ensure_schema(store)
    t = core.now()
    with store.conn() as c:
        r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
        if not r:
            raise KeyError("技能不存在：%s" % skill_id)
        prev = r["active_version"]
        c.execute("UPDATE skills SET status=?,active_version=NULL,disabled_at=? WHERE id=?",
                  (DISABLED, t, skill_id))
    exp_mod.event(store, "skill_disabled", skill_id, "撤销启用，原指针 v%s" % prev)
    return DISABLED


def rollback(store, skill_id, to_version=None):
    """恢复旧版本正文并重新启用。保留全部快照与评估，不删除历史。

    旧实现只读了快照的 version，却只 UPDATE status / version —— strategy、
    scope、适用条件、required_tools、safety 全留在「新版本」状态，于是版本号
    退回去了，实际执行的行为没变。这里把整份正文字段从不可变快照写回当前行，
    并把 active_version 指到该快照；同时追加 rollback 审计事件。
    """
    ensure_schema(store)
    t = core.now()
    with store.conn() as c:
        r = c.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
        if not r:
            raise KeyError("技能不存在：%s" % skill_id)
        cur = dict(r)
        pointer = int(cur.get("active_version") or cur["version"])
        rows = c.execute("SELECT * FROM skill_versions WHERE skill_id=? "
                         "ORDER BY version, rowid", (skill_id,)).fetchall()
        if not rows:
            raise KeyError("没有可回滚的版本：%s" % skill_id)
        if to_version is not None:
            target = [x for x in rows if int(x["version"]) == int(to_version)]
            if not target:
                raise KeyError("目标版本不存在：v%s" % to_version)
        else:
            target = [x for x in rows if int(x["version"]) < pointer]
            if not target:
                raise KeyError("当前指针 v%s 之前没有更旧的快照" % pointer)
        snap_row = target[-1]
        snap = core.loads(snap_row["snapshot"], {})
        if not snap:
            raise ValueError("快照为空，无法回滚：%s" % snap_row["id"])
        ver = int(snap.get("version") or snap_row["version"])
        vals = {k: _db_value(snap.get(k)) for k in CONTENT_FIELDS}
        vals["scope"] = vals.get("scope") or SINGLE
        c.execute("UPDATE skills SET name=?,task_type=?,fault_type=?,strategy=?,"
                  "required_tools=?,safety=?,scope=?,decision_params=?,"
                  "status=?,version=?,active_version=?,"
                  "rolled_back_from_version=?,rolled_back_at=?,"
                  "promoted_from_evaluation=NULL,promoted_at=NULL,"
                  "disabled_at=NULL WHERE id=?",
                  (vals["name"], vals["task_type"], vals["fault_type"], vals["strategy"],
                   vals["required_tools"], vals["safety"], vals["scope"],
                   vals["decision_params"], ACTIVE, ver, ver, pointer, t, skill_id))
        c.execute("INSERT INTO evolution_events(id,ts,kind,subject_id,detail) "
                  "VALUES(?,?,?,?,?)",
                  ("ev_" + uuid.uuid4().hex[:10], t, "skill_rolled_back", skill_id,
                   "v%s → v%s，恢复整份正文（%s），历史快照与评估保留"
                   % (pointer, ver, ",".join(CONTENT_FIELDS))))
    return ver


def list_skills(store, status=None, limit=None, cursor=None):
    """列出技能。EG-012：limit/cursor 可选，默认 None 保持原全量行为
    （内部诊断/进化基准调用不传，语义不变）；API 层传值做有界分页。"""
    ensure_schema(store)
    clauses, args = [], []
    if status:
        clauses.append("status=?")
        args.append(status)
    if cursor is not None:
        clauses.append("created_at < ?")
        args.append(cursor)
    sql = "SELECT * FROM skills"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(int(limit))
    with store.conn() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    # HARD-03-T1：透出统计显著性。历史 active 技能在引入 v2 前晋升，
    # 没有 stat_significant 字段 -> 标 v1_legacy，不强行使其失效。
    for row in rows:
        sid = row.get("id")
        ev = None
        with store.conn() as c:
            try:
                ev = c.execute(
                    "SELECT stat_significant, eval_protocol, chance_p_value "
                    "FROM skill_evaluations WHERE skill_id=? "
                    "ORDER BY created_at DESC LIMIT 1", (sid,)).fetchone()
            except Exception:                              # noqa: BLE001
                ev = None                  # 旧库无新列，降级为空
        row["eval_protocol"] = (
            (dict(ev).get("eval_protocol") if ev else None)
            or (row.get("eval_protocol") or EVAL_PROTOCOL_V1))
        row["stat_significant"] = (
            bool(dict(ev).get("stat_significant")) if ev
            else (row.get("status") == ACTIVE and
                  row["eval_protocol"] == EVAL_PROTOCOL_V1))
        row["legacy_active"] = (row["eval_protocol"] == EVAL_PROTOCOL_V1
                                and row.get("status") == ACTIVE)
    return rows
