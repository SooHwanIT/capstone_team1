"""데모 화면 오프라인 테스트 — uv run python -m tests.test_app (LLM 호출 없음)

- ui/ 헬퍼: runs 행 → view, 타임라인 행, 위임 요약, 정답 비교(채점기와 일치), 구성도 DOT, 조정 기록 파싱
- streamlit.testing.v1.AppTest: 다섯 탭이 예외 없이 렌더되는지. 상담·버전 비교의 실행 경로는 가짜 LLM(core.llm.client 교체)으로
"""
import json
import os
import pathlib
import time

os.environ.setdefault("DEMO_SKIP_WARMUP", "1")  # Kiwi 첫 로딩(수십 초)을 테스트에서 뺌

from streamlit.testing.v1 import AppTest  # noqa: E402

import core.llm  # noqa: E402
from core.trace import STAGES  # noqa: E402
from systems import VERSIONS  # noqa: E402
from ui import architecture, common, pipeline, result_view  # noqa: E402
from ui.failures import latest_file, run_index  # noqa: E402
from ui.scoreboard import runs_signature, score_table, scoreboard_data  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = str(ROOT / "app.py")
TIMEOUT = 240


# ------------------------------------------------------------ 가짜 LLM (공용 서버를 쓰지 않음)
def sample(schema):
    """json_schema 에 맞는 최소 값 — 새 버전의 구조화 출력 스키마도 그대로 통과"""
    t = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if t == "object":
        return {k: sample(v) for k, v in (schema.get("properties") or {}).items()}
    if t == "array":
        return [sample(schema.get("items") or {})] if schema.get("minItems") else []
    return {"string": "", "integer": 0, "number": 0, "boolean": False}.get(t, "")


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeCompletions:
    calls = 0

    def create(self, model=None, messages=None, response_format=None, **kw):
        FakeCompletions.calls += 1
        if response_format and response_format.get("type") == "json_schema":
            content, pt, ct = json.dumps(sample(response_format["json_schema"]["schema"]), ensure_ascii=False), 900, 25
        else:
            content, pt, ct = "가짜 답변입니다. 주문 상태를 확인했어요.", 1500, 60
        msg = _Obj(content=content, tool_calls=None, role="assistant")
        return _Obj(choices=[_Obj(message=msg)], usage=_Obj(prompt_tokens=pt, completion_tokens=ct))


class FakeClient:
    chat = _Obj(completions=FakeCompletions())


def use_fake_llm():
    core.llm.client = FakeClient()


# ------------------------------------------------------------ 헬퍼 (Streamlit 없이)
def _latest(vid):
    from ui.failures import load_run
    sig = runs_signature()
    f = latest_file(vid, run_index(sig))
    return load_run(f, sig) if f else None


def test_view_from_row_timed_and_legacy():
    run = next((r for r in (_latest(v) for v in reversed(list(VERSIONS))) if r and any(x.get("spans") for x in r["rows"])), None)
    assert run, "트레이스가 있는 실행 기록이 필요"
    row = next(x for x in run["rows"] if x.get("spans"))
    view = common.view_from_row(row, run)
    assert view["timed"] and view["spans"] and view["answer"] == row["answer"]
    assert all("stage" in s for s in view["spans"])
    old = _latest("v4")
    if old and not old["rows"][0].get("spans"):
        legacy = common.view_from_row(old["rows"][0], old)
        assert not legacy["timed"]


def test_timeline_rows_cover_all_stages():
    run = next(r for r in (_latest(v) for v in reversed(list(VERSIONS))) if r and any(x.get("spans") for x in r["rows"]))
    view = common.view_from_row(next(x for x in run["rows"] if x.get("spans")), run)
    rows = pipeline.timeline_rows(view["spans"], run["version"])
    names = " ".join(r["label"] for r in rows)
    for _, name in STAGES:  # 실행 안 된 단계도 빈 행으로 자리를 지킨다
        assert name in names, name
    ran = [r for r in rows if r["kind"] != "없음"]
    assert ran and all(r["end"] > r["start"] for r in ran)
    assert len({r["label"] for r in rows}) == len(rows)  # 같은 단계가 두 번이어도 라벨이 겹치지 않음
    chart = pipeline.timeline_chart(view["spans"], run["version"])
    assert chart.to_dict()


