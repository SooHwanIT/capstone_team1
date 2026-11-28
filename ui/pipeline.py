"""파이프라인 타임라인 — 한 번의 답변이 어느 단계를 거쳤고, 각 단계를 LLM 과 코드 중 누가 맡았는지

- 막대: 단계별 소요 시간 (보라 = LLM 을 부른 단계, 회색 = 코드만). 주황 테두리 = 흐름을 바꾼 판단(개입)
- 아래 목록: 단계마다 판단 · 이유 · 근거(문서 ID / 데이터 필드), LLM 호출별 토큰
- spans 가 없는 옛 버전은 trace 문장으로 단계를 묶어 보여주고(시각 없음), 에이전트 루프(v1~v3)는 도구 호출 순서만 보여준다
"""
import json

import altair as alt
import pandas as pd
import streamlit as st

from core.trace import STAGES
from ui.common import (DOC_META, FAQ_META, STAGE_INFO, STAGE_NUM, delegation, interventions, stage_kind, stage_sort_key,
                       stage_title, total_tokens, version_kind, version_stages)

COLORS = {"LLM": "#7c3aed", "코드": "#64748b"}
ACCENT = "#f97316"  # 개입
MIN_BAR = 0.006  # 아주 짧은 단계도 보이게 하는 최소 막대 폭 (전체 대비)
NOTE_LIMIT = 6


def md(text):
    """Streamlit 마크다운에서 뜻이 바뀌는 기호만 이스케이프 ('3~5 영업일' 이 취소선이 되지 않게)"""
    return str(text).replace("\\", "\\\\").replace("~", "\\~").replace("$", "\\$")


