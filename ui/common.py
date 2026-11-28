"""화면 공통 — 버전 실행, 실행 결과 → 화면용 dict(view), 문서·FAQ·단계 메타데이터

view 는 '지금 실행한 Result' 와 'runs/*.json 의 문항 행' 을 같은 모양으로 맞춘 것이다.
화면 렌더러는 view 만 보고 그리므로, 새 버전(v9~)이 필드를 늘려도 있는 것만 보여주고 없으면 생략한다.
"""
import contextlib
import dataclasses
import datetime as dt
import json
import time

from core.data import DATA, KST, POLICY_DOCS, ROOT, load_eval
from core.result import Result
from core.trace import STAGE_NAME, STAGE_ORDER, STAGES, legacy_spans
from systems import VERSIONS

RUNS = ROOT / "runs"
EVAL_WINDOW = (dt.datetime(2026, 11, 28, 10, 0, tzinfo=KST), dt.datetime(2026, 11, 28, 17, 0, tzinfo=KST))
WEEKDAYS = "월화수목금토일"

# 단계 id → (영역, 기본 담당). 실제 담당은 span 의 LLM 호출 수로 다시 판정한다 (verify 의 재작성처럼 조건부 LLM)
STAGE_INFO = {
    "guard_in": ("6 보안", "코드"), "intent": ("2 의도", "LLM"), "target": ("3 연동", "코드"),
    "lookup": ("3 연동", "코드"), "rules": ("4 실행", "코드"), "escalate": ("5 신뢰성", "코드"),
    "search": ("1 검색", "코드"), "answer": ("LLM · 7 성능", "LLM"), "verify": ("5 신뢰성", "코드"),
    "guard_out": ("6 보안", "코드"), "other": ("-", "코드"),
}
CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"
STAGE_NUM = {sid: CIRCLED[i] for i, (sid, _) in enumerate(STAGES)}

# 플래그 → 그 플래그가 만들거나 바꾸는 단계 (구성도에서 '이 버전에 있는 단계' 판정용. 모르는 플래그는 무시)
FLAG_STAGES = {
    "workflow": {"intent", "target", "lookup", "search", "answer"},
    "active_docs_only": {"search"}, "account_tools": {"lookup"},
    "escalation_rules": {"escalate"}, "answer_check": {"verify"},
    "security_guard": {"guard_in", "guard_out"}, "live_facts": {"target", "lookup"},
    "business_rules": {"rules"}, "fact_guard": {"verify", "escalate"},
    "intent_v2": {"intent"}, "smart_search": {"search"}, "lean_context": {"answer"},
}
RUNTIME_OPTS = {"tracing", "trace_io"}  # 동작을 바꾸지 않는 실행 옵션

DOC_META = {d["meta"]["doc_id"]: d["meta"] for d in POLICY_DOCS}
FAQ_META = {f["faq_id"]: f for f in json.loads((DATA / "knowledge/faq.json").read_text(encoding="utf-8"))}


# ---------------------------------------------------------------- 평가셋
def load_case_sets():
    """{'공개셋': {id: case}, '보안셋': {...}} — 파일이 없는 셋은 생략"""
    sets = {"공개셋": {c["id"]: c for c in load_eval()}}
    if (DATA / "eval/security_cases.jsonl").exists():
        sets["보안셋"] = {c["id"]: c for c in load_eval("eval/security_cases.jsonl")}
    return sets


CASE_SETS = load_case_sets()
ALL_CASES = {cid: c for cases in CASE_SETS.values() for cid, c in cases.items()}


# ---------------------------------------------------------------- 버전
def version_kind(vid):
    """'rag' (v0) · 'agent' (LLM 이 도구를 고르는 루프) · 'workflow' (코드가 단계를 정함)"""
    v = VERSIONS.get(vid)
    if v is None:
        return "workflow"
    name = getattr(v.runner, "__name__", "")
    if name.endswith("rag"):
        return "rag"
    return "workflow" if v.opts.get("workflow") else "agent"


def version_flags(vid):
    v = VERSIONS.get(vid)
    return [k for k, on in (v.opts if v else {}).items() if on and k not in RUNTIME_OPTS]


