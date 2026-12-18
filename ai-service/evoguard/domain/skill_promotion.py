"""Skill eligibility, evidence fingerprints and promotion decisions."""
import hashlib

from .serialization import dumps, loads


CANDIDATE, ACTIVE, REJECTED, NEEDS_REVIEW, DISABLED = (
    "candidate", "active", "rejected", "needs_review", "disabled")

# 技能作用域：这条经验是「一个坏点」学来的，还是「两个坏点」学来的。
# 为什么必须分开：技能只按 (agent, fault_type) 建索引，而复合故障的根因是
# 它链路里的**第一个**故障 —— 于是复合学到的两步链会被挂到单故障的键上。
# 实测后果很具体：kb/retrieval_failure 上被放进一条两步链后，
# 单故障 retrieval_failure 的 6 个用例全挂了（本该用一步 fallback_tool）。
# 这不是「负迁移难测」，是键里少了一个维度。
SINGLE, MULTI = "single", "multi"

# 晋升门槛（固定在这里，技能与模型都改不了）
MIN_GAIN_PP = 15.0
MAX_NEG_TRANSFER = 0.05
VALIDATION_PROTOCOL = "paired-v2"
MIN_VALIDATION_TASKS = 3  # 工程证据下限，不是统计安全保证
#: 统计功效只在评估结果里披露（chance_p_value / stat_note），**不是硬门禁**：
#: n=3 全对 p=0.125 与随机猜测不可区分，但把它变成门禁会让已晋升的 7 个
#: 技能全部失效，属验证协议变更，必须单独决策。

# 评估有效期：数据集、prompt、模型或工具后端换过之后，旧一次 gain/neg
# 已经不描述当前候选，不能拿它当今天的晋升证据。
MAX_EVALUATION_AGE_S = 24 * 3600
# 门禁自身的版本：评估明细里的字段布局变了，旧明细就不能再被新门禁读取。
PROMOTION_PROTOCOL = "promotion-gate-v1"
# HARD-03-T1：新晋升协议 v2 —— 最小 8 配对样本 + 单侧 chance p < 0.05。
# v1_legacy 仅供历史库里已 active 的 7 个技能保留，不强行使其失效。
EVAL_PROTOCOL_V2 = "v2"
EVAL_PROTOCOL_V1 = "v1_legacy"
MIN_PAIRED_V2 = 8
MAX_CHANCE_P = 0.05

# 技能「正文」= 决定执行行为的全部字段。status / version / 时间戳刻意排除：
# 晋升本身会改它们，纳入哈希会让同一评估在幂等重放时立刻失效。
CONTENT_FIELDS = ("name", "task_type", "fault_type", "strategy",
                  "required_tools", "safety", "scope", "decision_params",
                  "error_signature", "diagnostic_steps", "fix_pattern",
                  "verification_check")

PROMOTION_ERRORS = {
    "NO_EVALUATION": "该技能没有任何评估记录，必须先跑 paired-v2 独立验证",
    "EVALUATION_NOT_FOUND": "指定的评估记录不存在",
    "EVALUATION_SKILL_MISMATCH": "评估记录属于另一条技能",
    "EVALUATION_PROTOCOL_MISMATCH": "评估协议与当前门槛不一致，历史 NULL 协议不得冒充新版",
    "EVALUATION_DETAILS_MISSING": "评估记录缺少 paired-v2 明细，无法核对配对与样本",
    "EVALUATION_VERDICT": "评估判决不是 PROMOTE",
    "EVALUATION_EXPIRED": "评估已过期，需在当前数据集 / 模型 / 工具后端下重跑",
    "EVALUATION_ALREADY_CONSUMED": "该评估已用于另一次晋升，且当前指针不在那个版本",
    "EVALUATION_PAIR_MISMATCH": "成对明细与评估记录不一致，明细可能被改动",
    "EVALUATION_HASH_MISMATCH": "验证集指纹与成对明细不一致",
    "EVALUATION_SAMPLE_INSUFFICIENT": "独立任务、baseline 成功样本或门槛不满足",
    "CANDIDATE_CONTENT_CHANGED": "评估之后候选技能正文被改动，旧评估失效",
    "SKILL_STATUS_REJECTED": "已拒绝的技能不得晋升",
    "MISSING_VERSION_SNAPSHOT": "当前版本缺不可变快照，不能追加新版本",
    "SKILL_NOT_FOUND": "技能不存在",
}


