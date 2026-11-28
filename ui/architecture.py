"""아키텍처 — 파이프라인 구성도(Graphviz DOT), LLM ↔ 코드 책임 분리, 조정 기록의 핵심 결정

구성도는 고른 버전의 플래그로 그린다: 이 버전에 없는 단계는 점선·흐리게. v0(RAG)·v1~v3(에이전트 루프)는 구조 자체가 다르다.
"""
import re

import pandas as pd
import streamlit as st

from core.trace import STAGES
from systems import VERSIONS
from ui.common import ROOT, STAGE_INFO, STAGE_NUM, version_flags, version_kind, version_stages

LOG = ROOT / "docs/improvement/00_메인_조정기록.md"
FILL = {"LLM": ("#ede9fe", "#7c3aed"), "코드": ("#f1f5f9", "#475569"), "데이터": ("#ecfccb", "#4d7c0f"),
        "사람": ("#fff7ed", "#c2410c"), "관측": ("#e0f2fe", "#0369a1")}

# 단계별 담당·이유 (표와 구성도 노드 설명). 설계 질문 번호: 00_BRIEF 1절
RESPONSIBILITY = [
    ("guard_in", "코드", "정규식·소유자 검증으로 인젝션·타인 주문·범위 밖을 막고 고정 응답 (막히면 LLM 0회)", "Q4"),
    ("intent", "LLM + 코드", "자연어 이해는 LLM(json_schema 다중 라벨), 주문 후보는 enum 으로 제한, 라벨 경계는 코드가 보정", "Q1"),
    ("target", "코드", "주문번호 추측 금지 · 세션 고객 소유 주문만 · 출처 우선순위(주문서 vs 택배사)", "Q2·Q4"),
    ("lookup", "코드", "의도별 고정 도구 순서 — v3→v4 전환으로 조회 누락 7문항 해결", "Q2"),
    ("rules", "코드", "취소·반품·교환 가능 여부와 기한·금액 계산. LLM 이 결론을 바꾸지 못함", "Q2"),
    ("escalate", "코드", "MAN-001 기준표 그대로 상담원 연결 코드·운영 시간 판단", "Q2"),
    ("search", "코드", "approved + 적용 기간 문서만, 의도·주문 데이터로 라우팅. internal 은 판단 기록용으로만", "Q3"),
    ("answer", "LLM", "문장 생성만 맡김 — 조회 결과·문서에 있는 사실만, 필수 사실은 생성 전에 알려 줌", "Q1"),
    ("verify", "코드 (+조건부 LLM)", "누락 사실은 템플릿 덧붙임(보정률 공개), 근거 없는 약속만 1회 재작성", "Q5"),
    ("guard_out", "코드", "개인정보 마스킹 · 내부 문서 원문 인용 차단 — 맨 마지막 방어선", "Q4"),
]
SHORT_OWNER = {"guard_in": "코드", "intent": "LLM+코드", "target": "코드", "lookup": "코드", "rules": "코드",
               "escalate": "코드", "search": "코드", "answer": "LLM", "verify": "코드(+LLM)", "guard_out": "코드"}
# 구성도 줄 묶음 — 위에서 아래로 한 줄씩 (본문 폭 430~700px 에서 읽히게 한 줄 최대 4개)
ROWS = [
    ("입력·이해", ["user", "guard_in", "intent"]),
    ("조회·판단", ["target", "lookup", "rules", "escalate"]),
    ("생성·검증", ["search", "answer", "verify"]),
    ("출력", ["guard_out", "reply", "obs"]),
]
# 데이터·상담원 — 맨 아래 줄. (노드, 라벨, 연결 단계)
DATA_NODES = [("orders", "주문·배송 API\n(모의 백엔드)", "lookup"), ("docs", "정책 문서·FAQ\n(승인·기간·공개범위)", "search"),
              ("agent", "상담원\n(MAN-002 연결·콜백)", "escalate")]
GRAPH_HEAD = ['  graph [fontname="sans-serif", fontsize=13, nodesep=0.35, ranksep=0.45, newrank=true];',
              '  node [fontname="sans-serif", fontsize=15, margin="0.16,0.08"];',
              '  edge [color="#94a3b8", arrowsize=0.8, penwidth=1.3];']