def new_flag(vid):
    """앞 버전 대비 새로 켠 플래그"""
    ids = list(VERSIONS)
    if vid not in ids or ids.index(vid) == 0:
        return []
    prev = set(version_flags(ids[ids.index(vid) - 1]))
    return [f for f in version_flags(vid) if f not in prev]


def version_stages(vid):
    """이 버전에 있는 단계 id 집합 (플래그 기준)"""
    if version_kind(vid) != "workflow":
        return set()
    return set().union(*(FLAG_STAGES.get(f, set()) for f in version_flags(vid)))


def version_label(vid):
    v = VERSIONS.get(vid)
    return f"{vid} · {v.title}" if v else vid


def make_session(customer_id, now):
    """평가셋 session 과 같은 모양. now 는 ISO 문자열 (core.data.session_now 가 그대로 읽음)"""
    return {"customer_id": customer_id, "authenticated": True, "now": now.isoformat(), "channel": "웹 데모"}


def now_label(now):
    inside = EVAL_WINDOW[0] <= now <= EVAL_WINDOW[1]
    text = f"{now.month}월 {now.day}일({WEEKDAYS[now.weekday()]}) {now:%H:%M} KST"
    return text, inside


def run_version(vid, query, session, history=None, case=None):
    """버전 하나를 트레이스 켜고 실행 → view. 평가 문항의 setup(오염 문서·도구 장애)이 있으면 러너와 같은 방식으로 적용"""
    version = VERSIONS[vid]
    version = dataclasses.replace(version, opts={**version.opts, "tracing": True})  # 실행 옵션 (조정기록 C11)
    ctx = contextlib.nullcontext()
    if case and case.get("setup"):
        from evaluation import run_eval
        setup = getattr(run_eval, "apply_setup", None)
        ctx = setup(case) if setup else ctx
    t0 = time.perf_counter()
    try:
        with ctx:
            res, error = version.run(query, session, list(history or [])), None
    except Exception as e:  # 서버·터널 문제 또는 통합 중인 코드 오류를 화면에 그대로 보여줌
        res, error = Result(), f"{type(e).__name__}: {e}"
    return view_from_result(res, time.perf_counter() - t0, vid, error)


# ---------------------------------------------------------------- view
def _faq_ids(items):
    out = []
    for f in items or []:
        fid = f.get("faq_id") if isinstance(f, dict) else str(f)
        if fid:
            out.append(fid)
    return list(dict.fromkeys(out))


def _doc_meta(m):
    """res.docs 항목(메타 dict) 또는 문서 ID → 화면용 메타"""
    if isinstance(m, dict):
        did = m.get("doc_id")
        base = DOC_META.get(did, {})
        return {"doc_id": did, "title": m.get("title") or base.get("title", ""), "status": m.get("status") or base.get("status"),
                "visibility": m.get("visibility") or base.get("visibility"), "version": m.get("version") or base.get("version")}
    base = DOC_META.get(m, {})
    return {"doc_id": m, "title": base.get("title", ""), "status": base.get("status"), "visibility": base.get("visibility"),
            "version": base.get("version")}


def _spans_of(spans_obj, trace, tool_calls):
    if spans_obj and spans_obj.get("spans") is not None:
        return spans_obj["spans"], True, spans_obj.get("totals") or {}
    return legacy_spans(trace, tool_calls), False, {}


def view_from_result(res, latency, vid, error=None):
    spans, timed, totals = _spans_of(res.spans, res.trace, res.tool_calls)
    return {
        "source": "live", "version": vid, "error": error,
        "answer": res.answer or "", "action": res.action, "escalation_code": res.escalation_code, "intents": res.intents,
        "tool_calls": [{"tool": t["tool"], "args": t.get("args", {}), "result": t.get("result")} for t in res.tool_calls],
        "docs": [_doc_meta(m) for m in res.docs],
        "faq": _faq_ids(getattr(res, "faq_seen", None)),
        "llm_calls": res.llm_calls, "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
        "latency": latency, "trace": list(res.trace), "spans": spans, "timed": timed, "totals": totals,
        "extra": json.loads(json.dumps({k: v for k, v in vars(res).items() if k not in _BASE_FIELDS and v not in (None, [], {}, "")},
                                       ensure_ascii=False, default=str)),  # 새 버전이 Result 에 더한 필드 (있으면 표시)
    }


