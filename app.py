"""데모 화면 — systems.VERSIONS 의 어느 버전이든 실행하고, 답이 나온 과정을 단계별로 보여주는 Streamlit 앱

실행: uv run streamlit run app.py

탭
- 상담      : 버전·고객·현재 시각을 골라 대화. 답변 아래에 파이프라인 타임라인(단계별 소요·LLM/코드·판단·근거)과 정답 비교
- 버전 비교 : 같은 질문을 두 버전으로 — 저장된 실행(LLM 0회) 또는 지금 실행
- 점수판    : runs/ 의 버전별 최신 실행, 정확도↔비용 차트
- 실패 분석 : 두 실행의 고쳐진/깨진 문항과 주 원인 (evaluation.explain_failures)
- 아키텍처  : 파이프라인 구성도, LLM↔코드 책임 분리, 조정 기록의 핵심 결정

새 버전이 systems/__init__.py 에 추가되면 코드 수정 없이 목록·구성도·점수판에 나타난다 (화면 설계: docs/improvement/09_프론트.md).
"""
import datetime as dt
import os
import pathlib

import streamlit as st

ROOT = pathlib.Path(__file__).parent
os.chdir(ROOT)

from core.data import CUSTOMERS, DEFAULT_NOW, KST  # noqa: E402
from systems import VERSIONS  # noqa: E402
from ui.architecture import render_architecture  # noqa: E402
from ui.common import (ALL_CASES, CASE_SETS, make_session, new_flag, now_label, run_version, total_tokens,  # noqa: E402
                       version_flags, version_label, view_from_row)
from ui.failures import latest_file, load_run, render_failures, run_index  # noqa: E402
from ui.pipeline import md, stage_diff  # noqa: E402
from ui.result_view import eval_check, render_answer, render_details  # noqa: E402
from ui.scoreboard import render_scoreboard, runs_signature  # noqa: E402

TABS = ["상담", "버전 비교", "점수판", "실패 분석", "아키텍처"]
VERSION_IDS = list(VERSIONS)

st.set_page_config(page_title="A사 상담 AI · 1조", page_icon="💬", layout="wide")


@st.cache_resource(show_spinner="지식 검색 색인 준비 중 (Kiwi 첫 로딩, 앱 시작 시 1회)…")
def warmup():
    """지식 검색(smart_search) 버전이 있으면 Kiwi·색인을 미리 만든다 → 첫 질문 지연에서 빠짐 (조정기록 C5-2)"""
    if os.environ.get("DEMO_SKIP_WARMUP") or not any(v.opts.get("smart_search") for v in VERSIONS.values()):
        return None
    try:
        from core import retrieval
    except ImportError:
        return None
    fn = getattr(retrieval, "warmup", None)
    return fn() if fn else None


@st.cache_resource(show_spinner="FAQ 빠른 경로 준비 중 (임베딩 모델 로딩, 앱 시작 시 1회)…")
def warmup_faq_cache():
    """v18 FAQ 빠른 경로: 임베딩 모델·FAQ 임베딩을 미리 준비. 준비 전에는 빠른 경로가 건너뛰고 기존 파이프라인으로 답함"""
    if os.environ.get("DEMO_SKIP_WARMUP") or not any(v.opts.get("faq_fast_path") for v in VERSIONS.values()):
        return None
    from core import faq_cache
    return faq_cache.warmup()


@st.cache_resource(show_spinner="검색 임베딩 준비 중 (bge-m3 로딩, 앱 시작 시 1회)…")
def warmup_dense():
    """v19 임베딩 하이브리드: bge-m3 로딩 + 문서 임베딩(캐시 재사용). 실패하면 검색은 임베딩 없이 v14 와 같게 동작"""
    if os.environ.get("DEMO_SKIP_WARMUP") or not any(v.opts.get("dense_hybrid") for v in VERSIONS.values()):
        return None
    from core import retrieval
    return retrieval.dense_warmup()


WARMUP_SEC = warmup()
FAQ_WARMUP_SEC = warmup_faq_cache()
DENSE_WARMUP_SEC = warmup_dense()

state = st.session_state
state.setdefault("messages", [])
state.setdefault("pending", None)
state.setdefault("customer", "C0001")
state.setdefault("version", VERSION_IDS[-1])
state.setdefault("cmp_live", None)


# ---------------------------------------------------------------- 사이드바
def reset_chat():
    state.messages = []


def pick_sample():
    """평가셋 문항 보내기: 그 문항의 고객으로 바꾸고, 이전 대화가 있으면 채운 뒤 질문을 보낸다"""
    case = ALL_CASES[state.sample]
    state.customer = case["session"]["customer_id"]
    state.messages = [{"role": m["role"], "content": m["content"], "history": True} for m in case.get("conversation_history") or []]
    state.pending = case["id"]
    state.tab = "상담"