def _node(nid, label, kind, active=True):
    """DOT 노드 한 줄. 줄바꿈은 DOT 이스케이프(백슬래시 n)로 바꾼다"""
    fill, line = FILL[kind]
    style = "rounded,filled" + ("" if active else ",dashed")
    if not active:
        fill, line, label = "#ffffff", "#cbd5e1", label + "\n(이 버전 없음)"
    shape = {"데이터": "cylinder", "관측": "note"}.get(kind, "box")
    label = label.replace('"', "'").replace("\n", "\\n")
    return f'  {nid} [label="{label}", shape={shape}, style="{style}", fillcolor="{fill}", color="{line}", fontcolor="{"#94a3b8" if not active else "#0f172a"}"];'


def _cluster(name, idx, nodes):
    """한 줄 묶음: 점선 상자 + 같은 rank (TB 에서 rank=same = 같은 가로줄)"""
    return [f"  subgraph cluster_{idx} {{", f'    label="{name}"; labeljust=l; style="rounded,dashed"; color="#cbd5e1"; fontcolor="#64748b";',
            f'    {{ rank=same; {"; ".join(nodes)}; }}', "  }"]


def workflow_dot(vid=None):
    """v4~ Workflow: 10단계를 4줄 묶음으로 위→아래, 데이터·상담원은 맨 아래 줄. vid 가 없으면 '목표 구성'(모든 단계)"""
    has = version_stages(vid) if vid else {sid for sid, _ in STAGES}
    names = dict(STAGES)
    lines = ["digraph G {", "  rankdir=TB;"] + GRAPH_HEAD + [_node("user", "고객 채팅", "사람")]
    for sid, name in STAGES:
        kind = "LLM" if SHORT_OWNER[sid].startswith("LLM") else "코드"
        parts = STAGE_INFO.get(sid, ("-",))[0].split(" · ")
        area = next((p for p in parts if p[:1].isdigit()), parts[0])  # 'LLM · 7 성능' → '7 성능'
        lines.append(_node(sid, f"{STAGE_NUM[sid]} {name}\n{area} · {SHORT_OWNER[sid]}", kind, sid in has))
    lines.append(_node("reply", "답변 · action", "사람"))
    lines.append(_node("obs", "8 관측성\nspans → 점수판", "관측"))
    for i, (title, nodes) in enumerate(ROWS):
        lines += _cluster(title, i, nodes)
    flow = ["user"] + [sid for sid in names] + ["reply"]
    lines += [f"  {a} -> {b};" for a, b in zip(flow, flow[1:])]
    lines.append('  reply -> obs [style=dotted];')
    data = [nid for nid, _, _ in DATA_NODES]
    for nid, label, stage in DATA_NODES:
        lines.append(_node(nid, label, "사람" if nid == "agent" else "데이터", stage in has))
        lines.append(f'  {stage} -> {nid} [style=dashed, dir=both, constraint=false, color="#a3a3a3"];')
    lines += _cluster("시스템·지식", len(ROWS), data)
    lines.append(f"  {ROWS[-1][1][0]} -> {data[0]} [style=invis];")  # 데이터 줄을 맨 아래로
    lines.append("}")
    return "\n".join(lines)


def agent_dot():
    return "\n".join(["digraph G {", "  rankdir=TB;"] + GRAPH_HEAD + [
        _node("user", "고객 채팅", "사람"),
        _node("llm", "LLM\n도구 선택·순서·답변\n모두 판단 (최대 6회)", "LLM"),
        _node("tools", "도구 5~8개\n세션 고객 고정\n소유자 검증", "코드"),
        _node("orders", "주문·배송 데이터", "데이터"), _node("docs", "정책 문서", "데이터"),
        _node("reply", "답변", "사람"),
        "  { rank=same; llm; tools; }", "  { rank=same; orders; docs; }",
        '  user -> llm; llm -> tools [label=" 도구 요청"]; tools -> llm [label=" 결과"];',
        "  tools -> orders [style=dashed]; tools -> docs [style=dashed]; llm -> reply;", "}"])