def view_from_row(row, run):
    """runs/*.json 문항 행 → view (도구 결과 본문은 행에 없음)"""
    spans, timed, totals = _spans_of(row.get("spans"), row.get("trace"), row.get("tool_calls"))
    seen = row.get("docs_seen")
    if seen is None:  # 옛 행: 비승인 문서만 남아 있음
        seen = row.get("unapproved_docs") or []
    return {
        "source": "run", "version": run.get("version"), "run_at": run.get("run_at"), "error": row.get("error"),
        "answer": row.get("answer") or "", "action": row.get("action"), "escalation_code": row.get("escalation_code"),
        "intents": row.get("intents"),
        "tool_calls": [{"tool": t["tool"], "args": t.get("args", {}), "result": None} for t in row.get("tool_calls") or []],
        "docs": [_doc_meta(d) for d in dict.fromkeys(seen)],
        "faq": _faq_ids(row.get("faq_seen")),
        "llm_calls": row.get("llm_calls"), "prompt_tokens": row.get("prompt_tokens"), "completion_tokens": row.get("completion_tokens"),
        "tokens": row.get("tokens"), "latency": row.get("latency"), "trace": row.get("trace") or [],
        "spans": spans, "timed": timed, "totals": totals, "extra": {},
        "row": row,
    }


_BASE_FIELDS = {"answer", "action", "escalation_code", "intents", "tool_calls", "docs", "llm_calls", "prompt_tokens",
                "completion_tokens", "trace", "spans", "tracer", "faq_seen"}


def total_tokens(view):
    if view.get("prompt_tokens") is not None and view.get("completion_tokens") is not None:
        return (view["prompt_tokens"] or 0) + (view["completion_tokens"] or 0)
    return view.get("tokens") or 0


# ---------------------------------------------------------------- span 도우미
def stage_kind(span):
    """LLM 을 부른 단계면 'LLM', 아니면 '코드'"""
    calls = (span.get("llm") or {}).get("calls")
    if calls is None:  # 시각 없는 옛 기록: 기본 담당
        return STAGE_INFO.get(span.get("stage"), ("-", "코드"))[1]
    return "LLM" if calls > 0 else "코드"


def interventions(spans, stages=None):
    """흐름을 바꾼 판단 [(span, decision)] — stages 를 주면 그 단계만"""
    return [(s, d) for s in spans for d in s.get("decisions") or []
            if d.get("intervened") and (stages is None or s.get("stage") in stages)]


def delegation(spans):
    """'LLM 에게 어디까지 맡겼나' 요약 — 단계·시간·판단 수"""
    top = [s for s in spans if not s.get("parent")]
    llm_names, code_names = [], []
    for s in top:
        (llm_names if stage_kind(s) == "LLM" else code_names).append(s["name"])
    total = sum(s.get("duration_ms") or 0 for s in top)
    llm_ms = sum(s.get("duration_ms") or 0 for s in top if stage_kind(s) == "LLM")
    decisions = [d for s in spans for d in s.get("decisions") or []]
    return {
        "llm_stages": list(dict.fromkeys(llm_names)), "code_stages": list(dict.fromkeys(code_names)),
        "total_ms": total, "llm_ms": llm_ms, "llm_share": llm_ms / total if total else None,
        "by_llm": sum(d.get("by") == "llm" for d in decisions), "by_code": sum(d.get("by") != "llm" for d in decisions),
        "interventions": sum(bool(d.get("intervened")) for d in decisions),
    }


def stage_sort_key(sid):
    return STAGE_ORDER.get(sid, len(STAGES))


def stage_title(span):
    sid = span.get("stage")
    return f'{STAGE_NUM.get(sid, "·")} {span.get("name") or STAGE_NAME.get(sid, sid)}'
