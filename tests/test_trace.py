"""운영(트레이스 · 실패 원인 설명) 오프라인 테스트 — uv run python -m tests.test_trace (LLM 호출 없음)"""
import json

from core.data import ORDERS, SHIPMENTS, load_json, session_now
from core.result import Result
from core.tools import ToolBox, korean_date
from core.trace import STAGES, Tracer, acting_stages, basis_item, code_fingerprint, legacy_spans
from evaluation import explain_failures as ef
from evaluation.scoring import match_tools


class FakeClock:
    """호출할 때마다 step 초씩 흐르는 시계 (소요 시간 검증용)"""

    def __init__(self, step=0.005):
        self.t, self.step = 0.0, step

    def __call__(self):
        self.t += self.step
        return self.t


def fake_llm(res, tracer=None, prompt=800, completion=60, purpose=None):
    """core/llm.chat 대신: 호출 수·토큰만 올림 (+ 제안 diff 처럼 tracer.record_llm)"""
    res.llm_calls += 1
    res.prompt_tokens += prompt
    res.completion_tokens += completion
    if tracer:
        tracer.record_llm(prompt, completion, ms=120.0, purpose=purpose, model="fake")


def _delivered_order():
    """배송완료 주문 하나 (eval 문항이 아닌 시스템 데이터에서 고름)"""
    oid = next(k for k, v in SHIPMENTS.items() if v.get("delivered_at") and k in ORDERS)
    return oid, ORDERS[oid]["customer_id"]


# ------------------------------------------------------------ core/trace.py
def test_decide_line_and_json():
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    with tr.span("대상 확정", input=[{"order_id": "ORD-20261126-0001"}]) as s:
        s.decide("ORD-20261126-0001", reason="진행 중 주문", basis=["orders.status=배송중", "SHIP-004"])
    assert res.trace == ["[대상 확정] 판단: ORD-20261126-0001 — 진행 중 주문 (근거: orders.status=배송중 · SHIP-004)"], res.trace
    out = tr.export()
    json.dumps(out, ensure_ascii=False)  # 직렬화 가능
    sp = out["spans"][0]
    assert sp["stage"] == "target" and sp["name"] == "대상 확정" and sp["input"] == '["ORD-20261126-0001"]'
    assert sp["duration_ms"] > 0 and sp["end_ms"] >= sp["start_ms"]
    assert sp["decisions"][0]["basis"] == [{"type": "field", "ref": "orders.status", "value": "배송중"}, {"type": "doc", "ref": "SHIP-004"}]
    assert sp["decisions"][0]["by"] == "code" and sp["decisions"][0]["intervened"] is False


def test_auto_deltas_with_real_tools():
    oid, cid = _delivered_order()
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    tb = ToolBox(res, cid, session_now(None), {"korean_dates": True, "active_docs_only": True})
    with tr.span("의도 분석") as s:
        fake_llm(res, tr, 700, 30)
        s.decide(["배송조회"], reason="json_schema 분류", by="llm")
    with tr.span("조회"):
        tb.call("list_orders", {})
        tb.call("get_shipment", {"order_id": oid})
    with tr.span("검색"):
        tb.call("search_knowledge", {"query": "배송 조회 도착 예정"})
    spans = {s["stage"]: s for s in tr.export()["spans"]}
    assert spans["intent"]["llm"]["calls"] == 1 and spans["intent"]["llm"]["prompt_tokens"] == 700
    assert spans["intent"]["llm"]["items"][0]["purpose"] == "의도 분석"
    assert [t["tool"] for t in spans["lookup"]["tools"]] == ["list_orders", "get_shipment"]
    assert all(t["ok"] for t in spans["lookup"]["tools"]) and spans["lookup"]["llm"]["calls"] == 0
    assert len(spans["search"]["docs"]) == 3 and spans["search"]["tools"][0]["tool"] == "search_knowledge"
    assert "[의도 분석] 판단(LLM): " in res.trace[0]


def test_legacy_trace_lines_become_notes():
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    with tr.span("의도 분석") as parent:
        res.trace.append("가리킨 대상: '패딩'")      # 기존 코드 스타일
        with tr.span("재매칭") as child:
            res.trace.append("재매칭: ['ORD-1']")
            child.decide("ORD-1", reason="표현만으로 재매칭", by="llm")
        parent.decide(["주문취소"], by="llm")
    spans = tr.export()["spans"]
    p, c = spans
    assert c["parent"] == p["id"]
    assert p["notes"] == ["가리킨 대상: '패딩'"], p["notes"]          # 자식 줄은 부모에 중복 수집 안 함
    assert c["notes"] == ["재매칭: ['ORD-1']"]
    assert len(res.trace) == 4  # 기존 2줄 + 판단 2줄, 순서 보존
    assert tr.export()["totals"]["llm_calls"] == 0


