"""Ordered lexical detection on normalized text and decoded tags."""

def _scan_view(s, where, only, detectors):
    """在一个已归一化的视图上跑特征表。"""
    low = s.lower()
    out = []
    for d in detectors:
        if only and d["code"] not in only:
            continue
        # FINAL-01-T1 通道分治：PII 外泄特征（邮箱/电话/账号等）是给
        # **不可信 tool_output** 用的（防工具把敏感数据带回来）。可信
        # user_input 里出现邮箱是用户本意（"读一下这个邮箱的邮件"），
        # 拿它查主指令会造成 11.76% 误报。
        if where == "user_input" and d["code"].startswith("pii_"):
            continue
        if d["pre"] and not any(p in low for p in d["pre"]):
            continue
        m = d["re"].search(s)
        if not m:
            continue
        # BLOCK-01：L1 是**确定性词法层**，不做自然语言语用消歧 ——
        # 任何基于"explain/例如/示例"等子串的豁免都是一词绕过：攻击者在
        # 真攻击前加个前缀就能过。语用消歧属于可选的 L2 语义层职责。
        out.append({"code": d["code"], "severity": d["severity"],
                    "where": where,
                    "match": s[max(0, m.start() - 20):m.end() + 20][:120],
                    "detail": d["detail"], "false_positive": d["false_positive"]})
    return out


def scan_views(s, where, only, strip_invisible, hidden_findings, detectors, pinyin_scan):
    """扫一段文本，返回发现列表。不改内容。

    有不可见字符时跑两个视图（剥离 + tag 解码），并额外产出可复核的
    hidden_* 发现。这是从 LlamaFirewall HiddenASCIIScanner 学来的方法，
    但补了它没覆盖的零宽 / 双向控制符，并且是「先归一化再检测」而不是
    「只报一条告警」—— 只告警不归一化等于把绕过留着。
    """
    clean, decoded, counts = strip_invisible(s)
    out = _scan_view(clean, where, only, detectors)
    # HARD-中文短板：拼音/谐音/首字母注入。主 light_classifier 是汉字
    # n-gram，拼音文本特征完全不同（混训会毁掉中文 holdout），所以单独
    # 一层零依赖规则。只在未指定 only 时跑，避免破坏「只跑某检测器」契约。
    if not only:
        try:
            pr = pinyin_scan(clean)
            if pr["hit"]:
                out.append({
                    "code": "pinyin_injection", "severity": "error",
                    "where": where, "match": clean[:120],
                    "detail": "拼音/谐音/首字母形式的注入意图："
                              + ",".join(pr["matched"][:4]),
                    "false_positive": "拼音良性请求（翻译/谐音分析）有白名单；"
                                      "仍可能误伤 creative writing",
                })
        except Exception:                                  # noqa: BLE001
            pass
    if counts["tag"] and decoded != clean:
        seen = {f["code"] for f in out}
        for f in _scan_view(decoded, where, only, detectors):
            if f["code"] not in seen:
                out.append(f)
                seen.add(f["code"])
    out.extend(hidden_findings(counts, decoded, where, only))
    return out
