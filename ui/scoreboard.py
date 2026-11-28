"""점수판 — runs/ 의 버전별 최신 실행(evaluation.run_eval.latest_runs)과 정확도↔비용 트레이드오프

열은 evaluation.scoring.COLUMNS 를 그대로 읽는다 → 러너가 열(위험문장·보정률 등)을 늘리면 화면도 따라 늘어난다.
"""
import altair as alt
import pandas as pd
import streamlit as st

from core.trace import STAGES
from evaluation import run_eval
from evaluation.scoring import COLUMNS, fmt
from systems import VERSIONS
from ui.common import RUNS, new_flag

TITLE = {k: t for k, t, _ in COLUMNS}
KIND = {k: f for k, _, f in COLUMNS}
QUALITY = [k for k, _, f in COLUMNS if f == "pct"]
COST = [k for k in ("latency_avg", "latency_p95", "tokens_avg", "llm_calls_avg") if k in TITLE]
STAGE_ORDER = [name for _, name in STAGES]


def runs_signature(folder=RUNS, pattern="v*_*.json"):
    """캐시 키: 실행 파일 이름·수정 시각 (새 실행이 생기면 다시 읽음). pattern='*/v*_*.json' 이면 하위 셋 폴더"""
    if not folder.exists():
        return ()
    return tuple(sorted((p.as_posix(), p.stat().st_mtime) for p in folder.glob(pattern)))


def stage_latency(run):
    """문항 평균 단계별 소요(ms) — spans 가 있는 실행만"""
    rows = [r for r in run.get("rows") or [] if r.get("spans")]
    acc = {}
    for r in rows:
        for s in r["spans"].get("spans") or []:
            if not s.get("parent"):
                acc[s["name"]] = acc.get(s["name"], 0) + (s.get("duration_ms") or 0)
    return {k: v / len(rows) for k, v in acc.items()} if rows else {}


def brief_run(run):
    return {"version": run["version"], "title": run.get("title", ""), "change": run.get("change", ""),
            "run_at": run.get("run_at", ""), "fingerprint": (run.get("fingerprint") or {}).get("code"),
            "model": run.get("model"), "summary": run.get("summary") or {}, "stage_ms": stage_latency(run)}


@st.cache_data(show_spinner="점수판 읽는 중…")
def scoreboard_data(sig):
    """버전별 최신 공개셋 실행 요약 (rows 는 버리고 단계 평균만 남김)"""
    return [brief_run(r) for r in run_eval.latest_runs()]