def rag_dot():
    return "\n".join(["digraph G {", "  rankdir=TB;"] + GRAPH_HEAD + [
        _node("user", "고객 질문", "사람"), _node("search", "글자 겹침 검색\n상위 3개", "코드"),
        _node("docs", "정책 문서\n(상태 무관)", "데이터"), _node("llm", "LLM 1회 답변", "LLM"),
        _node("reply", "답변", "사람"), "  { rank=same; search; docs; }",
        "  user -> search -> llm -> reply; search -> docs [style=dashed];", "}"])


def pipeline_dot(vid=None):
    kind = version_kind(vid) if vid else "workflow"
    return {"rag": rag_dot, "agent": agent_dot}.get(kind, lambda: workflow_dot(vid))()


def responsibility_table(vid=None):
    has = version_stages(vid) if vid else None
    return pd.DataFrame([{"단계": f"{STAGE_NUM[sid]} {dict(STAGES)[sid]}", "맡는 쪽": who, "영역": STAGE_INFO[sid][0],
                          "왜": why, "설계 질문": q, **({"이 버전": "있음" if sid in has else "-"} if has is not None else {})}
                         for sid, who, why, q in RESPONSIBILITY])


def decisions_from_log(path=LOG):
    """조정 기록 2절의 'C번호' 결정을 (제목, 결정, 트레이드오프) 로 — 문서가 바뀌면 화면도 따라 바뀜"""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    out = []
    for block in re.split(r"\n(?=### )", text):
        m = re.match(r"### (C[\d\-]+)\.\s*(.+)", block)
        if not m:
            continue
        bullets = [b.strip()[2:] for b in block.splitlines()[1:] if b.strip().startswith("- ")]
        decision = next((b for b in bullets if b.startswith("**결정**")), bullets[0] if bullets else "")
        trade = next((b for b in bullets if b.startswith("트레이드오프")), "")
        out.append({"id": m.group(1), "title": m.group(2).strip(), "decision": decision.replace("**결정**: ", "").strip(),
                    "tradeoff": trade.replace("트레이드오프: ", "").strip()})
    return out


def render_architecture(default_vid):
    ids = list(VERSIONS)
    options = ["목표 구성"] + ids
    pick = st.selectbox("구성도 버전", options, index=options.index(default_vid) if default_vid in options else 0,
                        format_func=lambda v: v if v == "목표 구성" else f"{v} · {VERSIONS[v].title}", key="arch_v")
    vid = None if pick == "목표 구성" else pick
    st.graphviz_chart(pipeline_dot(vid), width="stretch")
    st.markdown(":violet-badge[LLM] 자연어 이해·문장 생성 &nbsp; :gray-badge[코드] 판단·계산·차단 (결정론) &nbsp; "
                ":green-badge[데이터] 시스템·지식 저장소 &nbsp; :blue-badge[관측] 트레이스·평가 &nbsp; 점선 노드 = 이 버전에 없는 단계")
    if vid:
        st.caption(f"{vid} 플래그: {', '.join(version_flags(vid)) or '없음'} — {VERSIONS[vid].change}")

    st.subheader("LLM ↔ 코드 책임 분리")
    st.dataframe(responsibility_table(vid if vid and version_kind(vid) == "workflow" else None), hide_index=True, width="stretch")
    st.caption("원칙: LLM 은 '이해와 표현'만, 사실·판단·권한은 코드가 정하고 이유를 트레이스에 남긴다. "
               "Q1 위임 범위 · Q2 결정론 로직 · Q3 정보 정확성·최신성 · Q4 안전한 시스템 접근 · Q5 검증")

    st.subheader("영역 간 핵심 결정 (조정 기록)")
    st.caption(f"출처: `{LOG.relative_to(ROOT).as_posix()}`")
    for d in decisions_from_log():
        with st.expander(f'{d["id"]} · {d["title"]}'):
            st.markdown(d["decision"] or "-")
            if d["tradeoff"]:
                st.markdown(f"**트레이드오프** {d['tradeoff']}")