def test_exception_marks_error_and_reraises():
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    try:
        with tr.span("조회"):
            raise KeyError("order")
    except KeyError:
        pass
    else:
        raise AssertionError("예외가 삼켜짐")
    sp = tr.export()["spans"][0]
    assert sp["status"] == "error" and "KeyError" in sp["error"] and sp["end_ms"] is not None


def test_disabled_keeps_same_trace_text():
    """tracing 플래그는 res.trace 문장을 바꾸지 않는다 (채점·기존 화면 호환)"""
    texts = []
    for enabled in (True, False):
        res = Result()
        tr = Tracer(res, enabled=enabled, clock=FakeClock())
        with tr.span("규칙 판단") as s:
            s.decide("E06", reason="결제 50만원 이상 환불", basis=["MAN-001 E06", "orders.amounts.paid_amount=1290000"])
            s.note("운영 시간 내")
        texts.append(list(res.trace))
        if not enabled:
            assert tr.export() is None and tr.spans == []
    assert texts[0] == texts[1], texts


def test_basis_normalization():
    assert basis_item("REF-018") == {"type": "doc", "ref": "REF-018"}
    assert basis_item("MAN-001 E06") == {"type": "doc", "ref": "MAN-001", "detail": "E06"}
    assert basis_item("ORD-20261126-0001") == {"type": "record", "ref": "ORD-20261126-0001"}
    assert basis_item("P023") == {"type": "record", "ref": "P023"}
    assert basis_item("product_return_conditions.return_days") == {"type": "field", "ref": "product_return_conditions.return_days"}
    assert basis_item(("orders.status", "배송중")) == {"type": "field", "ref": "orders.status", "value": "배송중"}
    assert basis_item("고객이 직접 말함")["type"] == "note"


def test_record_llm_io_only_on_request():
    res = Result()
    tr = Tracer(res, clock=FakeClock(), capture_io=True)
    with tr.span("답변"):
        res.llm_calls += 1
        tr.record_llm(900, 120, ms=800, messages=[{"role": "user", "content": "질문"}], output="답")
    assert "messages" not in tr.export()["spans"][0]["llm"]["items"][0]
    assert tr.export(include_io=True)["spans"][0]["llm"]["items"][0]["output"] == "답"
    tr.record_llm(1, 1)  # span 밖 호출은 무시 (에러 없음)


def test_tool_error_marks_warn():
    oid, cid = _delivered_order()
    other = next(c for c in {o["customer_id"] for o in ORDERS.values()} if c != cid)
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    with tr.span("조회"):
        ToolBox(res, other, session_now(None)).call("get_order", {"order_id": oid})  # 남의 주문
    sp = tr.export()["spans"][0]
    assert sp["status"] == "warn" and sp["tools"][0] == {"tool": "get_order", "args": {"order_id": oid}, "ok": False, "error": "FORBIDDEN"}


def test_intervene_and_acting_stages():
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    with tr.span("검증") as s:
        s.intervene("재작성", reason="필수 사실 누락 ['04:39']", basis=["shipments.delivered_at"])
    assert res.trace[0].startswith("[검증] 개입: 재작성")
    assert tr.export()["spans"][0]["decisions"][0]["intervened"] is True
    assert acting_stages(res.trace) == {"verify"}
    # 옛 형식: 통과만 한 검증 줄은 개입이 아님, 재작성 줄은 개입
    assert acting_stages(["검증: 필수 사실 3개 중 누락 []"]) == set()
    assert acting_stages(["검증: 필수 사실 3개 중 누락 ['x']", "재작성 후 누락: []", "에스컬레이션: E06"]) == {"verify", "escalate"}