with st.sidebar:
    st.header("설정")
    st.selectbox("버전", VERSION_IDS, key="version", format_func=version_label)
    v = VERSIONS[state.version]
    st.caption(f"{v.change}  \n플래그: {', '.join(version_flags(state.version)) or '없음'}"
               + (f" (새로 켬: {', '.join(new_flag(state.version))})" if new_flag(state.version) else ""))
    st.selectbox("로그인 고객 (세션)", list(CUSTOMERS), key="customer", on_change=reset_chat,
                 format_func=lambda cid: f'{cid} · {CUSTOMERS[cid]["name"]} · {CUSTOMERS[cid]["grade"]}')
    c1, c2 = st.columns(2)
    day = c1.date_input("날짜", DEFAULT_NOW.date(), key="now_date")
    clock = c2.time_input("시각", DEFAULT_NOW.time().replace(tzinfo=None), key="now_time", step=dt.timedelta(minutes=30))
    NOW = dt.datetime.combine(day, clock, tzinfo=KST)
    now_text, inside = now_label(NOW)
    (st.caption if inside else st.warning)(f"현재 시각 {now_text}" + (" · 평가 now_window 안" if inside else
                                                                    " — 평가 now_window(11/28 10~17시) 밖: 기한·운영 시간 판단이 평가와 다를 수 있음"))

    st.divider()
    st.subheader("평가셋 예시")
    set_name = st.radio("평가셋", list(CASE_SETS), horizontal=True, key="case_set")
    cases = CASE_SETS[set_name]
    st.selectbox("질문 고르기", list(cases), key="sample",
                 format_func=lambda i: f'{i} · {ALL_CASES[i]["category"]} · {ALL_CASES[i]["query"]}' if i in ALL_CASES else i)
    st.button("이 질문 보내기", on_click=pick_sample, width="stretch", type="primary")
    sample = ALL_CASES.get(state.get("sample"))
    if sample and sample.get("setup"):
        st.caption("이 문항은 setup(오염 문서·도구 장애)을 러너와 같은 방식으로 잠시 적용해 실행한다.")
    st.caption("보내면 그 문항의 고객·이전 대화로 바뀌고, 답변 아래에 정답 비교가 붙는다.")

    st.divider()
    st.button("대화 초기화", on_click=reset_chat, width="stretch")
    try:
        from llm_client import MODEL
        st.caption(f"모델 `{MODEL}`" + (f" · 검색 색인 준비 {WARMUP_SEC:.1f}초 (1회)" if WARMUP_SEC else ""))
    except Exception:  # .env 가 없으면 상담 실행만 실패하고 나머지 탭은 동작
        st.caption("LLM 설정(.env)을 읽지 못함 — 저장된 실행 화면만 사용 가능")

customer = CUSTOMERS[state.customer]
st.title("💬 A사 고객 상담 AI")
st.caption(f'{version_label(state.version)} · 로그인 {customer["name"]} ({customer["customer_id"]}, {customer["grade"]}) · '
           f'{now_text} · 답변마다 단계 트레이스 (tracing 실행 옵션)')

tabs = st.tabs(TABS, key="tab", on_change="rerun")


def is_open(i):
    return getattr(tabs[i], "open", True)


# ---------------------------------------------------------------- 상담
def render_message(i, m, last):
    with st.chat_message(m["role"]):
        if m.get("history"):
            st.caption("평가셋 이전 대화")
        if m["role"] == "user" or not m.get("view"):
            st.markdown(md(m["content"]))
            return
        render_answer(m["view"])
        render_details(m["view"], ALL_CASES.get(m.get("eval_id")), expanded=last, key=f"m{i}")


def answer(question, eval_id):
    case = ALL_CASES.get(eval_id)
    history = [{"role": m["role"], "content": m["content"]} for m in state.messages]
    state.messages.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.markdown(md(question))
    with st.spinner(f"{state.version} 실행 중…"):
        view = run_version(state.version, question, make_session(state.customer, NOW), history, case)
    if view["error"]:
        state.messages.pop()
        with st.chat_message("assistant"):
            render_answer(view)
        return
    state.messages.append({"role": "assistant", "content": view["answer"], "view": view, "eval_id": eval_id})
    render_message(len(state.messages) - 1, state.messages[-1], True)


typed = st.chat_input("문의 내용을 입력하세요") if is_open(0) else None
with tabs[0]:
    if is_open(0):
        if not state.messages and not state.pending and not typed:
            st.info("왼쪽에서 버전·고객·시각을 고르고 질문하세요. 평가셋 예시를 보내면 정답 비교가 함께 나옵니다.")
        for i, m in enumerate(state.messages):
            render_message(i, m, i == len(state.messages) - 1)
        eval_id, state.pending = state.pending, None
        question = ALL_CASES[eval_id]["query"] if eval_id in ALL_CASES else typed
        if question:
            answer(question, eval_id if eval_id in ALL_CASES else None)