class PromotionRejected(ValueError):
    """晋升被拒。code 可定位，message 是逐项核对后的可读失败说明。"""

    def __init__(self, code, message=""):
        self.code = code
        super().__init__("[%s] %s" % (code, message or PROMOTION_ERRORS.get(code, code)))


def _task_key(case):
    agent, task = case.get("agent_type"), case.get("task_id")
    if not agent or not task:
        raise ValueError("validation case requires agent_type and task_id")
    return (agent, task)


def _family_key(case):
    # 老数据没有 family_id 时，最多只能证明 task_id 不同。
    return ("family", case["family_id"]) if case.get("family_id") else _task_key(case)


def _case_key(case):
    return dumps({"task": _task_key(case), "fault_type": case.get("fault_type"),
                       "fault_chain": case.get("fault_chain") or [],
                       "fault_target": case.get("fault_target", 0),
                       "seed": case.get("seed", 7)})


def _canon(value):
    """把「内存对象」和「落库后的 JSON 字符串」归一到同一种结构。

    evaluate 收到的是 dict/list，promote 从 DB 读回的是字符串；不归一，
    同一个候选在验证时和晋升时会算出两个哈希，门禁永远误报正文改动。
    只解析看起来像 JSON 容器的字符串，避免把普通策略名 "123" 变成数字。
    """
    if isinstance(value, str):
        if value.strip()[:1] in ("[", "{", '"'):
            value = loads(value, value)
        else:
            return value
    if isinstance(value, (list, tuple)):
        return [_canon(x) for x in value]
    if isinstance(value, dict):
        return {str(k): _canon(value[k]) for k in sorted(value)}
    return value


def content_hash(skill):
    """技能正文指纹。内存候选与 DB 行必须算出同一个值。"""
    body = {}
    for key in CONTENT_FIELDS:
        v = skill.get(key)
        if key == "scope":
            v = v or SINGLE
        body[key] = _canon(v)
    return hashlib.sha256(dumps(body).encode("utf-8")).hexdigest()


def _validation_cases(target_cases, guard_cases, training_cases):
    return {"target": [_case_key(c) for c in target_cases],
            "guard": [_case_key(c) for c in guard_cases],
            "training": sorted(_case_key(c) for c in training_cases)}


def validation_hash(validation_cases):
    return hashlib.sha256(dumps(validation_cases).encode("utf-8")).hexdigest()