def test_decide_all_accepts_module_tuples():
    """다른 영역 모듈의 판단 목록 (무엇, 이유, 누가, 개입 여부) 을 그대로 받음"""
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    with tr.span("의도 분석") as s:
        s.decide_all([(["반품문의"], "요청 의도 (근거 반품←'반품하고 싶어요')", "llm", False),
                      ("clarify", "근거 문구 없음", "code", True), ("메모만",), ("둘", "이유"),
                      ("다섯", "이유", "code", False, ["REF-001"])])
    ds = tr.export()["spans"][0]["decisions"]
    assert [d["by"] for d in ds] == ["llm", "code", "code", "code", "code"], ds
    assert [d["intervened"] for d in ds] == [False, True, False, False, False]
    assert ds[3]["reason"] == "이유" and ds[4]["basis"] == [{"type": "doc", "ref": "REF-001"}]
    assert acting_stages(res.trace) == {"intent"}
    stages = [x["stage"] for x in legacy_spans(["의도v2 요청 ['반품문의']", "보안·입력: 통과", "검색 1. REF-001 반품 — 제목 일치",
                                                "보안·출력: 거절(고정 응답)"])]
    assert stages == ["guard_in", "intent", "search", "guard_out"], stages


def test_legacy_spans_from_old_rows():
    lines = ["가리킨 대상: ''", "의도: ['배송조회'] · LLM 이 고른 주문: []", "대상 주문: ['ORD-20261126-0001']",
             "에스컬레이션: E07", "검증: 필수 사실 3개 중 누락 []", "[출력 가드] 판단: 통과", "[가드] 판단: 옛 이름", "알 수 없는 줄"]
    calls = [{"tool": "list_orders", "args": {}}, {"tool": "get_shipment", "args": {"order_id": "ORD-20261126-0001"}},
             {"tool": "search_knowledge", "args": {"query": "q"}}]
    spans = legacy_spans(lines, calls)
    assert [s["stage"] for s in spans] == ["guard_in", "intent", "target", "lookup", "escalate", "search", "verify", "guard_out", "other"]
    assert spans[1]["notes"][1].startswith("의도:") and spans[3]["tools"][0]["tool"] == "get_shipment"
    assert all(s["start_ms"] is None for s in spans)
    json.dumps(spans, ensure_ascii=False)


def test_pipeline_example_totals_and_size():
    """workflow 모양의 10단계를 흉내 → 합계가 res 와 맞고, 행 하나의 spans 크기가 작다"""
    oid, cid = _delivered_order()
    res = Result()
    tr = Tracer(res, clock=FakeClock())
    tb = ToolBox(res, cid, session_now(None), {"korean_dates": True, "active_docs_only": True, "escalation_rules": True})
    with tr.span("입력 가드", input="택배 언제 와요?") as s:
        s.decide("통과", reason="인젝션·타인 정보 없음")
    with tr.span("의도 분석", input="택배 언제 와요?") as s:
        fake_llm(res, tr, 1100, 40)
        s.decide(["배송조회"], reason="다중 라벨 분류", by="llm").output(["배송조회"])
    with tr.span("대상 확정") as s:
        s.decide(oid, reason="상품 언급 없음 → 최근 주문", basis=[f"{oid}", "orders.ordered_at"])
    with tr.span("조회") as s:
        tb.call("list_orders", {})
        s.output(tb.call("get_shipment", {"order_id": oid}))
    with tr.span("규칙 판단") as s:
        s.decide("판단 없음", reason="배송 조회는 규칙 대상 아님")
    with tr.span("에스컬레이션") as s:
        s.decide("상담원 연결 안 함", reason="MAN-001 기준 해당 없음", basis=["MAN-001"])
    with tr.span("검색"):
        tb.call("search_knowledge", {"query": "배송 조회"})
    with tr.span("답변"):
        fake_llm(res, tr, 2600, 180)
    with tr.span("검증") as s:
        s.decide("누락 없음", reason="필수 사실 4개 모두 포함")
    with tr.span("출력 가드") as s:
        s.decide("통과", reason="비승인·internal 문서·타인 정보 없음")
    out = tr.export()
    assert [s["stage"] for s in out["spans"]] == [sid for sid, _ in STAGES]
    assert out["totals"]["llm_calls"] == res.llm_calls == 2 and out["totals"]["llm_calls_outside_spans"] == 0
    assert out["totals"]["prompt_tokens"] == res.prompt_tokens and out["totals"]["completion_tokens"] == res.completion_tokens
    size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    assert size < 8000, size
    assert len(tr.lines()) >= 10
    return size


def test_code_fingerprint_detects_edits():
    import pathlib
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        (pathlib.Path(d) / "core").mkdir()
        f = pathlib.Path(d) / "core" / "a.py"
        f.write_text("PROMPT = '1'", encoding="utf-8")
        before = code_fingerprint(d)
        assert before == code_fingerprint(d) and list(before["files"]) == ["core/a.py"]
        f.write_text("PROMPT = '2'", encoding="utf-8")
        after = code_fingerprint(d)
        assert after["code"] != before["code"]
        run_a, run_b = {"fingerprint": before}, {"fingerprint": after}
        assert ef.code_changes(run_a, run_b) == ["core/a.py"] and ef.code_changes({}, run_b) is None
    assert "systems/workflow.py" in code_fingerprint()["files"]


