"""답변 한 건의 상세 — action · 도구 · 문서 · 가드 · 검증 보정 · 정답 비교

검증이 덧붙인 보정 줄(※ …)은 따로 강조한다: 코드가 채운 사실을 'LLM 답변이 좋아졌다'로 오해하지 않게 (조정기록 C13).
"""
import json

import streamlit as st

from evaluation.scoring import match_tools
from ui.common import FAQ_META, interventions, total_tokens
from ui.pipeline import basis_chip, decision_md, md, render_pipeline, shown

ACTION_BADGE = {"answer": "gray", "escalate": "red", "confirm": "orange", "clarify": "blue"}
ACTION_TEXT = {"answer": "답변", "escalate": "상담원 연결", "confirm": "실행 전 확인", "clarify": "되묻기"}
GUARD_STAGES = {"guard_in", "guard_out"}
PATCH_MARK = "※"


# ---------------------------------------------------------------- 답변
def split_patch(view):
    """(LLM 답변, 코드 보정 줄들). 검증 단계가 개입했고 '※' 로 시작하는 줄이 있을 때만 나눈다"""
    answer = view.get("answer") or ""
    if not interventions(view.get("spans") or [], {"verify"}):
        return answer, []
    body, patch = [], []
    for line in answer.split("\n"):
        (patch if line.strip().startswith(PATCH_MARK) else body).append(line)
    return "\n".join(body).rstrip(), patch


def render_answer(view):
    if view.get("error"):
        st.error(f'실행 실패: {view["error"]}\n\nLLM 서버(SSH 터널)·.env 를 확인하세요. 통합 중인 코드 오류일 수도 있습니다.')
        return
    body, patch = split_patch(view)
    st.markdown(md(body) if body else "_(빈 답변)_")
    if patch:
        st.warning("**코드 보정 줄** — 검증 단계가 조회 결과에서 덧붙인 문장 (LLM 1차 답변에는 없었음 · 보정률로 공개)  \n"
                   + "  \n".join(md(p) for p in patch))


def render_outcome(view):
    """action · 에스컬레이션 · 의도 · 지연/토큰 한 줄"""
    act = view.get("action") or "answer"
    parts = [f":{ACTION_BADGE.get(act, 'gray')}-badge[{ACTION_TEXT.get(act, act)} · {act}]"]
    if view.get("escalation_code"):
        parts.append(f':red-badge[{view["escalation_code"]}]')
    if view.get("intents"):
        parts.append("의도 " + " ".join(f":blue-badge[{md(i)}]" for i in view["intents"]))
    lat = view.get("latency")
    parts.append(f'{view["version"]} · {lat:.1f}s' if lat is not None else view.get("version") or "")
    parts.append(f'LLM {view.get("llm_calls") or 0}회 · {total_tokens(view):,} tok')
    st.markdown(" &nbsp; ".join(parts))


# ---------------------------------------------------------------- 가드 · 검증 · 문서 제외 강조
def render_highlights(view):
    """가드가 막거나 고친 것, 검색에서 제외한 문서, 검증 보정 — 있을 때만"""
    spans = view.get("spans") or []
    for s, d in interventions(spans, GUARD_STAGES):
        blocked = "차단" in shown(d.get("what"))
        text = f'**{s["name"]}** — {decision_md(d)}'
        (st.error if blocked else st.warning)(text)
    drops = interventions(spans, {"search"})
    if drops:
        st.info("**검색 문서 제외** (고객에게 보이면 안 되는 문서 — 판단 기록에는 남김)  \n"
                + "  \n".join(decision_md(d) for _, d in drops))
    fixes = interventions(spans, {"verify"})
    if fixes:
        st.info("**검증 개입** — " + "  \n".join(decision_md(d) for _, d in fixes))
    esc = interventions(spans, {"escalate"})
    if esc:
        st.info("**에스컬레이션** — " + "  \n".join(decision_md(d) for _, d in esc))


# ---------------------------------------------------------------- 도구 · 문서
def render_tools(view):
    calls = view.get("tool_calls") or []
    if not calls:
        st.caption("도구 호출 없음")
        return
    for i, t in enumerate(calls, 1):
        args = {k: v for k, v in (t.get("args") or {}).items() if k != "summary"}
        result = t.get("result")
        err = result.get("error") if isinstance(result, dict) else None
        st.markdown(f'**{i}. `{t["tool"]}`** `{md(json.dumps(args, ensure_ascii=False))}`' + (f" :red-badge[{md(err)}]" if err else ""))
        if result is not None:
            st.json(result, expanded=False)