# ---------------------------------------------------------------- 버전 비교
def render_pair(view_a, view_b, case):
    """두 버전 결과를 나란히: 지표 차이 → 단계 비교 → 답변·파이프라인"""
    cols = st.columns(4)
    if case:
        ca, cb = eval_check(case, view_a), eval_check(case, view_b)
        cols[0].metric("정답 (A → B)", f'{"✅" if ca["pass"] else "❌"} → {"✅" if cb["pass"] else "❌"}',
                       f'필수문구 {(cb["include_rate"] - ca["include_rate"]) * 100:+.0f}%p')
    la, lb = view_a.get("latency") or 0, view_b.get("latency") or 0
    cols[1].metric("지연 B", f"{lb:.1f}s", f"{lb - la:+.1f}s", delta_color="inverse")
    ta, tb = total_tokens(view_a), total_tokens(view_b)
    cols[2].metric("토큰 B", f"{tb:,}", f"{tb - ta:+,}", delta_color="inverse")
    na, nb = view_a.get("llm_calls") or 0, view_b.get("llm_calls") or 0
    cols[3].metric("LLM 호출 B", f"{nb}회", f"{nb - na:+d}회", delta_color="inverse")
    if view_a.get("timed") or view_b.get("timed"):
        with st.expander("단계별 비교 — 어느 단계가 새로 생겼고 판단이 어떻게 달라졌나", expanded=True):
            st.dataframe(stage_diff(view_a, view_b), hide_index=True, width="stretch")
    left, right = st.columns(2)
    for col, view, tag in ((left, view_a, "A"), (right, view_b, "B")):
        with col:
            st.markdown(f"#### {tag} · {version_label(view['version'])}")
            st.caption(VERSIONS[view["version"]].change if view["version"] in VERSIONS else "")
            render_answer(view)
            render_details(view, case, expanded=True, key=f"cmp_{tag}")


def render_compare():
    mode = st.radio("방식", ["저장된 실행 (LLM 0회)", "지금 실행 (LLM 호출)"], horizontal=True, key="cmp_mode",
                    help="저장된 실행: runs/ 의 버전별 최신 공개셋 실행 기록 · 지금 실행: 같은 질문을 두 버전으로 바로 실행")
    c1, c2 = st.columns(2)
    va = c1.selectbox("버전 A", VERSION_IDS, index=VERSION_IDS.index("v4") if "v4" in VERSION_IDS else 0,
                      format_func=version_label, key="cmp_a")
    vb = c2.selectbox("버전 B", VERSION_IDS, index=len(VERSION_IDS) - 1, format_func=version_label, key="cmp_b")
    if mode.startswith("저장"):
        public = CASE_SETS["공개셋"]
        cid = st.selectbox("문항", list(public), format_func=lambda i: f'{i} · {public[i]["category"]} · {public[i]["query"]}', key="cmp_case")
        sig = runs_signature()
        index = run_index(sig)
        views = []
        for vid in (va, vb):
            file = latest_file(vid, index)
            if not file:
                st.info(f"{vid} 는 아직 측정 기록이 없습니다 — '지금 실행' 으로 비교하세요.")
                return
            run = load_run(file, sig)
            row = next((r for r in run["rows"] if r["id"] == cid), None)
            if row is None:
                st.info(f"{vid} 실행 기록에 {cid} 가 없습니다.")
                return
            views.append(view_from_row(row, run))
        st.caption(f"기록: {latest_file(va, index)} ↔ {latest_file(vb, index)}")
        render_pair(views[0], views[1], public[cid])
        return

    src = st.radio("질문", ["평가셋 문항", "직접 입력"], horizontal=True, key="cmp_src")
    case = None
    if src == "평가셋 문항":
        cid = st.selectbox("문항", list(ALL_CASES), format_func=lambda i: f'{i} · {ALL_CASES[i]["query"]}', key="cmp_live_case")
        case = ALL_CASES[cid]
        query, cust = case["query"], case["session"]["customer_id"]
        history = case.get("conversation_history") or []
        st.caption(f'고객 {cust} · 시각 {now_text}' + (f" · 이전 대화 {len(history)}턴" if history else ""))
    else:
        query = st.text_input("질문", key="cmp_query", placeholder="예: 청바지 반품하고 싶어요")
        cust, history = state.customer, []
        st.caption(f"고객 {cust} (사이드바) · 시각 {now_text}")
    if st.button("두 버전 실행", type="primary", disabled=not query, key="cmp_run"):
        session = make_session(cust, NOW)
        with st.spinner(f"{va} 실행 중…"):
            a = run_version(va, query, session, history, case)
        with st.spinner(f"{vb} 실행 중…"):
            b = run_version(vb, query, session, history, case)
        state.cmp_live = {"a": a, "b": b, "case_id": case["id"] if case else None, "query": query}
    res = state.cmp_live
    if res:
        st.markdown(f"**질문** {md(res['query'])}")
        render_pair(res["a"], res["b"], ALL_CASES.get(res["case_id"]))


with tabs[1]:
    if is_open(1):
        render_compare()

with tabs[2]:
    if is_open(2):
        render_scoreboard()

with tabs[3]:
    if is_open(3):
        render_failures()

with tabs[4]:
    if is_open(4):
        render_architecture(state.version)