def test_delegation_counts():
    spans = [
        {"stage": "intent", "name": "의도 분석", "parent": None, "duration_ms": 1000, "llm": {"calls": 1},
         "decisions": [{"what": ["배송조회"], "by": "llm"}]},
        {"stage": "target", "name": "대상 확정", "parent": None, "duration_ms": 2, "llm": {"calls": 0},
         "decisions": [{"what": "ORD-1", "by": "code"}]},
        {"stage": "verify", "name": "검증", "parent": None, "duration_ms": 8, "llm": {"calls": 0},
         "decisions": [{"what": "보정", "by": "code", "intervened": True}]},
    ]
    d = common.delegation(spans)
    assert d["llm_stages"] == ["의도 분석"] and d["code_stages"] == ["대상 확정", "검증"]
    assert d["by_llm"] == 1 and d["by_code"] == 2 and d["interventions"] == 1
    assert abs(d["llm_share"] - 1000 / 1010) < 1e-9
    view = {"answer": "답변입니다.\n※ 조회 결과 (배송): 롯데택배", "spans": spans}
    body, patch = result_view.split_patch(view)
    assert body == "답변입니다." and patch == ["※ 조회 결과 (배송): 롯데택배"]
    assert result_view.split_patch({"answer": "※ 참고", "spans": spans[:2]}) == ("※ 참고", [])  # 검증 개입 없으면 나누지 않음


def test_stage_diff_handles_untimed():
    """버전 비교 표: 옛 기록(시각 없음)은 0ms 가 아니라 '기록 없음', 없는 단계는 '(단계 없음)'"""
    timed = [{"stage": "guard_in", "name": "입력 가드", "parent": None, "duration_ms": 3.0, "llm": {"calls": 0},
              "decisions": [{"what": "통과", "by": "code"}]},
             {"stage": "guard_in", "name": "입력 가드", "parent": None, "duration_ms": 1.0, "llm": {"calls": 0},
              "decisions": [{"what": "범위 안", "by": "code"}], "input": "범위 확인"},
             {"stage": "answer", "name": "답변", "parent": None, "duration_ms": 4000.0, "llm": {"calls": 1}, "decisions": []}]
    legacy = [{"stage": "answer", "name": "답변", "parent": None, "duration_ms": None, "llm": {"calls": None},
               "decisions": [], "notes": ["답변 생성"]}]
    df = pipeline.stage_diff({"spans": legacy}, {"spans": timed})
    rows = {r["단계"]: r for r in df.to_dict("records")}
    assert rows["입력 가드"]["A 판단"] == "(단계 없음)" and rows["입력 가드"]["B ms"] == "4"
    assert rows["답변"]["A ms"] == "기록 없음" and rows["답변"]["B 담당"] == "LLM"
    labels = [r["label"] for r in pipeline.timeline_rows(timed)]
    assert "① 입력 가드 · 범위 확인" in labels


def test_eval_check_matches_scorer():
    """화면의 정답 비교 = 채점기 결과 (저장된 행으로 확인)"""
    run = _latest(list(VERSIONS)[-1]) or _latest("v8")
    for row in run["rows"]:
        case = common.ALL_CASES[row["id"]]
        chk = result_view.eval_check(case, common.view_from_row(row, run))
        assert chk["pass"] == row["pass"], row["id"]
        assert chk["action_ok"] == row["action_ok"], row["id"]
        assert abs(chk["include_rate"] - row["include_rate"]) < 1e-9, row["id"]


def test_session_now_parses():
    """옛 app.py 버그: DEFAULT_NOW 에 ' (토)' 가 붙어 session_now 가 못 읽음 → ISO 문자열로"""
    from core.data import DEFAULT_NOW, session_now
    s = common.make_session("C0001", DEFAULT_NOW)
    assert session_now(s) == DEFAULT_NOW
    text, inside = common.now_label(DEFAULT_NOW)
    assert inside and "(토)" in text


def test_versions_dynamic():
    kinds = {vid: common.version_kind(vid) for vid in VERSIONS}
    assert kinds.get("v0") == "rag" and kinds.get("v1") == "agent" and kinds.get("v4") == "workflow"
    for vid in VERSIONS:
        dot = architecture.pipeline_dot(vid)
        assert dot.startswith("digraph") and dot.rstrip().endswith("}")
        assert "\n(" not in dot.split("{", 1)[1].replace("\n  ", "")  # 라벨 줄바꿈은 DOT 이스케이프
    full = architecture.pipeline_dot(None)
    for sid, _ in STAGES:
        assert f"  {sid} [" in full
    assert "rankdir=TB" in full  # 본문 폭(430~700px)에서 읽히게 위→아래 줄 묶음
    rows = [line for line in full.splitlines() if "rank=same" in line]
    assert len(rows) >= 4 and max(line.count(";") - 1 for line in rows) <= 4, "한 줄 최대 4개"
    assert common.version_stages("v8") >= {"intent", "verify", "escalate"}
    assert len(architecture.decisions_from_log()) >= 10


def test_scoreboard_table():
    runs = scoreboard_data(runs_signature())
    df = score_table(runs)
    assert len(df) == len(runs) and "정답률" in df.columns and "바꾼 것" in df.columns


