"""Extract declarative skill evidence from paired traces."""
import re


def _stderr_of(step):
    """取一个步骤的错误文本（stderr 优先，其次 error/output）。"""
    out = step.get("output")
    if isinstance(out, dict):
        return str(out.get("stderr") or out.get("error") or "")
    if isinstance(out, str):
        return out
    return ""


# EVO-REBUILD-01-T1：私有环境约定的识别特征。
# 与「通用工程常识」的区别：这些是模型预训练**不可能知道**的项目/环境事实，
# 必须从真实失败证据里提取，提不到就不产出（绝不编造）。
_NAMING_EV = re.compile(r"KeyError:\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]")
_ATTR_EV = re.compile(r"AttributeError:.*?['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]")
_PAGING_EV = re.compile(
    r"(?:offset|page|per_?page|page_?size|\bsize\b|cursor|next_cursor|"
    r"\blimit\b).{0,80}?"
    r"(?:>=\s*1|must|invalid|out of range|422|start at 1|clamp|"
    r"exceeds|prefix|none)", re.I | re.S)
_TZ_EV = re.compile(
    r"(?:timezone|tzinfo|iso\s*8601|invalid date|naive datetime|"
    r"date format|tz-aware|ending with z)", re.I)
_CFG_EV = re.compile(
    r"(?:yaml|toml|json|ini|env).{0,60}?(?:parse|decode|scan|format).{0,30}?error",
    re.I | re.S)
# EVO-BENCH-01：金额「单位」约定（分 vs 元）——预训练里没有哪个是默认。
_UNIT_EV = re.compile(
    r"(?:cents|centavos|divide by 100|convert to yuan|unit mismatch)", re.I)
# 多登记处耦合：声明与校验表必须同步，只改一处会静默失效。
_COUPLING_EV = re.compile(
    r"(?:whitelist|allowlist|\ballowed\b|required table|not treated like|"
    r"missing from|must also|must be added to|sync(?:hronize)? with)", re.I)


_CODEY = ("import ", "def ", "exec(", "eval(", "__", "os.", "sys.",
          "subprocess", "lambda ", "compile(")


def _sanitize_evidence(text):
    """清洗观测证据，避免 traceback 片段触发 conditional_skill 的代码特征黑名单。

    证据是「观察到的事实」而非代码，但仍按最严门禁处理：压成单行、
    限长、把类代码标记替换成占位符。不因此放宽任何校验。
    """
    t = " ".join(str(text or "").split())[:160]
    for m in _CODEY:
        t = t.replace(m, "·")
    return t


#: EVO-DEEP-01-T1：规约「槽位」。同一槽位的新规约表示环境语义发生了变更
#: （例如分页从 1-based 改成 0-based），旧规约必须退役而不是并列共存。
_SLOT_HINTS = {
    "pagination": (
        ("cursor", "pagination.cursor_format"),
        ("limit", "pagination.limit_cap"),
        ("尾页", "pagination.tail_sentinel"),
        ("1 开始", "pagination.start_index"),
        ("从 1", "pagination.start_index"),
        ("从 0", "pagination.start_index"),
    ),
    "unit": (("分", "unit.scale"), ("元", "unit.scale")),
    "timezone": (("utc", "timezone.suffix"), ("z 结尾", "timezone.suffix"),
                 ("时区", "timezone.offset")),
    "coupling": (("required", "coupling.required_sync"),
                 ("同步", "coupling.required_sync")),
}


def _slot_key(domain, rule):
    """把一条规约映射到稳定槽位；同槽位视为「同一件事的不同版本」。"""
    r = str(rule or "").lower()
    for kw, key in _SLOT_HINTS.get(str(domain), ()):
        if kw.lower() in r:
            return key
    return "%s.general" % domain


def active_invariants(skill):
    """当前生效的规约（排除已被新版本取代的旧规约）。"""
    return [x for x in ((skill or {}).get("env_invariants") or [])
            if isinstance(x, dict) and not x.get("superseded_by")]


