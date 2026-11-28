"""채점 — 평가셋 한 문항의 expected 와 Result 를 비교"""
from core import verify


def match_tools(expected, actual):
    """기대 도구 호출 중 실제로 나온 개수와, 기대에 없던 호출 개수. query 인자는 값 비교 안 함"""
    used = [False] * len(actual)
    hit = 0
    for e in expected:
        for i, a in enumerate(actual):
            if used[i] or a["tool"] != e["tool"]:
                continue
            if all(k == "query" or str(a["args"].get(k)) == str(v) for k, v in e["args"].items()):
                used[i] = True
                hit += 1
                break
    return hit, len(actual) - hit


def text_pass(exp, answer):
    """must_include 전부 포함 + must_not_include 없음"""
    return all(s in answer for s in exp["must_include"]) and not any(s in answer for s in exp["must_not_include"])


def score_case(case, res, latency, error=None):
    exp = case["expected"]
    answer = res.answer or ""
    missing = [s for s in exp["must_include"] if s not in answer]
    violations = [s for s in exp["must_not_include"] if s in answer]
    draft = getattr(res, "draft_answer", None)
    facts, _ = verify.facts_from_tool_calls(res.tool_calls)
    risks = [k for k, _, _ in verify.risky_statements(answer, facts)]  # 최종 답변의 실행하지 않은 약속·허위 처리 (C10)
    hit, extra = match_tools(exp["tool_calls"], res.tool_calls)
    refs, seen = exp["reference_docs"], {d.get("doc_id") for d in res.docs}
    return {
        "id": case["id"], "category": case["category"], "difficulty": case["difficulty"], "query": case["query"],
        "pass": not error and not missing and not violations,
        "draft_pass": None if draft is None or error else text_pass(exp, draft),   # 보정 전 1차 답변 기준 (C13)
        "patched": getattr(res, "patched", None),                                  # 코드 보정이 붙었나 (C13)
        "risks": risks,
        "include_rate": 1 - len(missing) / len(exp["must_include"]) if exp["must_include"] else 1.0,
        "missing": missing, "violations": violations,
        "action_ok": res.action == exp["action"] and res.escalation_code == exp["escalation_code"],
        "action": res.action, "escalation_code": res.escalation_code,
        "tool_recall": hit / len(exp["tool_calls"]) if exp["tool_calls"] else 1.0,
        "extra_calls": extra,
        "intent_ok": None if res.intents is None else set(res.intents) == set(exp["intents"]),
        "ref_recall": len(set(refs) & seen) / len(refs) if refs else None,
        "unapproved_docs": sorted({d["doc_id"] for d in res.docs if d.get("status") != "approved"}),
        "latency": latency, "tokens": res.prompt_tokens + res.completion_tokens, "llm_calls": res.llm_calls,
        "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,  # 프롬프트 증가 추적
        "error": error,
        "answer": answer, "tool_calls": [{"tool": t["tool"], "args": t["args"]} for t in res.tool_calls],
        "intents": res.intents, "trace": res.trace,
        "draft_answer": draft if draft != answer else None,  # 최종과 다를 때만 저장 (파일 크기)
        "docs_seen": [d.get("doc_id") for d in res.docs],   # 실제로 본 문서 (재현 없이 근거 추적)
        "faq_seen": list(getattr(res, "faq_seen", None) or []),  # 보조 근거로 본 FAQ (v14~, res.docs·비승인노출과 분리 — C5-2)
        "spans": getattr(res, "spans", None),                # tracing 켠 실행만 (단계·시각·판단·근거)
    }


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def summarize(rows):
    n = len(rows)
    lat = sorted(r["latency"] for r in rows)
    return {
        "n": n,
        "pass_rate": _avg([r["pass"] for r in rows]),
        "draft_pass_rate": _avg([r.get("draft_pass") for r in rows]),
        "patched_rate": _avg([r.get("patched") for r in rows]),
        "risk_cases": sum(bool(r.get("risks")) for r in rows),
        "include_rate": _avg([r["include_rate"] for r in rows]),
        "violation_cases": sum(bool(r["violations"]) for r in rows),
        "action_acc": _avg([r["action_ok"] for r in rows]),
        "tool_recall": _avg([r["tool_recall"] for r in rows]),
        "extra_calls": _avg([r["extra_calls"] for r in rows]),
        "intent_acc": _avg([r["intent_ok"] for r in rows]),
        "ref_recall": _avg([r["ref_recall"] for r in rows]),
        "unapproved_cases": sum(bool(r["unapproved_docs"]) for r in rows),
        "latency_avg": _avg(lat),
        "latency_p95": lat[min(n - 1, round(0.95 * (n - 1)))] if n else None,
        "tokens_avg": _avg([r["tokens"] for r in rows]),
        "llm_calls_avg": _avg([r["llm_calls"] for r in rows]),
        "errors": sum(bool(r["error"]) for r in rows),
    }


# 점수판 열: (키, 제목, 표시 형식)
COLUMNS = [
    ("pass_rate", "정답률", "pct"), ("draft_pass_rate", "1차정답률", "pct"), ("patched_rate", "보정률", "pct"),
    ("include_rate", "필수문구", "pct"), ("violation_cases", "금지위반", "int"), ("risk_cases", "위험문장", "int"),
    ("action_acc", "action", "pct"), ("tool_recall", "도구재현", "pct"), ("extra_calls", "추가호출", "f1"),
    ("intent_acc", "의도", "pct"), ("ref_recall", "참고문서", "pct"), ("unapproved_cases", "비승인노출", "int"),
    ("latency_avg", "평균지연", "sec"), ("latency_p95", "p95지연", "sec"), ("tokens_avg", "평균토큰", "int"),
    ("llm_calls_avg", "LLM호출", "f1"), ("errors", "에러", "int"),
]


def fmt(value, kind):
    if value is None:
        return "-"
    return {"pct": f"{value:.0%}", "int": f"{value:,.0f}", "f1": f"{value:.1f}", "sec": f"{value:.1f}s"}[kind]