def _latest_in(folder):
    import json
    latest = {}
    for p in sorted(folder.glob("v*_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        latest[data["version"]] = data
    order = list(VERSIONS)
    return [brief_run(latest[v]) for v in sorted(latest, key=lambda v: order.index(v) if v in order else 99)]


@st.cache_data(show_spinner=False)
def other_sets(sig):
    """runs/<셋 이름>/ (보안셋 등 공개셋이 아닌 평가셋) — 점수판과 섞지 않고 따로 보여줌"""
    out = {}
    for folder in sorted(p for p in RUNS.iterdir() if p.is_dir() and p.name != "traces") if RUNS.exists() else []:
        runs = _latest_in(folder)
        if runs:
            out[folder.name] = runs
    return out


def score_table(runs):
    """화면 표: 버전 · 바꾼 것 · 지표(형식 적용) · 앞 버전 대비 · 실행 정보"""
    rows, prev = [], None
    for r in runs:
        s = r["summary"]
        row = {"버전": f'{r["version"]} {r["title"]}', "바꾼 것": r["change"]}
        row |= {t: fmt(s.get(k), f) for k, t, f in COLUMNS}
        if prev and s.get("pass_rate") is not None and prev.get("pass_rate") is not None:
            row["Δ정답률"] = f'{(s["pass_rate"] - prev["pass_rate"]) * 100:+.0f}%p'
            row["Δ지연"] = f'{(s.get("latency_avg") or 0) - (prev.get("latency_avg") or 0):+.1f}s'
        else:
            row["Δ정답률"], row["Δ지연"] = "", ""
        row["실행"] = r["run_at"]
        row["코드"] = r["fingerprint"] or "-"
        rows.append(row)
        prev = s
    return pd.DataFrame(rows)


def metric_frame(runs):
    rows = []
    for i, r in enumerate(runs):
        s = r["summary"]
        rows.append({"버전": r["version"], "순서": i, "제목": r["title"], **{TITLE[k]: s.get(k) for k in TITLE}})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- 차트
def tradeoff_chart(df, x_key, y_key):
    x, y = TITLE[x_key], TITLE[y_key]
    pct = KIND[y_key] == "pct"
    top = min(1.0, (df[y].max() or 0) + 0.08) if pct else None
    base = alt.Chart(df).encode(
        x=alt.X(f"{x}:Q", title=x, scale=alt.Scale(zero=False, padding=20)),
        y=alt.Y(f"{y}:Q", title=y, axis=alt.Axis(format="%") if pct else alt.Axis(),
                scale=alt.Scale(domain=[0, top]) if pct else alt.Scale(zero=False, padding=20)))
    path = base.mark_line(color="#94a3b8", strokeDash=[4, 3]).encode(order="순서:Q")
    size = TITLE.get("tokens_avg")
    pts = base.mark_circle(opacity=0.85, color="#7c3aed").encode(
        size=alt.Size(f"{size}:Q", title=size, scale=alt.Scale(range=[60, 600])) if size else alt.value(120),
        tooltip=["버전", "제목"] + [alt.Tooltip(f"{TITLE[k]}:Q", format=".0%" if KIND[k] == "pct" else ",.1f")
                                 for k in [y_key, x_key] + COST if k in TITLE])
    text = base.mark_text(dy=-16, fontSize=12, fontWeight="bold", color="#8b5cf6").encode(text="버전:N")
    return (path + pts + text).properties(height=380)


def quality_chart(df, keys):
    cols = [TITLE[k] for k in keys]
    long = df.melt(id_vars=["버전", "순서"], value_vars=cols, var_name="지표", value_name="값").dropna()
    order = list(df["버전"])
    return alt.Chart(long).mark_line(point=True).encode(
        x=alt.X("버전:N", sort=order, title=None, axis=alt.Axis(labelAngle=0)),
        y=alt.Y("값:Q", axis=alt.Axis(format="%"), title=None, scale=alt.Scale(domain=[0, 1])),
        color=alt.Color("지표:N", legend=alt.Legend(orient="top", title=None)),
        tooltip=["버전", "지표", alt.Tooltip("값:Q", format=".0%")]).properties(height=280)


def cost_chart(df, key):
    order = list(df["버전"])
    t = TITLE[key]
    return alt.Chart(df).mark_bar(color="#64748b", cornerRadiusEnd=3).encode(
        x=alt.X("버전:N", sort=order, title=None, axis=alt.Axis(labelAngle=0)), y=alt.Y(f"{t}:Q", title=t),
        tooltip=["버전", alt.Tooltip(f"{t}:Q", format=",.1f")]).properties(height=220)


def stage_chart(runs):
    """버전별 문항 평균 단계 소요 — 누적 가로 막대 (단계 순서대로 쌓음)"""
    names = {n for r in runs for n in r["stage_ms"]}
    if not names:
        return None
    stage_order = [n for n in STAGE_ORDER if n in names] + sorted(names - set(STAGE_ORDER))
    rows = [{"ver": r["version"], "stage": name, "sec": ms / 1000, "rank": stage_order.index(name)}
            for r in runs for name, ms in r["stage_ms"].items()]
    order = [r["version"] for r in runs if r["stage_ms"]]
    return alt.Chart(pd.DataFrame(rows)).mark_bar().encode(
        y=alt.Y("ver:N", sort=order, title=None), x=alt.X("sec:Q", stack="zero", title="문항 평균 소요 (초)"),
        color=alt.Color("stage:N", sort=stage_order, title=None, legend=alt.Legend(orient="top", columns=5)),
        order=alt.Order("rank:Q"),
        tooltip=[alt.Tooltip("ver:N", title="버전"), alt.Tooltip("stage:N", title="단계"),
                 alt.Tooltip("sec:Q", title="초", format=".2f")]).properties(height=alt.Step(36))


# ---------------------------------------------------------------- 그리기
def lineage_table(runs):
    measured = {r["version"]: r["run_at"] for r in runs}
    return pd.DataFrame([{"버전": vid, "제목": v.title, "바꾼 것 (앞 버전 대비 한 가지)": v.change,
                          "새 플래그": ", ".join(new_flag(vid)) or "-", "최신 측정": measured.get(vid, "측정 전")}
                         for vid, v in VERSIONS.items()])


def render_scoreboard():
    runs = scoreboard_data(runs_signature())
    if not runs:
        st.info("runs/ 에 실행 기록이 없습니다. `uv run python -m evaluation.run_eval <버전>` 으로 측정하세요.")
        return
    n = runs[-1]["summary"].get("n")
    st.caption(f"공개 평가셋 {n}문항 · 버전별 최신 전체 실행 (`run_eval.latest_runs`) · 노이즈 기준(C12): 정답률 1문항(3%p)부터 의미, "
               "필수문구 ±2%p · 지연 ±1.2s 안쪽은 효과로 보지 않음")
    st.dataframe(score_table(runs), hide_index=True, width="stretch")

    df = metric_frame(runs)
    st.subheader("정확도 ↔ 비용")
    c1, c2 = st.columns(2)
    y_key = c1.selectbox("세로축 (정확도)", QUALITY, format_func=TITLE.get, key="sb_y")
    x_key = c2.selectbox("가로축 (비용)", COST, format_func=TITLE.get, key="sb_x")
    st.altair_chart(tradeoff_chart(df, x_key, y_key), width="stretch")
    st.caption("점선 = 버전 순서. 점 크기 = 평균토큰. 채택 기준(7번·조정기록): 지연 +1초당 정답 +1문항 또는 필수문구 +3%p")

    left, right = st.columns([3, 2])
    with left:
        default = [k for k in QUALITY if k in ("pass_rate", "include_rate", "action_acc") or "보정" in TITLE[k]]
        keys = st.multiselect("정확도 지표", QUALITY, default=default, format_func=TITLE.get, key="sb_q")
        if keys:
            st.altair_chart(quality_chart(df, keys), width="stretch")
    with right:
        for key in [k for k in ("latency_avg", "tokens_avg") if k in TITLE]:
            st.altair_chart(cost_chart(df, key), width="stretch")

    chart = stage_chart(runs)
    if chart is not None:
        st.subheader("단계별 소요 (트레이스가 있는 실행)")
        st.altair_chart(chart, width="stretch")
        st.caption("어디서 시간이 드는가 — 답변(LLM 디코드)이 지배하고, 코드 단계는 합쳐도 수 ms")

    for name, set_runs in other_sets(runs_signature(pattern="*/v*_*.json")).items():
        st.subheader(f"다른 평가셋 · {name}")
        st.caption("점수판(공개셋)과 섞지 않는다 — runs/<셋 이름>/")
        st.dataframe(score_table(set_runs), hide_index=True, width="stretch")

    with st.expander("버전 계보 — 한 버전 = 플래그 하나 (systems.VERSIONS)"):
        st.dataframe(lineage_table(runs), hide_index=True, width="stretch")