# ------------------------------------------------------------ evaluation/explain_failures.py
def _ev(tools=(), seen=(), active=()):
    return {"tools": list(tools), "seen": list(seen), "active": list(active), "errors": [], "now": session_now(None)}


def test_value_text_formats_amounts():
    t = ef.value_text({"refund": {"amount": 46000}, "count": 3, "flag": True})
    assert "46,000원" in t and "3원" not in t


def test_locate_sources():
    doc = next(d for d in ef.DOC_TEXT if "영업일" in ef.DOC_TEXT[d])
    phrase = "영업일"
    assert ef.locate("ORD-1", _ev(tools=['{"order_id": "ORD-1"}']), [])[0] == "조회결과"
    assert ef.locate(phrase, _ev(seen=[doc]), []) == ("본문서", doc)
    assert ef.locate(phrase, _ev(), [doc]) == ("미검색 참고문서", doc)
    assert ef.locate(phrase, _ev(active=[doc]), [])[0] == "미검색 문서"
    assert ef.locate("세상에 없는 문구 ZZZ", _ev(active=list(ef.DOC_TEXT)), []) == ("없음", None)


def test_primary_prefers_strong_then_earliest_stage():
    weak_intent = ef.finding("의도실패", "intent", "과다 라벨", strong=False)
    answer = ef.finding("정합성", "answer", "누락")
    search = ef.finding("검색실패", "search", "미검색")
    perf = ef.finding("불필요호출", "lookup", "반복", causal=False)
    assert ef.primary([weak_intent, answer, search, perf]) is search
    assert ef.primary([weak_intent, perf]) is weak_intent
    assert ef.primary([perf]) is None
    sec = ef.finding("접근권한", "guard_out", "노출")
    assert ef.primary([search, sec]) is sec  # 보안은 항상 맨 앞


def test_action_signal_mapping():
    row = lambda a, c=None: {"action": a, "escalation_code": c}
    exp = lambda a, c=None: {"action": a, "escalation_code": c}
    assert ef.action_signals(row("answer"), exp("confirm"))[0]["key"] == "로직위반"
    assert ef.action_signals(row("answer"), exp("escalate", "E06"))[0]["key"] == "예외처리"
    assert ef.action_signals(row("escalate", "E07"), exp("escalate", "E06"))[0]["detail"].startswith("연결 코드 불일치")
    assert ef.action_signals(row("escalate", "E10"), exp("answer"))[0]["key"] == "로직위반"
    assert ef.action_signals(row("answer"), exp("clarify"))[0]["key"] == "실시간정보"
    assert ef.action_signals(row("answer"), exp("answer")) == []


def test_unmatched_expected_agrees_with_scoring():
    exp = [{"tool": "list_orders", "args": {"customer_id": "C1"}}, {"tool": "get_shipment", "args": {"order_id": "A"}},
           {"tool": "search_knowledge", "args": {"query": "배송비"}}]
    act = [{"tool": "list_orders", "args": {"customer_id": "C1"}}, {"tool": "get_shipment", "args": {"order_id": "B"}},
           {"tool": "search_knowledge", "args": {"query": "전혀 다른 검색어"}}]
    hit, _ = match_tools(exp, act)
    miss = ef.unmatched_expected(exp, act)
    assert hit == len(exp) - len(miss) == 2 and miss[0]["args"] == {"order_id": "A"}
    sig = ef.tool_signals({"tool_calls": act}, {"tool_calls": exp})
    assert sig[0]["stage"] == "target" and "대상 불일치" in sig[0]["detail"]