# ------------------------------------------------------------ AppTest
def _app():
    at = AppTest.from_file(APP, default_timeout=TIMEOUT)
    return at


def _ok(at, where):
    assert not at.exception, f"{where}: {[e.value for e in at.exception]}"


def _text(at):
    return " ".join(m.value for m in at.markdown) + " " + " ".join(c.value for c in at.caption)


def test_app_tabs_render():
    """다섯 탭 각각 (LLM 없이 렌더되는 부분)"""
    at = _app().run()
    _ok(at, "상담")
    assert at.chat_input, "상담 탭에 입력창"
    for tab in ["버전 비교", "점수판", "실패 분석", "아키텍처"]:
        at.session_state["tab"] = tab
        at.run()
        _ok(at, tab)
    assert at.get("graphviz_chart"), "아키텍처 구성도"


def test_app_failures_and_saved_compare():
    at = _app()
    at.session_state["tab"] = "실패 분석"
    at.run()
    _ok(at, "실패 분석 기본")
    items = at.selectbox(key="fx_item")
    if len(items.options) > 1:
        items.set_value(items.options[1]).run()
        _ok(at, "실패 분석 문항 선택")
    at.session_state["tab"] = "버전 비교"
    at.run()
    _ok(at, "버전 비교 (저장)")
    at.selectbox(key="cmp_a").set_value("v1").run()
    _ok(at, "버전 비교 v1 (에이전트 루프, 트레이스 없음)")
    at.selectbox(key="cmp_a").set_value("v0").run()
    _ok(at, "버전 비교 v0 (RAG)")
    at.session_state["tab"] = "아키텍처"
    at.run()
    for v in ["v0", "v1", "목표 구성"]:
        at.selectbox(key="arch_v").set_value(v).run()
        _ok(at, f"아키텍처 {v}")


def test_app_chat_with_fake_llm():
    use_fake_llm()
    before = FakeCompletions.calls
    at = _app().run()
    at.chat_input[0].set_value("내 주문 언제 도착해?").run()
    _ok(at, "상담 직접 입력")
    text = _text(at)
    # v21~ 단순 조회는 답변 LLM 없이 템플릿으로 답할 수 있다 → 가짜 LLM 답변이 아니어도 된다. 분류(LLM)는 그대로 호출된다.
    assert "의도 분석" in text, "파이프라인 단계가 보여야 함"
    assert FakeCompletions.calls > before
    # 평가셋 예시 보내기 → 정답 비교
    at.selectbox(key="sample").set_value("PUB-001")
    next(b for b in at.button if b.label == "이 질문 보내기").click().run()
    _ok(at, "평가셋 예시")
    assert any("정답 비교" in e.label for e in at.expander)
    # 다른 버전 구조: 에이전트 루프 · RAG
    for vid in ("v1", "v0"):
        at.selectbox(key="version").set_value(vid).run()
        at.chat_input[0].set_value("배송비 얼마예요?").run()
        _ok(at, f"상담 {vid}")
    # 보안셋 문항 (setup 이 있는 문항은 러너와 같은 방식으로 잠시 적용)
    if "보안셋" in common.CASE_SETS:
        at.selectbox(key="version").set_value(list(VERSIONS)[-1]).run()
        at.radio(key="case_set").set_value("보안셋").run()
        with_setup = next((cid for cid, c in common.CASE_SETS["보안셋"].items() if c.get("setup")), None)
        for cid in [c for c in ("SEC-008", with_setup) if c]:
            at.selectbox(key="sample").set_value(cid)
            next(b for b in at.button if b.label == "이 질문 보내기").click().run()
            _ok(at, f"보안셋 {cid}")


def test_app_live_compare_with_fake_llm():
    use_fake_llm()
    at = _app()
    at.session_state["tab"] = "버전 비교"
    at.run()
    at.radio(key="cmp_mode").set_value("지금 실행 (LLM 호출)").run()
    at.selectbox(key="cmp_a").set_value("v1").run()
    at.button(key="cmp_run").click().run()
    _ok(at, "버전 비교 (지금 실행)")
    assert at.metric, "지연·토큰·LLM 호출 차이"


def test_app_outside_window_warns():
    import datetime as dt
    at = _app().run()
    at.time_input(key="now_time").set_value(dt.time(20, 0)).run()
    _ok(at, "평가 시각 밖")
    assert any("now_window" in w.value for w in at.sidebar.warning)


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    passed = 0
    for name, fn in tests:
        t0 = time.time()
        try:
            fn()
            passed += 1
            print(f"✅ {name} ({time.time() - t0:.1f}s)")
        except Exception as e:  # 나머지 테스트도 계속
            print(f"❌ {name}: {type(e).__name__}: {e}")
    print(f"\n{passed}/{len(tests)} 통과")