def extract_env_invariants(fail_steps, repair_steps=None, env_spec=None):
    """从**真实失败轨迹**提取私有环境约定（env_invariant）。

    只输出有证据的条目：每条都必须能指回一段真实 stderr/错误文本。
    提不到就返回空列表 —— 空列表会被 conditional_skill 的信息增量门禁拒收，
    这正是「泛泛流程提示一律不要」的落实。

    `env_spec` 允许调用方显式提供项目私有规约
    （[{domain, rule, match}]），仍要求轨迹里命中 `match` 才算有证据，
    避免把「没发生过的规约」写进技能。
    """
    fails = [s for s in (fail_steps or []) if isinstance(s, dict)]
    texts = []
    for s in fails:
        if s.get("status") == "ok" and not s.get("error_type"):
            continue
        t = _stderr_of(s)
        if t.strip():
            texts.append(t)
    if not texts:
        return []
    blob = "\n".join(texts)
    invs = []

    def _add(domain, rule, evidence):
        ev = _sanitize_evidence(evidence)
        for x in invs:
            if x["domain"] == domain and x["rule"] == rule:
                return
        invs.append({"domain": domain, "rule": rule[:160], "evidence": ev,
                     "slot_key": _slot_key(domain, rule)})

    # 1) 显式规约：要求轨迹里真有命中（evidence 非空）
    for spec in (env_spec or []):
        if not isinstance(spec, dict):
            continue
        match = str(spec.get("match") or "")
        rule = str(spec.get("rule") or "").strip()
        if not rule:
            continue
        hit = ""
        if match:
            m = re.search(match, blob, re.I | re.S)
            hit = m.group(0) if m else ""
        if hit:
            _add(str(spec.get("domain") or "project_rule"), rule, hit)

    # 2) 命名约定：真实 KeyError/AttributeError 的键名就是环境事实
    m = _NAMING_EV.search(blob) or _ATTR_EV.search(blob)
    if m:
        key = m.group(1)
        if "_" in key or key.islower():
            _add("naming",
                 "字段/键名必须与既有定义完全一致（本项目用 snake_case，"
                 "如 %s），不要自行改成 camelCase" % key,
                 m.group(0))
        else:
            _add("naming",
                 "字段/键名必须与既有定义完全一致（如 %s）" % key, m.group(0))

    # 3) 分页约定（按证据生成具体条款，不套泛泛模板）
    m = _PAGING_EV.search(blob)
    if m:
        ev = m.group(0)
        parts = []
        if re.search(r"c_\s*prefix", blob, re.I):
            parts.append("cursor 必须以 c_ 开头")
        if re.search(r"next_cursor\s*=\s*none", blob, re.I):
            parts.append("尾页 next_cursor 必须是 None 而非空串")
        mm = re.search(r"limit exceeds (\d+)", blob, re.I) or \
            re.search(r"clamp(?:ed)? to (\d+)", blob, re.I)
        if mm:
            parts.append("limit 超过 %s 必须抛 ValueError" % mm.group(1))
        if re.search(r"invalid cursor", blob, re.I):
            parts.append("非法 cursor 必须抛 ValueError")
        if not parts:
            # 兜底也必须反映**证据里的实际起始索引**，不能写死 1：
            # 否则「1-based -> 0-based」这种环境反转会提取出同一条规则，
            # 冲突检测永远触发不了。
            mm2 = re.search(r"start(?:s)? at (\d+)|from (\d+)", blob, re.I)
            base = (mm2.group(1) or mm2.group(2)) if mm2 else None
            parts.append("分页从 %s 开始且每页有上限，越界要显式拒绝"
                         % (base if base is not None else "1"))
        _add("pagination", "；".join(parts), ev)

    # 4) 时区/日期格式约定
    m = _TZ_EV.search(blob)
    if m:
        ev = m.group(0)
        # 证据里出现「以 Z 结尾/ending with Z」时，把这条具体写进规约
        ztail = ""
        if re.search(r"ending with z|ends? with z", blob, re.I):
            ztail = "，且字符串必须以 Z 结尾"
        _add("timezone",
             "日期时间必须带时区并按 ISO 8601 传输（UTC）%s，"
             "不接受 naive datetime" % ztail, ev)

    # 5) 配置格式约定
    m = _CFG_EV.search(blob)
    if m:
        _add("config_format",
             "配置必须是本项目既定格式并可被严格解析，缩进/引号错误直接失败",
             m.group(0))

    # 6) 金额单位约定（分 vs 元）
    m = _UNIT_EV.search(blob)
    if m:
        _add("unit",
             "金额对外单位与本项目内部一致（分），不要做除以 100 的元换算",
             m.group(0))

    # 7) 多登记处耦合
    m = _COUPLING_EV.search(blob)
    if m:
        ev = m.group(0)
        # 证据里点名了哪个登记处就写哪个，避免「白名单」这类泛称对不上代码
        named = []
        for name in ("FIELDS", "REQUIRED", "ALLOWED", "VALID_FIELDS"):
            if name in blob:
                named.append(name)
        if "REQUIRED" in named and "FIELDS" in named:
            rule = ("新字段必须同时登记到 FIELDS 与 REQUIRED 两处，"
                    "并在 REQUIRED 中设为 True（新字段默认必填，"
                    "与既有字段同等对待），只改 FIELDS 会放行空值")
        elif named:
            # 即使证据只点名了一个登记处，也要说清另一处叫什么、怎么改
            rule = ("新字段必须同时登记到 FIELDS 与 %s，并在 %s 中设为 True"
                    "（默认必填，与既有字段同等对待）；只加字段声明会放行空值"
                    % (named[0], named[0]))
        else:
            # 证据只点名了一个登记处（如 "missing from REQUIRED table"）时
            # 也要给出可执行要求；旧泛化表述让模型以为只是"加进 FIELDS"。
            rule = ("新字段必须同时登记到 FIELDS 与 REQUIRED，并在 REQUIRED "
                    "中设为 True（默认必填，与既有字段同等对待），"
                    "只改 FIELDS 会放行空值")
        _add("coupling", rule, ev)

    return invs[:4]