def shown(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def basis_chip(b):
    """근거 하나 → 짧은 표기. 문서면 제목을 붙인다"""
    ref = b.get("ref", "")
    if b.get("type") == "doc":
        title = DOC_META.get(ref, {}).get("title") or (FAQ_META.get(ref, {}).get("question") if ref in FAQ_META else "")
        detail = f' {b["detail"]}' if b.get("detail") else ""
        return f"`{ref}{detail}`" + (f" {md(title)}" if title else "")
    if "value" in b:
        return f'`{ref}={shown(b["value"])}`'
    return f"`{ref}`"


# ---------------------------------------------------------------- 타임라인 데이터
def timeline_rows(spans, vid=None):
    """Altair 용 행. 실행된 단계는 실행 순서대로, 실행되지 않은 표준 단계는 제자리에 빈 행으로 끼워 넣는다"""
    present = {s.get("stage") for s in spans}
    has = version_stages(vid) if vid else set()
    total = max([s.get("end_ms") or 0 for s in spans] + [1])
    rows, placed, labels = [], set(), set()

    def label_for(text, hint=None):
        """같은 단계가 두 번이면 짧은 입력 설명(예: '범위 확인')이나 번호로 구분"""
        out, n = text, 2
        if out in labels and hint and len(hint) <= 12:
            out = f"{text} · {hint}"
        while out in labels:
            out, n = f"{text} ({n})", n + 1
        labels.add(out)
        return out

    def missing(sid, name):
        why = "이 버전에 없음" if vid and has and sid not in has else "실행 안 함"
        rows.append({"label": label_for(f"{name}"), "start": 0.0, "end": 0.0, "ms": None, "kind": "없음",
                     "intervened": False, "text": why, "order": len(rows)})

    for s in spans:
        idx = stage_sort_key(s.get("stage"))
        for sid, name in STAGES:
            if stage_sort_key(sid) < idx and sid not in present and sid not in placed:
                placed.add(sid)
                missing(sid, f"{STAGE_NUM.get(sid, '·')} {name}")
        start, end = s.get("start_ms") or 0.0, s.get("end_ms") or 0.0
        llm = s.get("llm") or {}
        kind = stage_kind(s)
        acted = any(d.get("intervened") for d in s.get("decisions") or [])
        text = f'{(s.get("duration_ms") or 0):,.0f}ms'
        if llm.get("calls"):
            text += f' · LLM {llm["calls"]}회 {llm.get("prompt_tokens", 0):,}+{llm.get("completion_tokens", 0):,}tok'
        if acted:
            text += " · 개입"
        if s.get("status") == "error":
            text += " · 오류"
        rows.append({"label": label_for(("  └ " if s.get("parent") else "") + stage_title(s), s.get("input")), "start": start,
                     "end": max(end, start + total * MIN_BAR), "ms": s.get("duration_ms"), "kind": kind,
                     "intervened": acted, "text": text, "order": len(rows)})
    for sid, name in STAGES:
        if sid not in present and sid not in placed:
            missing(sid, f"{STAGE_NUM.get(sid, '·')} {name}")
    return rows


def timeline_chart(spans, vid=None):
    rows = timeline_rows(spans, vid)
    df = pd.DataFrame(rows)
    order = [r["label"] for r in rows]
    total = max(df["end"].max(), 1.0)
    y = alt.Y("label:N", sort=order, scale=alt.Scale(domain=order), title=None,
              axis=alt.Axis(labelLimit=220, labelFontSize=12, ticks=False, domain=False))
    x_scale = alt.Scale(domain=[0, total * 1.7])  # 오른쪽에 요약 글자 자리
    ran = df[df["kind"] != "없음"]
    bars = alt.Chart(ran).mark_bar(cornerRadius=3, height=16).encode(
        y=y, x=alt.X("start:Q", title="경과 시간 (ms)", scale=x_scale), x2="end:Q",
        color=alt.Color("kind:N", scale=alt.Scale(domain=list(COLORS), range=list(COLORS.values())),
                        legend=alt.Legend(title=None, orient="top")),
        stroke=alt.condition("datum.intervened", alt.value(ACCENT), alt.value("transparent")),
        strokeWidth=alt.condition("datum.intervened", alt.value(3), alt.value(0)),
        tooltip=[alt.Tooltip("label:N", title="단계"), alt.Tooltip("kind:N", title="담당"),
                 alt.Tooltip("ms:Q", title="소요(ms)", format=",.1f"), alt.Tooltip("text:N", title="요약")])
    labels = alt.Chart(df).mark_text(align="left", dx=5, fontSize=11).encode(
        y=y, x=alt.X("end:Q", scale=x_scale), text="text:N",
        color=alt.condition("datum.kind == '없음'", alt.value("#94a3b8"), alt.value("#64748b")))
    return (bars + labels).properties(height=alt.Step(28))  # 이산 축은 Step 으로 (고정 높이는 Streamlit 에서 눌림)


# ---------------------------------------------------------------- 그리기
def render_pipeline(view, key="p"):
    """view 하나의 파이프라인. key 는 같은 화면에 여러 번 그릴 때 위젯 구분용"""
    spans, vid = view.get("spans") or [], view.get("version")
    kind = version_kind(vid)
    if view.get("timed") and spans:
        render_summary(view, spans)
        st.altair_chart(timeline_chart(spans, vid), width="stretch")
        render_stages(spans)
        render_llm_items(spans)
        return
    if kind == "rag":
        st.caption("v0 Naive RAG — 단계 구분 없음: 글자 겹침 검색(코드) 3개 → 답변(LLM 1회). 대상 주문·조회·검증이 없다.")
        render_loop(view, rag=True)
        return
    if kind == "agent":
        st.caption("에이전트 루프 — LLM 이 도구를 고르고 순서를 정한다. 단계 경계가 없어 '어디서 틀렸나'를 기록으로 가를 수 없다 "
                   "(v4 Workflow 전환의 이유).")
        render_loop(view)
        return
    if spans:
        st.caption("트레이스 이전 실행 — trace 문장으로 단계를 복원했다 (소요 시간·토큰 없음).")
        render_stages(spans)
    else:
        st.caption("단계 기록 없음")


def render_summary(view, spans):
    dl = delegation(spans)
    cols = st.columns(5)
    cols[0].metric("지연", f'{(view.get("latency") or dl["total_ms"] / 1000):.1f}s')
    cols[1].metric("LLM", f'{view.get("llm_calls") or 0}회')
    cols[2].metric("토큰", f'{total_tokens(view):,}',
                   help=f'입력 {view.get("prompt_tokens") or 0:,} · 출력 {view.get("completion_tokens") or 0:,}')
    cols[3].metric("LLM 시간", "-" if dl["llm_share"] is None else f'{dl["llm_share"]:.0%}', help="LLM 을 부른 단계가 전체 소요에서 차지하는 비중")
    cols[4].metric("개입", f'{dl["interventions"]}건', help="흐름을 바꾼 판단: 차단·재작성·보정·상담원 연결·문서 제외")
    llm = " · ".join(dl["llm_stages"]) or "없음"
    st.markdown(f':violet-badge[LLM 단계 {len(dl["llm_stages"])}] {md(llm)} &nbsp; '
                f':gray-badge[코드 단계 {len(dl["code_stages"])}] {md(" · ".join(dl["code_stages"]) or "없음")} &nbsp; '
                f'판단 LLM {dl["by_llm"]} / 코드 {dl["by_code"]}')


def decision_md(d):
    who = ":violet-badge[LLM]" if d.get("by") == "llm" else ":gray-badge[코드]"
    head = f":orange-badge[개입] {who} **{md(shown(d.get('what')))}**" if d.get("intervened") else f"{who} {md(shown(d.get('what')))}"
    line = head + (f" — {md(d['reason'])}" if d.get("reason") else "")
    if d.get("basis"):
        line += "  \n&nbsp;&nbsp;&nbsp;근거: " + " · ".join(basis_chip(b) for b in d["basis"])
    return line


def render_stages(spans):
    """단계별 판단 · 이유 · 근거 목록"""
    seen = set()
    for s in spans:
        info = STAGE_INFO.get(s.get("stage"), ("-", "코드"))
        kind = stage_kind(s)
        badge = ":violet-badge[LLM]" if kind == "LLM" else ":gray-badge[코드]"
        llm = s.get("llm") or {}
        dup = s["name"] in seen  # 같은 단계 두 번째(예: 입력 가드 · 범위 확인)만 입력 설명을 붙임
        seen.add(s["name"])
        hint = s.get("input") if dup and s.get("input") and len(s["input"]) <= 12 else ""
        head = f"{'&nbsp;&nbsp;└ ' if s.get('parent') else ''}**{md(stage_title(s))}**{f' · {md(hint)}' if hint else ''} {badge}"
        if s.get("duration_ms") is not None:
            head += f" · {s['duration_ms']:,.0f}ms"
        if llm.get("calls"):
            head += f' · LLM {llm["calls"]}회 · 토큰 {llm.get("prompt_tokens", 0):,}+{llm.get("completion_tokens", 0):,}'
        head += f" · 영역 {info[0]}"
        if s.get("status") == "warn":
            head += " :orange-badge[주의]"
        if s.get("status") == "error":
            head += f' :red-badge[오류] {md(s.get("error") or "")}'
        lines = [head]
        lines += [f"- {decision_md(d)}" for d in s.get("decisions") or []]
        tools = s.get("tools") or []
        if tools:
            lines.append("- 도구: " + " · ".join(tool_md(t) for t in tools))
        if s.get("docs"):
            lines.append("- 본 문서: " + " · ".join(f"`{d}`" for d in s["docs"]))
        st.markdown("\n".join(lines))
        notes = [n for n in s.get("notes") or [] if n]
        if notes:
            st.caption("  \n".join(md(n) for n in notes[:NOTE_LIMIT]) + (f"  \n… 외 {len(notes) - NOTE_LIMIT}줄" if len(notes) > NOTE_LIMIT else ""))


def tool_md(t):
    args = ", ".join(f"{v}" for k, v in (t.get("args") or {}).items() if k not in ("customer_id", "summary"))
    mark = "" if t.get("ok", True) else f' :red-badge[{md(t.get("error") or "오류")}]'
    return f'`{t["tool"]}({md(args)[:60]})`{mark}'


def render_llm_items(spans):
    items = [{"단계": s["name"], "목적": it.get("purpose"), "입력 토큰": it.get("prompt_tokens"), "출력 토큰": it.get("completion_tokens"),
              "ms": it.get("ms")} for s in spans for it in (s.get("llm") or {}).get("items") or []]
    if items:
        st.caption("LLM 호출별 토큰 — 지연은 출력 토큰이 지배한다 (7번 측정: 출력 100토큰 ≈ 2.5초, 입력 1,000토큰 ≈ 0.08초)")
        st.dataframe(pd.DataFrame(items), hide_index=True, width="stretch")


def render_loop(view, rag=False):
    """단계가 없는 버전: 도구 호출 순서와 LLM 호출 수"""
    calls = view.get("tool_calls") or []
    seq = " → ".join(f'`{c["tool"]}`' for c in calls) or "없음"
    if rag:
        docs = ", ".join(f'`{d["doc_id"]}`' for d in view.get("docs") or []) or "없음"
        st.markdown(f"- :gray-badge[코드] 검색 → {docs}\n- :violet-badge[LLM] 답변 {view.get('llm_calls') or 0}회")
        return
    st.markdown(f"- :violet-badge[LLM] {view.get('llm_calls') or 0}회 호출하는 동안 스스로 고른 도구: {seq}")
    acts = interventions(view.get("spans") or [])
    if acts:
        st.markdown("\n".join(f"- {decision_md(d)}" for _, d in acts))


# ---------------------------------------------------------------- 두 실행의 단계 비교
def _stage_digest(spans):
    """단계 이름 → (소요 ms 합, 담당, 판단 요약, 개입 여부). 같은 이름이 두 번이면 합친다 (입력 가드·범위 가드)"""
    out = {}
    for s in spans:
        if s.get("parent"):
            continue
        d = out.setdefault(s["name"], {"ms": None, "kind": stage_kind(s), "what": [], "acted": False, "stage": s.get("stage")})
        if s.get("duration_ms") is not None:  # 옛 기록(시각 없음)은 None 으로 둔다
            d["ms"] = (d["ms"] or 0) + s["duration_ms"]
        if stage_kind(s) == "LLM":
            d["kind"] = "LLM"
        for dec in s.get("decisions") or []:
            d["what"].append(("[개입] " if dec.get("intervened") else "") + shown(dec.get("what"))[:60])
            d["acted"] |= bool(dec.get("intervened"))
        if not s.get("decisions") and s.get("notes"):  # 옛 기록: 판단 대신 trace 문장
            d["what"].append(str(s["notes"][0])[:60])
    return out


def _ms_text(d):
    if d is None:
        return "-"
    return "기록 없음" if d["ms"] is None else f'{d["ms"]:,.0f}'


def stage_diff(view_a, view_b):
    """두 view 의 단계별 소요·판단을 나란히 (표). 어느 단계가 새로 생겼고 무엇이 달라졌나"""
    a, b = _stage_digest(view_a.get("spans") or []), _stage_digest(view_b.get("spans") or [])
    names = sorted(set(a) | set(b), key=lambda n: stage_sort_key((a.get(n) or b.get(n))["stage"]))
    rows = []
    for n in names:
        da, db = a.get(n), b.get(n)
        rows.append({"단계": n, "A 담당": da["kind"] if da else "-", "A ms": _ms_text(da),
                     "B 담당": db["kind"] if db else "-", "B ms": _ms_text(db),
                     "A 판단": " / ".join(da["what"]) if da else "(단계 없음)",
                     "B 판단": " / ".join(db["what"]) if db else "(단계 없음)"})
    return pd.DataFrame(rows)
