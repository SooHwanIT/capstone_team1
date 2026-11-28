"""실패 분석 — 두 실행을 골라 고쳐진/깨진 문항과 주 원인을 본다 (evaluation.explain_failures 재사용 · LLM 0회)

'설계로 고쳐진 문항'과 '같은 입력 → 다른 답변(흔들림)'을 나눠 보여주는 것이 목적이다 (조정기록 C12).
"""
import json

import altair as alt
import pandas as pd
import streamlit as st

from core.trace import STAGE_NAME
from evaluation import explain_failures as ef
from systems import VERSIONS
from ui.common import ALL_CASES, RUNS, view_from_row
from ui.pipeline import md
from ui.result_view import render_answer, render_details
from ui.scoreboard import runs_signature

KIND_TEXT = {"fixed": "❌→✅ 고쳐짐", "broken": "✅→❌ 깨짐", "fail": "계속 실패", "pass": "계속 통과"}
KIND_ORDER = {"fixed": 0, "broken": 1, "fail": 2, "pass": 3}


def _vorder(vid):
    order = list(VERSIONS)
    return order.index(vid) if vid in order else 100 + ef._vnum(vid)


@st.cache_data(show_spinner=False)
def run_index(sig):
    """runs/ 의 공개셋 실행 목록 (버전 순 → 시각 순)"""
    out = []
    for p in sorted(RUNS.glob("v*_*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        s = d.get("summary") or {}
        out.append({"file": p.name, "version": d["version"], "run_at": d.get("run_at", ""), "pass_rate": s.get("pass_rate"),
                    "traced": any(r.get("spans") for r in d.get("rows") or []), "code": (d.get("fingerprint") or {}).get("code")})
    out.sort(key=lambda r: (_vorder(r["version"]), r["run_at"]))
    return out


def run_label(r):
    at = r["run_at"]
    when = f"{at[4:6]}-{at[6:8]} {at[9:11]}:{at[11:13]}" if len(at) >= 13 else at
    rate = "-" if r["pass_rate"] is None else f'{r["pass_rate"]:.0%}'
    return f'{r["version"]} · {when} · 정답 {rate}' + (" · 트레이스" if r["traced"] else "")


@st.cache_data(show_spinner=False, max_entries=12)
def load_run(file, sig):
    return ef.pick(str(RUNS / file), {})


def _label(p):
    return f'{p["category"]}·{p["problem"]}' if p else "-"


@st.cache_data(show_spinner="문항별 원인 분류 중 (LLM 없음, 도구·검색 재현)…", max_entries=16)
def compare_runs(file_a, file_b, sig):
    ra, rb = load_run(file_a, sig), load_run(file_b, sig)
    items = ef.compare(ra, rb)

    def primaries(run):
        rows = {r["id"]: r for r in run["rows"]}
        return {rid: ef.primary(d[0]) for rid, d in ef.diagnose_run(run).items() if ef.is_failure(rows[rid])}

    return {"items": items, "primary_a": primaries(ra), "primary_b": primaries(rb), "flags": ef._flags(ra, rb),
            "code_changes": ef.code_changes(ra, rb), "summary_a": ra["summary"], "summary_b": rb["summary"],
            "version_a": ra["version"], "version_b": rb["version"], "change_b": rb.get("change", "")}


@st.cache_data(show_spinner=False, max_entries=64)
def explain(file, rid, sig):
    run = load_run(file, sig)
    row = next(r for r in run["rows"] if r["id"] == rid)
    out = ef.explain_row(run, row)
    out.pop("spans", None)
    return out


@st.cache_data(show_spinner="한 버전씩 비교 중…", max_entries=8)
def chain_report(va, vb, sig):
    return ef.report_chain(ef.load_runs(), va, vb)


def item_table(cmp):
    rows = []
    for i in sorted(cmp["items"], key=lambda i: (KIND_ORDER[i["kind"]], i["id"])):
        p = cmp["primary_a"].get(i["id"]) if i["kind"] == "fixed" else cmp["primary_b"].get(i["id"])
        rows.append({"문항": i["id"], "유형": i["category"], "결과": KIND_TEXT[i["kind"]],
                     "필수문구": f'{i["include_a"]:.0%} → {i["include_b"]:.0%}',
                     "주 원인 (고치기 전 / 깨진 뒤)": _label(p) + (f' ({STAGE_NAME.get(p["stage"], p["stage"])})' if p else ""),
                     "바뀐 곳": i["why"] if i["kind"] in ("fixed", "broken") or i["include_a"] != i["include_b"] else ""})
    return pd.DataFrame(rows)


def cause_chart(cmp):
    from collections import Counter
    va, vb = cmp["version_a"], cmp["version_b"]
    a = Counter(_label(p) for p in cmp["primary_a"].values() if p)
    b = Counter(_label(p) for p in cmp["primary_b"].values() if p)
    tag_a, tag_b = f"A {va}", f"B {vb}"
    rows = [{"원인": k, "실행": tag_a, "문항": a[k]} for k in a] + [{"원인": k, "실행": tag_b, "문항": b[k]} for k in b]
    if not rows:
        return None
    return alt.Chart(pd.DataFrame(rows)).mark_bar().encode(
        y=alt.Y("원인:N", sort="-x", title=None, axis=alt.Axis(labelLimit=260)), x=alt.X("문항:Q", title="실패 문항 수 (주 원인)"),
        color=alt.Color("실행:N", scale=alt.Scale(range=["#94a3b8", "#7c3aed"]), legend=alt.Legend(orient="top", title=None)),
        yOffset="실행:N", tooltip=["원인", "실행", "문항"]).properties(height=alt.Step(14))


def render_findings(exp):
    if exp.get("primary"):
        p = exp["primary"]
        st.markdown(f':red-badge[주 원인] **{md(_label(p))}** ({STAGE_NAME.get(p["stage"], p["stage"])}) — {md(p["detail"])}')
    others = [f for f in exp.get("findings") or [] if f != exp.get("primary")]
    for f in others:
        tag = "원인" if f.get("causal") else "위험 신호"
        st.markdown(f'- :gray-badge[{tag}] {md(_label(f))} — {md(f["detail"])}')
    if not exp.get("findings"):
        st.caption("신호 없음")


def render_failures():
    sig = runs_signature()
    index = run_index(sig)
    if len(index) < 2:
        st.info("비교할 실행 기록이 두 개 이상 필요합니다 (runs/).")
        return
    files = [r["file"] for r in index]
    labels = {r["file"]: run_label(r) for r in index}
    last = index[-1]
    prev = next((r for r in reversed(index) if r["version"] != last["version"]), index[-2])
    c1, c2 = st.columns(2)
    fa = c1.selectbox("실행 A (전)", files, index=files.index(prev["file"]), format_func=labels.get, key="fx_a")
    fb = c2.selectbox("실행 B (후)", files, index=files.index(last["file"]), format_func=labels.get, key="fx_b")
    if fa == fb:
        st.warning("서로 다른 두 실행을 고르세요.")
        return
    cmp = compare_runs(fa, fb, sig)
    sa, sb = cmp["summary_a"], cmp["summary_b"]
    if cmp["version_a"] == cmp["version_b"]:
        st.caption("같은 버전의 반복 실행 — 통과가 바뀐 문항은 설계가 아니라 답변 생성의 흔들림이다 (노이즈 폭 확인용)")
    else:
        st.caption(f'켜진 플래그: {", ".join(cmp["flags"]) or "-"} · B 가 바꾼 것: {cmp["change_b"]}')
    changed = cmp["code_changes"]
    st.caption("코드 변경: " + ("기록 없음 (옛 실행)" if changed is None else (", ".join(changed) or "없음")))

    count = {k: sum(i["kind"] == k for i in cmp["items"]) for k in KIND_TEXT}
    cols = st.columns(6)
    cols[0].metric("고쳐짐", count["fixed"])
    cols[1].metric("깨짐", count["broken"])
    cols[2].metric("계속 실패", count["fail"])
    cols[3].metric("계속 통과", count["pass"])
    pa, pb = sa.get("pass_rate"), sb.get("pass_rate")
    cols[4].metric("정답률", "-" if pb is None else f"{pb:.0%}", None if pa is None or pb is None else f"{(pb - pa) * 100:+.0f}%p")
    la, lb = sa.get("latency_avg"), sb.get("latency_avg")
    cols[5].metric("평균지연", "-" if lb is None else f"{lb:.1f}s", None if la is None or lb is None else f"{lb - la:+.1f}s",
                   delta_color="inverse")
    nondet = [i["id"] for i in cmp["items"] if i["kind"] in ("fixed", "broken") and i["nondeterministic"]]
    if nondet:
        st.warning(f"입력(의도·도구·본 문서·action·개입 단계)이 같은데 결과가 바뀐 문항: {', '.join(nondet)} — 플래그 효과가 아니라 답변 생성의 변동")

    st.dataframe(item_table(cmp), hide_index=True, width="stretch")
    chart = cause_chart(cmp)
    if chart is not None:
        st.markdown("**실패 주 원인 분포** — 신호 기반 자동 분류 (상담 로그 사람 라벨과 83% 일치, 08_운영 5-2)")
        st.altair_chart(chart, width="stretch")

    st.subheader("문항 보기")
    items = sorted(cmp["items"], key=lambda i: (KIND_ORDER[i["kind"]], i["id"]))
    ids = [i["id"] for i in items]
    by_id = {i["id"]: i for i in items}
    rid = st.selectbox("문항", ids, format_func=lambda i: f'{i} · {KIND_TEXT[by_id[i]["kind"]]} · {ALL_CASES.get(i, {}).get("query", "")}',
                       key="fx_item")
    case = ALL_CASES.get(rid)
    if case:
        st.markdown(f'**질문** {md(case["query"])}  \n**함정** {md(case.get("trap") or "없음")}')
    st.caption(f'바뀐 곳: {by_id[rid]["why"]}')
    left, right = st.columns(2)
    for col, file, tag in ((left, fa, "A"), (right, fb, "B")):
        run = load_run(file, sig)
        row = next((r for r in run["rows"] if r["id"] == rid), None)
        with col:
            st.markdown(f"#### {tag} · {labels[file]}")
            if row is None:
                st.caption("이 실행에 없는 문항")
                continue
            view = view_from_row(row, run)
            render_answer(view)
            if row.get("missing"):
                st.markdown("누락 문구: " + " ".join(f"`{m}`" for m in row["missing"]))
            render_findings(explain(file, rid, sig))
            render_details(view, case, key=f"fx_{tag}")

    with st.expander("한 버전씩 보기 (--chain) — 어느 플래그에서 바뀌었나"):
        vids = list(dict.fromkeys(r["version"] for r in index))
        c1, c2 = st.columns(2)
        va = c1.selectbox("시작", vids, index=max(0, vids.index("v4") if "v4" in vids else 0), key="fx_ca")
        vb = c2.selectbox("끝", vids, index=len(vids) - 1, key="fx_cb")
        if st.toggle("계산하기 (버전 쌍마다 수 초)", key="fx_chain"):
            st.markdown(chain_report(va, vb, sig))


def latest_file(vid, index):
    """그 버전의 가장 최근 공개셋 실행 파일 이름 (없으면 None)"""
    files = [r["file"] for r in index if r["version"] == vid]
    return files[-1] if files else None