def _close(a, b):
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def _audit_promotion(row, ev, now_s, versions):
    """逐项核对晋升前提，返回可定位、可打印的结构化结果。

    不信任评估记录里的汇总数字：独立任务数、负迁移率、增益全部从 pairs
    重算再与记录比对。只把 verdict 列改成 PROMOTE 是放不了行的。
    """
    checks, failed = [], []

    def add(code, name, ok, expected, actual):
        ok = bool(ok)
        checks.append({"code": code, "name": name, "ok": ok,
                       "expected": str(expected), "actual": str(actual)})
        if not ok:
            failed.append(code)

    details = loads(ev.get("details"), None)
    details = details if isinstance(details, dict) else None
    d = details or {}
    pairs = d.get("pairs") or []
    vc = d.get("validation_cases") or {}
    t_pairs = [p for p in pairs if p.get("group") == "target"]
    g_pairs = [p for p in pairs if p.get("group") == "guard"]

    # 同一评估 + 同一指针 + 已启用 = 重放请求，不是新一次晋升。
    replay = (bool(ev.get("consumed_by"))
              and str(ev["consumed_by"]) == str(row["version"])
              and row["status"] == ACTIVE)

    add("EVALUATION_SKILL_MISMATCH", "skill_id 归属",
        ev.get("skill_id") == row["id"], row["id"], ev.get("skill_id"))
    add("EVALUATION_PROTOCOL_MISMATCH", "评估协议",
        ev.get("protocol_version") == VALIDATION_PROTOCOL
        and d.get("protocol_version") == VALIDATION_PROTOCOL
        and d.get("promotion_protocol") == PROMOTION_PROTOCOL,
        "%s / %s" % (VALIDATION_PROTOCOL, PROMOTION_PROTOCOL),
        "%s / %s" % (ev.get("protocol_version"), d.get("promotion_protocol")))
    add("EVALUATION_DETAILS_MISSING", "paired-v2 明细",
        bool(details) and bool(pairs), "非空 details.pairs",
        "%d 对" % len(pairs) if details else "无明细（历史记录）")
    add("EVALUATION_VERDICT", "评估判决",
        ev.get("verdict") == "PROMOTE" and d.get("verdict") == "PROMOTE",
        "PROMOTE", ev.get("verdict"))

    age = now_s - float(ev.get("created_at") or 0)
    expiry_ok = 0 <= age <= MAX_EVALUATION_AGE_S
    add("EVALUATION_EXPIRED", "评估有效期", expiry_ok or replay,
        "0 ~ %d 秒" % MAX_EVALUATION_AGE_S,
        "%.0f 秒%s" % (age, "（幂等重放）" if replay else ""))

    cur_ver = int(row["version"])
    add("SKILL_STATUS_REJECTED", "旧版本状态", row["status"] != REJECTED,
        "非 rejected", row["status"])
    add("MISSING_VERSION_SNAPSHOT", "当前版本不可变快照",
        cur_ver in versions, "v%d 快照存在" % cur_ver, sorted(versions))
    if not replay:
        add("EVALUATION_ALREADY_CONSUMED", "评估未被其他版本消费",
            not ev.get("consumed_by"), "未消费", ev.get("consumed_by") or "未消费")

    now_ch = content_hash(row)
    recorded_ch = d.get("candidate_hash")
    add("CANDIDATE_CONTENT_CHANGED", "候选正文指纹",
        recorded_ch is not None and recorded_ch == now_ch
        and ev.get("candidate_hash") == now_ch,
        now_ch, recorded_ch)

    recorded_vh = d.get("validation_hash")
    try:
        vh_ok = (isinstance(vc, dict) and bool(vc) and recorded_vh is not None
                 and validation_hash(vc) == recorded_vh
                 and ev.get("validation_hash") == recorded_vh)
    except (TypeError, ValueError):
        vh_ok = False
    add("EVALUATION_HASH_MISMATCH", "验证集指纹", vh_ok,
        recorded_vh, validation_hash(vc) if isinstance(vc, dict) else "非字典")

    measured = {}
    try:
        if not isinstance(vc, dict):
            raise TypeError("validation_cases 不是字典")
        rebuilt_t = [_case_key(p["case"]) for p in t_pairs]
        rebuilt_g = [_case_key(p["case"]) for p in g_pairs]
        pair_intact = (rebuilt_t == vc.get("target") and rebuilt_g == vc.get("guard")
                       and len(t_pairs) == d.get("target_n")
                       and len(g_pairs) == d.get("guard_n")
                       and all(isinstance(p.get("baseline_success"), bool)
                               and isinstance(p.get("candidate_success"), bool)
                               for p in pairs))
        target_tasks = len({_family_key(p["case"]) for p in t_pairs})
        guard_tasks = len({_family_key(p["case"]) for p in g_pairs})
        ok_guard_tasks = len({_family_key(p["case"]) for p in g_pairs
                              if p["baseline_success"]})
        g_before = sum(1 for p in g_pairs if p["baseline_success"])
        regressed = sum(1 for p in g_pairs
                        if p["baseline_success"] and not p["candidate_success"])
        neg = regressed / g_before if g_before else None
        t_n = len(t_pairs)
        b_rate = sum(1 for p in t_pairs if p["baseline_success"]) / t_n if t_n else None
        a_rate = sum(1 for p in t_pairs if p["candidate_success"]) / t_n if t_n else None
        gain_pp = (a_rate - b_rate) * 100 if t_n else None
        th = d.get("thresholds") or {}
        sample_ok = bool(
            pair_intact and d.get("training_overlap_checked")
            and target_tasks >= MIN_VALIDATION_TASKS
            and guard_tasks >= MIN_VALIDATION_TASKS
            and ok_guard_tasks >= MIN_VALIDATION_TASKS
            and d.get("target_tasks") == target_tasks
            and d.get("guard_tasks") == guard_tasks
            and d.get("guard_baseline_success_tasks") == ok_guard_tasks
            and _close(d.get("neg_transfer_rate"), ev.get("neg_transfer_rate"))
            and _close(d.get("gain_pp"), ev.get("gain_pp"))
            # 重算值与记录值必须一致：改了某一对的成功状态却不动汇总列，
            # 也必须被拦下，不能只靠 details 与 SQL 列互相印证。
            and _close(d.get("neg_transfer_rate"), neg)
            and _close(d.get("gain_pp"), gain_pp)
            and d.get("guard_baseline_success") == g_before
            and d.get("guard_regressions") == regressed
            and neg is not None and neg <= MAX_NEG_TRANSFER
            and gain_pp is not None and gain_pp >= MIN_GAIN_PP
            and th.get("min_gain_pp") == MIN_GAIN_PP
            and th.get("max_neg_transfer") == MAX_NEG_TRANSFER
            and th.get("min_validation_tasks") == MIN_VALIDATION_TASKS)
        measured = {"target_tasks": target_tasks, "guard_tasks": guard_tasks,
                    "guard_baseline_success_tasks": ok_guard_tasks,
                    "neg_transfer_rate": neg, "gain_pp": gain_pp,
                    "pairs_intact": bool(pair_intact)}
    except (KeyError, TypeError, ValueError, AttributeError):
        pair_intact, sample_ok = False, False

    add("EVALUATION_PAIR_MISMATCH", "成对明细自洽", pair_intact,
        "target/guard 题目、数量与两侧布尔结果和记录一致",
        "%d target + %d guard" % (len(t_pairs), len(g_pairs)))
    add("EVALUATION_SAMPLE_INSUFFICIENT", "样本充分性与门槛", sample_ok,
        "target/guard/成功 guard 各 ≥ %d 独立任务，neg ≤ %s，gain ≥ %spp，"
        "训练验证重叠已检查"
        % (MIN_VALIDATION_TASKS, MAX_NEG_TRANSFER, MIN_GAIN_PP),
        measured or "无法从成对明细重算")

    return {"ok": not failed, "code": failed[0] if failed else None,
            "failed_codes": failed,
            "idempotent": bool(replay and not failed), "version": cur_ver,
            "skill_id": row["id"], "evaluation_id": ev.get("id"),
            "candidate_hash": now_ch, "validation_hash": recorded_vh,
            "evaluation_age_s": age, "measured": measured, "checks": checks}