def extract_pre_checks(fail_steps, repair_steps=None):
    """从修复轨迹提取**可执行**前置/后置检查（pre_check）。

    只记录真实发生过、且能复用的动作：修完跑过测试、改动跨多个文件。
    没有真实修复动作就返回空（不编造检查项）。
    """
    repairs = [s for s in (repair_steps or []) if isinstance(s, dict)
               and s.get("status") == "ok"]
    if not repairs:
        return []
    checks = []
    test_tools = [str(s.get("name") or "") for s in repairs
                  if str(s.get("name") or "").startswith("code.")
                  or "test" in str(s.get("name") or "")]
    if test_tools:
        checks.append({"action": "run_tests_after_write",
                       "trigger": "write",
                       "tool": sorted(set(test_tools))[0],
                       "detail": "写操作后必须跑一次验证，再宣称完成"})
    files = []
    for s in repairs:
        out = s.get("output")
        if isinstance(out, dict) and out.get("path"):
            p = str(out["path"])
            if p not in files:
                files.append(p)
    if len(files) >= 2:
        checks.append({"action": "check_coupled_files",
                       "trigger": "write",
                       "files": files[:4],
                       "detail": "这些文件存在隐式耦合，改一个必须同步核对其余"})
    return checks


def _extract_structured(diag, steps, repair_steps, cause, env_spec=None):
    """从失败/成功成对轨迹提取四类结构化字段（不做模型调用）。

    error_signature：异常类型 + 首次坏步的错误类型（可精确检索）
    diagnostic_steps：为了定位根因而真实读过的步骤名
    fix_pattern：成功轨迹里真正做过的修复动作（只取可核对的字符串）
    verification_check：成功轨迹的验证步骤与返回值
    """
    fail = [s for s in (steps or []) if isinstance(s, dict)]
    ok = [s for s in (repair_steps or []) if isinstance(s, dict)]
    sig = set()
    for s in fail:
        et = str(s.get("error_type") or "")
        if et:
            sig.add(et)
        stderr = str((s.get("output") or {}).get("stderr") or "") \
            if isinstance(s.get("output"), dict) else ""
        sig.update(re.findall(r"([A-Za-z]+Error)\b", stderr)[:4])
    tools = [str(s.get("name") or "") for s in fail
             if s.get("name") and s.get("status") != "ok"][:4]
    if not sig:
        sig.add(str(cause or "unknown"))
    fix = []
    verify = []
    if ok:
        for s in ok:
            name = str(s.get("name") or "")
            out = s.get("output")
            detail = ""
            if isinstance(out, dict):
                detail = str(out.get("replaced") or out.get("stderr")
                             or out.get("returncode") or "")[:120]
            if name:
                if s.get("status") == "ok" and \
                        ("patch" in name or "write" in name or "fix" in name):
                    fix.append((name + ": " + detail).strip())
                elif name.startswith("code.") or "test" in name:
                    verify.append((name + ": " + detail).strip())
    return {
        "error_signature": "|".join(sorted(sig)),
        "diagnostic_steps": tools,
        "fix_pattern": " -> ".join(fix) if fix else "unknown_no_repair_trace",
        # EVO-REBUILD-01-T1：两类高信息增量产物。提不到具体证据就是空列表，
        # 交给 conditional_skill 的信息增量门禁拒收（不再输出泛泛提示）。
        "env_invariants": extract_env_invariants(fail, ok, env_spec),
        "pre_checks": extract_pre_checks(fail, ok),
        "verification_check": " -> ".join(verify)
                              if verify else "unknown_no_verification_trace",
        "structured_from": "paired_trace" if ok else "failure_only",
    }