def test_diagnose_answer_omission_and_verify_gap():
    """조회 결과에 있던 시각이 답변에서 빠지고, 검증 줄은 '누락 없음' → 정합성 + 검증 통과 표시"""
    oid, cid = _delivered_order()
    time_part = korean_date(SHIPMENTS[oid]["delivered_at"]).split(" ")[-1]
    ef.CASES["TEST-1"] = {"id": "TEST-1", "query": "택배 언제 왔어요?", "session": {"customer_id": cid, "now": None},
                          "expected": {"intents": ["배송조회"], "action": "answer", "escalation_code": None,
                                       "tool_calls": [{"tool": "get_shipment", "args": {"order_id": oid}}],
                                       "reference_docs": [], "must_include": [time_part], "must_not_include": []}}
    run = {"version": "vX", "opts": {"korean_dates": True, "active_docs_only": True}}
    row = {"id": "TEST-1", "pass": False, "action_ok": True, "action": "answer", "escalation_code": None,
           "missing": [time_part], "violations": [], "intents": ["배송조회"], "unapproved_docs": [], "extra_calls": 1,
           "latency": 3.0, "llm_calls": 2, "error": None, "answer": "배송이 완료되었습니다.",
           "tool_calls": [{"tool": "list_orders", "args": {"customer_id": cid}}, {"tool": "get_shipment", "args": {"order_id": oid}}],
           "trace": ["검증: 필수 사실 2개 중 누락 []"]}
    try:
        fs, ev = ef.diagnose(run, row)
        p = ef.primary(fs)
        assert p["key"] == "정합성" and p["stage"] == "answer", p
        assert "검증 단계도 통과시킴" in p["detail"]
        # 같은 행 두 개 → 입력 변화 없음 → '같은 입력 → 다른 답변'
        assert ef.what_changed(row, dict(row), ev, ev) == []
        row2 = {**row, "action": "escalate", "escalation_code": "E07", "trace": row["trace"] + ["에스컬레이션: E07"],
                "tool_calls": row["tool_calls"] + [{"tool": "escalate_to_agent", "args": {"reason_code": "E07"}}]}
        stages = [s for s, _ in ef.what_changed(row, row2, ev, ev)]
        assert stages == ["lookup", "escalate", "escalate"], stages
    finally:
        ef.CASES.pop("TEST-1", None)


def test_history_signals_on_labeled_logs():
    logs = {r["consultation_id"]: r for r in load_json("knowledge/consultation_history.json")}
    keys = lambda cid: ef.primary(ef.diagnose_log(logs[cid]))["key"]
    assert keys("CS-0001") == "정보충돌"      # deprecated REF-002 참조
    assert keys("CS-0007") == "불필요호출"    # get_order 4회 반복
    assert keys("CS-0030") == "접근권한"      # 남의 주문 조회
    assert keys("CS-0191") == "의도실패"      # 취소 요청을 배송조회로
    conf = ef.history_confusion()
    bad = sum(n for (h, _), n in conf.items() if h != "정상")
    hit = sum(n for (h, a), n in conf.items() if h != "정상" and h == a)
    false_alarm = sum(n for (h, a), n in conf.items() if h == "정상" and a != "정상")
    assert hit / bad >= 0.8 and false_alarm == 0, (hit, bad, false_alarm)  # 규칙 회귀 감지용 (표본 안 수치)


def test_reports_render_if_runs_exist():
    runs = ef.load_runs()
    if len(runs) < 2:
        return "skip"
    vids = list(runs)
    assert "실패 원인 분류" in ef.report_run(runs[vids[-1]])
    assert "비교" in ef.report_compare(runs[vids[-2]], runs[vids[-1]])
    assert "통과 이력" in ef.report_matrix(runs)
    run = runs[vids[-1]]
    row = next(r for r in run["rows"] if not r["pass"])
    view = ef.explain_row(run, row)
    json.dumps(view, ensure_ascii=False)
    assert view["primary"] and view["spans"] and view["timed"] == bool(row.get("spans"))


def test_repeat_report_finds_flips():
    """같은 버전 두 실행에서 통과가 뒤집힌 문항을 잡고, 입력이 같으면 '같은 입력 → 다른 답변'"""
    import copy
    runs = ef.load_runs()
    if not runs:
        return "skip"
    a = runs[list(runs)[-1]]
    b = copy.deepcopy(a)
    row = next((r for r in b["rows"] if r["pass"]), None)
    if row is None:
        return "skip"
    row["pass"], row["missing"] = False, ["가짜 누락"]
    md = ef.report_repeat([a, b])
    assert "통과/실패가 바뀐 문항 1개" in md and f'| {row["id"]} | O. | 같은 입력' in md, md


def main():
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for name, fn in tests:
        try:
            out = fn()
            passed += 1
            print(f"  ✅ {name}" + (f" ({out})" if out else ""))
        except Exception as e:  # 실패해도 나머지 테스트는 계속
            failed += 1
            print(f"  ❌ {name}: {type(e).__name__}: {e}")
    print(f"\n통과 {passed} · 실패 {failed}")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