def promotion_failure_text(audit):
    """把逐项核对写成能直接贴进报告 / 终端的失败说明。"""
    code = audit.get("code") or "UNKNOWN"
    lines = ["晋升被拒绝：%s" % PROMOTION_ERRORS.get(code, ""),
             "诊断码 %s ｜ 技能 %s ｜ 评估 %s ｜ 当前 v%s"
             % (code, audit.get("skill_id"), audit.get("evaluation_id"),
                audit.get("version")),
             "逐项核对："]
    for c in audit.get("checks") or []:
        lines.append("  %s %-20s 期望 %s ｜ 实际 %s"
                     % ("通过" if c["ok"] else "失败", c["name"],
                        c["expected"], c["actual"]))
    if audit.get("detail"):
        lines.append("  补充：%s" % audit["detail"])
    codes = audit.get("failed_codes") or []
    if len(codes) > 1:
        lines.append("  全部失败项：%s" % "、".join(codes))
    lines.append("处理建议：确认候选正文、验证集与训练/验证划分未改动，"
                 "重新运行 paired-v2 验证后再晋升；不要手工改 verdict 放行。")
    return "\n".join(lines)


def chance_p(hits, n, p0=0.5):
    """二项单侧检验：n 题里命中 hits 次，纯凭运气的概率（H0: p=p0）。

    必须暴露它：MIN_VALIDATION_TASKS=3 时「3/3 全对」的 p 值是 0.125，远未
    达 0.05 —— 当前 PROMOTE 判定没有统计意义，7 个 active 与「随机猜对 3 题」
    无法区分。这里只做如实披露，不改判定门槛（改门槛会让已晋升技能失效，
    属于协议变更，必须单独决策）。
    """
    try:
        from math import comb
        n = int(n or 0)
        hits = int(round(hits or 0))
        if n <= 0:
            return None
        hits = max(0, min(n, hits))
        return round(sum(comb(n, i) * p0 ** i * (1 - p0) ** (n - i)
                         for i in range(hits, n + 1)), 4)
    except Exception:                                      # noqa: BLE001
        return None