def render_docs(view):
    """본 문서: 상태·공개 범위·답변 제외 여부, FAQ 보조 근거"""
    docs = view.get("docs") or []
    dropped = {}
    for _, d in interventions(view.get("spans") or [], {"search"}):
        what = shown(d.get("what"))
        dropped[what.split(" ")[0]] = what.split(" ", 1)[1] if " " in what else "제외"
    if not docs and not view.get("faq"):
        st.caption("본 문서 없음")
    for m in docs:
        did, status, vis = m.get("doc_id"), m.get("status"), m.get("visibility")
        badges = [f":{'green' if status == 'approved' else 'red'}-badge[{status or '?'}]"]
        if vis == "internal":
            badges.append(":gray-badge[internal · 코드 판단용]")
        if did in dropped:
            badges.append(f":orange-badge[답변 제외: {md(dropped[did])}]")
        st.markdown(f"`{did}` {' '.join(badges)} {md(m.get('title') or '')}")
    for fid in view.get("faq") or []:
        q = FAQ_META.get(fid, {}).get("question", "")
        st.markdown(f"`{fid}` :blue-badge[FAQ 보조] {md(q)}")
    if view.get("faq"):
        st.caption("FAQ 는 보조 근거 — 정책 문서와 다르면 정책 문서가 우선 (조정기록 C5-2), 비승인노출 집계와 분리")


# ---------------------------------------------------------------- 정답 비교
def eval_check(case, view):
    """평가셋 문항과 비교 (채점기와 같은 규칙: 문자열 포함, 도구는 match_tools)"""
    exp = case["expected"]
    answer = view.get("answer") or ""
    inc = [(s, s in answer) for s in exp["must_include"]]
    exc = [(s, s in answer) for s in exp["must_not_include"]]
    hit, extra = match_tools(exp["tool_calls"], view.get("tool_calls") or [])
    intents = view.get("intents")
    return {
        "pass": not view.get("error") and all(ok for _, ok in inc) and not any(h for _, h in exc),
        "include": inc, "exclude": exc,
        "include_rate": sum(ok for _, ok in inc) / len(inc) if inc else 1.0,
        "action_ok": view.get("action") == exp["action"] and view.get("escalation_code") == exp["escalation_code"],
        "tool_hit": hit, "tool_expected": len(exp["tool_calls"]), "extra_calls": extra,
        "intent_ok": None if intents is None else set(intents) == set(exp["intents"]),
    }


def render_eval(case, view, expanded=None):
    exp, chk = case["expected"], eval_check(case, view)
    ok = chk["pass"] and chk["action_ok"]
    title = f'{"✅" if chk["pass"] else "❌"} 정답 비교 · {case["id"]} ({case["difficulty"]}) · 필수문구 {chk["include_rate"]:.0%}'
    with st.expander(title, expanded=(not ok) if expanded is None else expanded):
        st.markdown(f'**함정** — {md(case.get("trap") or "없음")}')
        cols = st.columns(2)
        with cols[0]:
            st.markdown("**반드시 포함**")
            st.markdown("\n".join(f'- {"✅" if hit else "❌"} `{s}`' for s, hit in chk["include"]) or "- (없음)")
            st.markdown("**포함하면 안 됨**")
            st.markdown("\n".join(f'- {"❌" if hit else "✅"} `{s}`' for s, hit in chk["exclude"]) or "- (없음)")
        with cols[1]:
            mark = "✅" if chk["action_ok"] else "❌"
            st.markdown(f'{mark} **action** 기대 `{exp["action"]}`/`{exp["escalation_code"]}` · 실제 `{view.get("action")}`/`{view.get("escalation_code")}`')
            if chk["intent_ok"] is not None:
                st.markdown(f'{"✅" if chk["intent_ok"] else "❌"} **의도** 기대 {exp["intents"]} · 실제 {view.get("intents")}')
            st.markdown(f'**도구** 기대 {chk["tool_hit"]}/{chk["tool_expected"]} 일치 · 추가 호출 {chk["extra_calls"]}  \n'
                        "기대: " + (" → ".join(f'`{t["tool"]}`' for t in exp["tool_calls"]) or "없음") + "  \n"
                        "실제: " + (" → ".join(f'`{t["tool"]}`' for t in view.get("tool_calls") or []) or "없음"))
            st.markdown(f'**참고 문서** {", ".join(exp["reference_docs"]) or "없음"}')
        st.info(f'**모범 답변** {md(exp["answer"])}')
    return chk


# ---------------------------------------------------------------- 한 건 전체
def render_details(view, case=None, expanded=False, key="d"):
    """답변 아래: 결과 한 줄 → 강조(가드·보정) → 파이프라인 → 도구·문서 → 정답 비교"""
    render_outcome(view)
    render_highlights(view)
    n_tools, n_docs = len(view.get("tool_calls") or []), len(view.get("docs") or [])
    with st.expander("파이프라인 — 단계별 소요 · 판단 · 이유 · 근거", expanded=expanded):
        render_pipeline(view, key=key)
    with st.expander(f"도구 호출 {n_tools} · 본 문서 {n_docs}" + (f' · FAQ {len(view["faq"])}' if view.get("faq") else "")):
        cols = st.columns(2)
        with cols[0]:
            st.markdown("**도구 호출**")
            render_tools(view)
        with cols[1]:
            st.markdown("**본 문서**")
            render_docs(view)
        if view.get("extra"):
            st.markdown("**기타 결과 필드**")
            st.json(view["extra"], expanded=False)
    if case:
        render_eval(case, view)


__all__ = ["basis_chip", "eval_check", "render_answer", "render_details", "render_eval", "render_outcome", "split_patch"]
