"""시스템 연동(live_facts) 오프라인 테스트 — LLM 호출 없음

    uv run python -m tests.test_live

데이터는 data/system 원본, 질문 문장은 직접 작성 (eval 문항·문구는 쓰지 않음).
"""
import datetime as dt
import sys
import time

from core import live as L
from core.data import DEFAULT_NOW, KST, ORDER_LIST, ORDERS, SHIPMENTS
from core.result import Result
from core.tools import ToolBox

NOW = DEFAULT_NOW  # 2026-11-28(토) 14:00


class Skip(Exception):
    """다른 영역 모듈이 수정 중이라 확인할 수 없는 테스트"""


def at(*args):
    return dt.datetime(*args, tzinfo=KST)


def orders_of(cid):
    return sorted((o for o in ORDER_LIST if o["customer_id"] == cid), key=lambda o: o["ordered_at"], reverse=True)


def ids(orders):
    return [o["order_id"] for o in orders]


class Fetch:
    """resolve_targets 용 fetch — 원본 배송을 돌려주고 몇 번 불렸는지 셈"""

    def __init__(self, override=None):
        self.calls, self.override = [], override or {}

    def __call__(self, oid):
        self.calls.append(oid)
        return self.override.get(oid, SHIPMENTS.get(oid))


def caller(cid, faults=None, **kw):
    res = Result()
    box = ToolBox(res, cid, NOW, {"korean_dates": True})
    return L.SafeCaller(box, faults=faults, **kw), res


class RawBox:
    """원본 배송(전체 필드)을 돌려주는 가짜 ToolBox — get_shipment 확장 diff 이후 모습 흉내"""

    def __init__(self, cid):
        self.res, self.customer_id, self.opts = Result(), cid, {}

    def get_shipment(self, order_id="", **_):
        return SHIPMENTS[order_id]


# ---------------------------------------------------------------- 데이터 점검 (audit)
def test_audit_counts_at_default_now():
    counts, ex = L.audit(ORDER_LIST, SHIPMENTS, NOW)
    assert counts["주문 상태 동기화 지연"] == 1 and ex["주문 상태 동기화 지연"] == "ORD-20261124-0001", counts
    assert counts["배송지연"] == 2, counts                 # 주문서 배송중 ↔ 택배사 배송지연
    assert counts["지연 후 배송완료"] == 1, counts
    assert counts["부분 클레임"] == 1 and counts["원 배송 상태"] == 14, counts
    assert counts["환불 입금 대기"] == 2 and counts["회수 예정일 경과"] == 1, counts
    for none in ("출고취소-주문 불일치", "취소-출고 불일치", "출처 역전", "주문서가 앞섬", "도착 예정일 경과", "실시간 확인 불가"):
        assert counts[none] == 0, (none, counts)


def test_audit_depends_only_on_given_now():
    later, _ = L.audit(ORDER_LIST, SHIPMENTS, at(2026, 12, 1, 10, 0))
    assert later["도착 예정일 경과"] > 0 and later["연동 오래됨"] > 0, later
    early, _ = L.audit(ORDER_LIST, SHIPMENTS, at(2026, 11, 28, 3, 0))
    assert early["기준 시각 이후 기록 제외"] > 0 and early["주문서가 앞섬"] == 0, early


# ---------------------------------------------------------------- reconcile (출처 우선순위)
def test_sync_lag_shipments_win():
    lo = L.reconcile(ORDERS["ORD-20261124-0001"], SHIPMENTS["ORD-20261124-0001"], NOW)
    assert lo.status == "배송완료" and lo.source == "shipments.status", lo
    assert "주문 상태 동기화 지연" in lo.flags
    assert "주문서는 배송중이나 11월 26일(목) 18:07 배송완료 이벤트 있음" in lo.line(), lo.line()
    assert "orders.sync_warning" in lo.basis and "SHIP-004 4항" in lo.basis
    assert "'배송중'은 동기화 지연" in lo.summary and "도착 예정" not in lo.summary, lo.summary


def test_delay_is_finer_than_order_status():
    lo = L.reconcile(ORDERS["ORD-20261117-0001"], SHIPMENTS["ORD-20261117-0001"], NOW)
    assert lo.status == "배송중" and lo.delivery == "배송지연" and lo.pending
    assert "도착 예정일 11월 30일(월) (최초 예정 11월 19일(목)에서 변경)" in lo.summary, lo.summary


def test_delayed_then_delivered_is_not_current_delay():
    lo = L.reconcile(ORDERS["ORD-20261109-0001"], SHIPMENTS["ORD-20261109-0001"], NOW)
    assert lo.status == "구매확정" and "지연 후 배송완료" in lo.flags
    assert "현재 지연 중 아님" in lo.summary and "2,000원" in lo.summary, lo.summary


def test_partial_claim_names_lines():
    lo = L.reconcile(ORDERS["ORD-20261116-0003"], SHIPMENTS["ORD-20261116-0003"], NOW)
    assert lo.source == "orders.claim" and "부분 클레임" in lo.flags
    assert "캐시미어 머플러(검수중)" in lo.summary and "대상 아님: 롱 울 코트" in lo.summary, lo.summary
    assert "원 배송 상태" in lo.flags  # shipments 의 배송완료를 현재 상태로 쓰지 않음


def test_refund_label_vs_time():
    order = ORDERS["ORD-20261116-0002"]
    before = L.reconcile(order, None, NOW)
    assert "환불 입금 대기" in before.flags and "12월 3일(목) (기준일 현재 예정일 전)" in before.summary, before.summary
    after = L.reconcile(order, None, at(2026, 12, 5, 10, 0))
    assert "환불 입금 대기" not in after.flags and "지남" in after.summary, after.summary
    cancel = L.reconcile(ORDERS["ORD-20261123-0004"], None, NOW)  # 취소 환불도 같은 기준
    assert "환불 입금 대기" in cancel.flags, cancel.summary


def test_stale_pickup_needs_check():
    lo = L.reconcile(ORDERS["ORD-20260918-0001"], SHIPMENTS["ORD-20260918-0001"], NOW)
    assert "회수 예정일 경과" in lo.flags and "확인 필요" in lo.summary
    recent = L.reconcile(ORDERS["ORD-20261116-0004"], SHIPMENTS["ORD-20261116-0004"], NOW)
    assert "회수 예정일 경과" not in recent.flags  # 예정일 + 7일 안


def test_records_after_now_are_hidden():
    early = at(2026, 11, 28, 3, 0)  # 이 주문은 11/28 05:54 배송완료
    lo = L.reconcile(ORDERS["ORD-20261127-0002"], SHIPMENTS["ORD-20261127-0002"], early)
    assert lo.status == "배송중" and lo.pending and "기준 시각 이후 기록 제외" in lo.flags, lo.line()
    assert "배송완료" not in lo.summary, lo.summary


def test_unavailable_shipment_is_a_fact_not_a_guess():
    lo = L.reconcile(ORDERS["ORD-20261126-0001"], L.unavailable("get_shipment", "타임아웃", 2), NOW)
    assert lo.unavailable and lo.status == "배송중" and lo.pending
    assert "확인하지 못함" in lo.summary and "도착 예정일 11" not in lo.summary, lo.summary
    final = L.reconcile(ORDERS["ORD-20261109-0001"], L.unavailable("get_shipment", "타임아웃", 2), NOW)
    assert final.unavailable and "확인하지 못함" in final.summary  # 구매확정 주문의 지연 보상 기록도 확인 불가


def test_unknown_or_cancelled_shipment_is_not_guessed():
    odd = {**SHIPMENTS["ORD-20261126-0001"], "status": "반송"}
    lo = L.reconcile(ORDERS["ORD-20261126-0001"], odd, NOW)
    assert "알 수 없는 배송 상태" in lo.flags and lo.status == "배송중" and "확인 필요" in lo.summary, lo.summary
    cut = {**SHIPMENTS["ORD-20261126-0001"], "status": "출고취소", "events": []}
    lo = L.reconcile(ORDERS["ORD-20261126-0001"], cut, NOW)
    assert "출고취소-주문 불일치" in lo.flags, lo.line()


def test_not_fetched_and_no_shipment():
    quiet = L.reconcile(ORDERS["ORD-20261126-0001"], None, NOW)
    assert not quiet.flags and not quiet.parts and quiet.status == "배송중"
    none = L.reconcile(ORDERS["ORD-20261128-0001"], {"error": "NO_SHIPMENT"}, NOW)
    assert none.delivery == "출고전" and not none.unavailable


def test_tool_shaped_shipment_is_normalized():
    tool_out = ToolBox(Result(), "C0023", NOW).get_shipment("ORD-20261124-0001")  # recent_events 3개, 일부 필드 없음
    lo = L.reconcile(ORDERS["ORD-20261124-0001"], tool_out, NOW)
    assert lo.status == "배송완료" and "events" in lo.shipment, lo.shipment.keys()


def test_region_and_stale_sync():
    lo = L.reconcile(ORDERS["ORD-20261125-0002"], SHIPMENTS["ORD-20261125-0002"], NOW)
    assert "배송 지역 도서산간" in lo.summary, lo.summary
    old = {**SHIPMENTS["ORD-20261126-0001"], "last_synced_at": "2026-11-26T09:00:00+09:00"}
    lo = L.reconcile(ORDERS["ORD-20261126-0001"], old, NOW)
    assert "연동 오래됨" in lo.flags and "11월 26일(목) 09:00" in lo.line(), lo.line()
    assert "09:00" not in lo.summary, lo.summary  # 연동 시각은 trace 에만 (C14)


# ---------------------------------------------------------------- 대상 주문 확정
def test_no_pending_means_none_not_latest():
    f = Fetch()
    t = L.resolve_targets(orders_of("C0003"), "택배 아직이에요?", ["배송조회"], [], f, NOW)
    assert t.orders == [] and not t.ambiguous, t.line()
    assert t.reference["order"]["order_id"] == "ORD-20261116-0001" and t.reference["source"] == "orders.status_history"
    assert f.calls == [], f.calls  # 구매확정·취소 주문뿐 → 실시간 조회 0건
    assert "진행 중 배송 없음" in t.note


def test_stale_order_status_not_counted_as_pending():
    t = L.resolve_targets(orders_of("C0023"), "주문한 거 어디쯤 왔나요", ["배송조회"], [], Fetch(), NOW)
    assert t.orders == [], t.line()  # 주문서는 배송중이지만 실시간은 배송완료
    assert t.reference["order"]["order_id"] == "ORD-20261124-0001" and t.reference["source"] == "shipments.delivered_at"


def test_pending_by_live_status_and_recheck_delivered():
    t = L.resolve_targets(orders_of("C0002"), "물건 언제 받아요", ["배송조회"], [], Fetch(), NOW)
    assert set(ids(t.orders)) == {"ORD-20261127-0001", "ORD-20261126-0002"}, t.line()  # 출고 전도 도착 전
    f = Fetch()
    t = L.resolve_targets(orders_of("C0001"), "배송 언제 끝나요", ["배송조회"], [], f, NOW)
    assert ids(t.orders) == ["ORD-20261126-0001"] and set(f.calls) == {"ORD-20261126-0001", "ORD-20261120-0001"}, (t.line(), f.calls)


def test_intent_specific_defaults():
    t = L.resolve_targets(orders_of("C0004"), "왜 이렇게 늦어요", ["배송지연"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261117-0001"] and "지연 표시" in t.note, t.line()
    t = L.resolve_targets(orders_of("C0013"), "늦게 온 거 보상 없어요?", ["보상요구"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261109-0001"], t.line()  # 진행 중 없음 → 이미 받은 최근 주문
    t = L.resolve_targets(orders_of("C0002"), "주소 바꾸고 싶어요", ["배송지변경"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261127-0001"], t.line()  # 출고 전 주문 우선


def test_order_id_in_query():
    t = L.resolve_targets(orders_of("C0003"), "ORD-20261126-0001 어디쯤이에요", ["배송조회"], [], Fetch(), NOW)
    assert t.orders == [] and t.unowned == ["ORD-20261126-0001"] and "대신하지 않음" in t.note, t.line()
    t = L.resolve_targets(orders_of("C0001"), "ORD-20261126-0001 어디쯤이에요", ["배송조회"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261126-0001"] and not t.unowned


def test_same_product_keeps_latest_unless_all():
    picked = [ORDERS["ORD-20261008-0002"], ORDERS["ORD-20261126-0002"]]  # 둘 다 에어프라이어
    t = L.resolve_targets(orders_of("C0002"), "에어프라이어 언제 와요", ["배송조회"], picked, Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261126-0002"] and "ORD-20261008-0002" in t.note, t.line()
    t = L.resolve_targets(orders_of("C0002"), "에어프라이어 둘 다 반품할래요", ["반품문의"], picked, Fetch(), NOW)
    assert len(t.orders) == 2


def test_refund_target_prefers_unpaid():
    t = L.resolve_targets(orders_of("C0015"), "환불 언제 들어와요", ["환불조회"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261116-0002"], t.line()
    t = L.resolve_targets(orders_of("C0037"), "환불 언제 들어와요", ["환불조회"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261111-0001"] and "진행 중 환불 없음" in t.note, t.line()


def test_action_candidates_by_live_state():
    t = L.resolve_targets(orders_of("C0005"), "주문 취소할래요", ["주문취소"], [], Fetch(), NOW)
    assert ids(t.orders) == ["ORD-20261128-0001"] and not t.ambiguous, t.line()
    t = L.resolve_targets(orders_of("C0024"), "돌려보낼게요", ["반품문의"], [], Fetch(), NOW)
    assert t.ambiguous and len(t.orders) == 3, t.line()
    t = L.resolve_targets(orders_of("C0023"), "반품하고 싶어요", ["반품문의"], [], Fetch(), NOW)
    assert "ORD-20261124-0001" in ids(t.orders), t.line()  # 주문서 배송중이어도 실시간 배송완료면 반품 후보
    t = L.resolve_targets(orders_of("C0023"), "주문 취소요", ["주문취소"], [], Fetch(), NOW)
    assert "도착 전 주문 0건" in t.note and t.ambiguous, t.line()


# ---------------------------------------------------------------- 안전한 도구 호출
def test_caller_logs_like_toolbox():
    c, res = caller("C0001")
    raw, shown = c.call("get_shipment", {"order_id": "ORD-20261126-0001"})
    assert raw["estimated_delivery_date"] == "2026-11-30" and shown["estimated_delivery_date"] == "11월 30일(월)"
    assert res.tool_calls == [{"tool": "get_shipment", "args": {"order_id": "ORD-20261126-0001"}, "result": shown}]
    c.call("get_shipment", {"order_id": "ORD-20261126-0001"})
    assert len(res.tool_calls) == 1  # 같은 요청 안 재조회는 캐시


def test_session_binding_and_unknown_tools():
    c, res = caller("C0001")
    rows = c.shown("list_orders", {"customer_id": "C0002"})  # 인자로 다른 고객을 넣어도
    assert {r["order_id"] for r in rows} == set(ids(orders_of("C0001")))
    assert res.tool_calls[-1]["args"]["customer_id"] == "C0001"
    for name in ("_owned", "__init__", "call"):
        assert c.shown(name, {"order_id": "ORD-20261126-0001"}) == {"error": "UNKNOWN_TOOL"}, name
    forbidden = c.call("get_order", {"order_id": "ORD-20261126-0002"})[0]  # 다른 고객 주문: 업무 오류 → 재시도 없음
    assert forbidden == {"error": "FORBIDDEN"} and "attempts" not in res.tool_calls[-1] and not c.failures


def test_retry_then_success():
    c, res = caller("C0001", faults={"get_shipment": ["timeout", "ok"]})
    raw, _ = c.call("get_shipment", {"order_id": "ORD-20261126-0001"})
    assert raw["status"] == "배송중" and res.tool_calls[-1]["attempts"] == 2 and "재시도 성공" in c.lines[0], c.lines


def test_timeout_becomes_unavailable_fact():
    c, res = caller("C0002", faults={"get_shipment": "timeout"})
    raw, shown = c.call("get_shipment", {"order_id": "ORD-20261126-0002"})
    assert raw["error"] == "TOOL_UNAVAILABLE" and raw["reason"] == "타임아웃" and raw["attempts"] == 2
    assert "확인할 수 없습니다" in shown["확인 불가"] and res.tool_calls[-1]["failure"] == "타임아웃"
    t0 = time.time()
    again = c.call("get_shipment", {"order_id": "ORD-20261127-0001"})[0]  # 같은 도구 → 바로 생략
    assert again["attempts"] == 0 and time.time() - t0 < 0.05 and len(c.failures) == 2


def test_real_timeout_and_other_faults():
    c, _ = caller("C0001", faults={"get_shipment": "slow:0.5"}, timeout=0.1, retries=0)
    t0 = time.time()
    raw = c.call("get_shipment", {"order_id": "ORD-20261126-0001"})[0]
    assert raw["reason"] == "타임아웃" and time.time() - t0 < 0.4, raw
    c, _ = caller("C0001", faults={"get_order": ["malformed", "ok"], "list_orders": "error"})
    assert c.call("get_order", {"order_id": "ORD-20261126-0001"})[0]["status"] == "배송중"
    assert c.call("list_orders", {})[0]["reason"] == "예외 ConnectionError"


def test_action_tool_is_not_retried():
    c, res = caller("C0001", faults={"escalate_to_agent": ["timeout", "ok"]})
    raw = c.call("escalate_to_agent", {"reason_code": "E10", "summary": "-"})[0]
    assert raw["error"] == "TOOL_UNAVAILABLE" and raw["attempts"] == 1 and res.action == "answer"


def test_parse_faults():
    assert L.parse_faults("get_shipment=timeout,ok; get_order=error") == {"get_shipment": ["timeout", "ok"], "get_order": ["error"]}
    assert L.parse_faults("") == {}
    for bad in ("get_shipment=boom", "rm_rf=timeout"):
        try:
            L.parse_faults(bad)
            raise AssertionError(f"통과하면 안 됨: {bad}")
        except ValueError:
            pass


def test_stale_fault_reaches_reconcile():
    c = L.SafeCaller(RawBox("C0001"), faults={"get_shipment": "stale:30"})
    raw = c.shipment("ORD-20261126-0001")
    lo = L.reconcile(ORDERS["ORD-20261126-0001"], raw, NOW)
    assert "연동 오래됨" in lo.flags, lo.line()


# ---------------------------------------------------------------- 사실 묶음 (workflow 연결)
def run_live(cid, query, intents, picked=(), faults=None):
    c, res = caller(cid, faults=faults)
    t = L.resolve_targets(orders_of(cid), query, intents, [ORDERS[i] for i in picked], c.shipment, NOW)
    return L.build_facts(c, t, intents, NOW), res, t


def test_facts_sync_lag():
    lv, res, _ = run_live("C0023", "키보드 받았나 확인해 주세요", ["배송조회"], ["ORD-20261124-0001"])
    state = lv.facts["ORD-20261124-0001 현재 상태"]
    assert state["상태"] == "배송완료" and state["주문서 상태"] == "배송중" and state["출처"] == "택배사 연동(실시간)", state
    assert "동기화 지연" in state["내용"] and "배송" not in state, state
    assert lv.facts["ORD-20261124-0001 배송"]["delivered_at"] == "11월 26일(목) 18:07"  # 기존 키·표기 유지
    assert any("주문서는 배송중이나" in line for line in lv.lines), lv.lines
    assert [t["tool"] for t in res.tool_calls] == ["get_shipment"]
    assert lv.effective(ORDERS["ORD-20261124-0001"])["status"] == "배송완료"


def test_facts_when_shipping_system_down():
    lv, res, _ = run_live("C0001", "헤드폰 언제 와요", ["배송조회"], ["ORD-20261126-0001"], faults={"get_shipment": "timeout"})
    state = lv.facts["ORD-20261126-0001 현재 상태"]
    assert "확인하지 못함" in state["내용"] and "도착 예정일 11" not in state["내용"] and "실시간 확인 불가" in state["출처"], state
    assert lv.facts["ORD-20261126-0001 배송"]["error"] == "TOOL_UNAVAILABLE" and lv.unavailable
    assert any("확인 불가" in line for line in lv.lines), lv.lines


def test_error_result_fixture_and_no_code_leak():
    """6번 apply_setup 의 tool_faults 처럼 도구가 {'error': 'TIMEOUT'} 을 돌려주는 경우 — 일시 장애로 재시도 후 '확인 불가'"""
    res = Result()
    box = ToolBox(res, "C0044", NOW, {"korean_dates": True})
    box.get_shipment = lambda **_: {"error": "TIMEOUT"}
    c = L.SafeCaller(box)
    t = L.resolve_targets(orders_of("C0044"), "설치 기사님 언제 와요?", ["배송조회"], [], c.shipment, NOW)
    lv = L.build_facts(c, t, ["배송조회"], NOW)
    oid = ids(t.orders)[0]  # 실시간 확인이 안 되면 주문서상 도착 전 주문을 대상으로 (추측 대신 확인 불가 표시)
    assert lv.facts[f"{oid} 배송"]["reason"] == "오류 응답 TIMEOUT" and res.tool_calls[-1]["attempts"] == 2
    shown = str(L.answer_facts({"주문 목록": c.shown("list_orders", {}), **lv.facts}, lv.orders))
    assert "TIMEOUT" not in shown and "error" not in shown and "12월 4일" not in shown, shown


def test_tool_fields_gated_by_flag():
    """v10 필드 노출(C9·C14)은 live_facts 일 때만 — v9 이하 도구 결과는 그대로"""
    old = ToolBox(Result(), "C0004", NOW, {"korean_dates": True})
    assert "initial_estimated_delivery_date" not in old.get_shipment("ORD-20261117-0001")
    assert "region_type" not in old.get_order("ORD-20261117-0001")
    res = Result()
    c = L.SafeCaller(ToolBox(res, "C0004", NOW, {"korean_dates": True, "live_facts": True}))
    raw, shown = c.call("get_shipment", {"order_id": "ORD-20261117-0001"})
    assert shown["initial_estimated_delivery_date"] == "11월 19일(목)" and "installation" not in shown
    assert raw["last_synced_at"] and "last_synced_at" not in shown and "last_synced_at" not in str(res.tool_calls)  # trace 전용
    assert c.shown("get_order", {"order_id": "ORD-20261117-0001"})["region_type"] == "일반"
    c44 = L.SafeCaller(ToolBox(Result(), "C0044", NOW, {"live_facts": True}))
    assert "installation" in c44.shown("get_shipment", {"order_id": "ORD-20261124-0004"})  # 설치 배송만
    c46 = L.SafeCaller(ToolBox(Result(), "C0046", NOW, {"live_facts": True}))
    assert c46.shown("get_shipment", {"order_id": "ORD-20260918-0001"})["return_pickup"]["status"] == "회수중"


def test_caller_keeps_toolbox_preprocessing():
    """SafeCaller 도 ToolBox.prepare 를 거침 — v9 상담원 요약 개인정보 가림이 우회되지 않음"""
    res = Result()
    c = L.SafeCaller(ToolBox(res, "C0001", NOW, {"security_guard": True, "live_facts": True}))
    c.call("escalate_to_agent", {"reason_code": "E10", "summary": "연락처 010-1234-5678 로 전화 주세요"})
    assert "010-1234-5678" not in res.tool_calls[-1]["args"]["summary"], res.tool_calls[-1]


def test_fact_format_keys():
    fact = lambda oid: L.reconcile(ORDERS[oid], SHIPMENTS[oid], NOW).fact()
    assert fact("ORD-20261117-0001") == {**fact("ORD-20261117-0001"), "상태": "배송중", "배송": "배송지연"}
    assert fact("ORD-20261127-0001")["배송"] == "출고전" and "주문서 상태" not in fact("ORD-20261127-0001")
    claim = fact("ORD-20261116-0002")  # 클레임 주문: shipments 배송완료(원 배송)를 '배송' 키로 내보내지 않음
    assert claim["상태"] == "환불완료" and "배송" not in claim and claim["출처"] == "주문서 클레임", claim


def test_verify_compatibility():
    """5번 core/verify.py 가 facts 를 읽는 방식과 맞는지 — 원본 키 유지, 현재 상태 형식, E11 (verify 가 수정 중이면 SKIP)"""
    try:
        from core import verify as V
    except (SyntaxError, ImportError) as e:
        raise Skip(f"core/verify.py 를 불러올 수 없음 ({type(e).__name__}) — 5번 수정 중")
    c, _ = caller("C0023")
    t = L.resolve_targets(orders_of("C0023"), "키보드 왔어요?", ["배송조회"], [ORDERS["ORD-20261124-0001"]], c.shipment, NOW)
    lv = L.build_facts(c, t, ["배송조회"], NOW)
    facts = {"주문 목록": c.shown("list_orders", {}), **lv.facts}
    assert V.stale_orders(facts) == [("ORD-20261124-0001", "배송중", "배송완료")]
    assert L.current_states(facts)["ORD-20261124-0001"]["상태"] == "배송완료"  # 같은 결론을 사실로 바로 읽을 수 있음
    values = [getattr(n, "value", n[-1] if isinstance(n, tuple) else n) for n in V.required_items(facts, ["배송조회"])]
    assert "배송완료" in values and "11월 26일(목)" in values, values  # 필수 사실 형식이 (키,이름,값) 이든 Need 든
    assert not V.tool_errors(facts)
    c, _ = caller("C0001", faults={"get_shipment": "timeout"})
    t = L.resolve_targets(orders_of("C0001"), "헤드폰 언제 와요", ["배송조회"], [ORDERS["ORD-20261126-0001"]], c.shipment, NOW)
    lv = L.build_facts(c, t, ["배송조회"], NOW)
    assert lv.e11["code"] == "E11" and V.escalation_check("헤드폰 언제 와요", ["배송조회"], t.orders, lv.facts).code == "E11"


def test_e11_only_for_essential_lookups():
    c, _ = caller("C0001", faults={"search_knowledge": "error", "get_return_conditions": "timeout"})
    c.call("search_knowledge", {"query": "배송"})
    assert c.e11(["배송조회"]) is None  # 정책 검색은 부가 조회
    c.call("get_return_conditions", {"product_id": "P001"})
    sig = c.e11(["반품문의"])
    assert sig["code"] == "E11" and sig["tools"] == ["get_return_conditions"] and sig["basis"] == "MAN-001 E11", sig
    assert c.e11(["쿠폰문의"]) is None


def test_memo_absorbed_into_caller():
    c, res = caller("C0001")
    for _ in range(3):
        c.call("get_order", {"order_id": "ORD-20261126-0001"})
    assert len(res.tool_calls) == 1 and c.trace_line() == "중복 조회 생략 2회: get_order(ORD-20261126-0001), get_order(ORD-20261126-0001)"
    c.call("escalate_to_agent", {"reason_code": "E10", "summary": "-"})
    c.call("escalate_to_agent", {"reason_code": "E10", "summary": "-"})
    assert [t["tool"] for t in res.tool_calls].count("escalate_to_agent") == 2  # 행동 도구는 캐시 안 함 (MemoTools 와 같음)
    assert c.take_lines() == [] and c.call_json("get_order", {"order_id": "ORD-20261126-0001"}).startswith("{")


def test_effective_for_rules_and_candidates():
    t = L.resolve_targets(orders_of("C0023"), "반품하고 싶어요", ["반품문의"], [], Fetch(), NOW)
    order = ORDERS["ORD-20261124-0001"]
    assert L.effective(order, t.checked)["status"] == "배송완료" and order["status"] == "배송중"  # 원본은 그대로
    assert L.effective(ORDERS["ORD-20261022-0002"], t.checked) is ORDERS["ORD-20261022-0002"]


def test_single_candidate_is_confirmed_with_reason():
    t = L.resolve_targets(orders_of("C0005"), "주문 취소할래요", ["주문취소"], [], Fetch(), NOW)
    assert not t.ambiguous and "되묻지 않고 대상으로 확정" in t.line(), t.line()


def test_targets_contract_for_other_areas():
    t = L.resolve_targets(orders_of("C0014"), "쿠폰 돌려받았나요", ["쿠폰문의"], [], Fetch(), NOW, context=["주문취소"])
    assert t.orders and all(o["status"] in {"취소완료", "환불완료"} for o in t.orders), t.line()  # 2번 맥락 의도
    orders, ambiguous, note, basis = L.resolve_targets(orders_of("C0004"), "늦어요", ["배송지연"], [], Fetch(), NOW).as_tuple()
    assert ids(orders) == ["ORD-20261117-0001"] and not ambiguous and note and "shipments.status" in basis  # 8번 계약


def test_facts_reference_when_nothing_pending():
    lv, res, t = run_live("C0003", "택배 아직이에요?", ["배송조회"])
    ref = lv.facts["진행 중 배송"]
    hist = next(h["at"] for h in ORDERS["ORD-20261116-0001"]["status_history"] if h["status"] == "배송완료")
    assert ref.startswith("없음") and L.kd(hist) in ref and "도착 예정" not in ref, ref
    assert not [k for k in lv.facts if k.startswith("ORD-")] and res.tool_calls == [], lv.facts
    assert lv.required(["배송조회"]) == [L.kd(L._at(hist).date())]  # 참고 주문의 배송완료일(요일 포함)은 답변에 있어야 함
    lv22, _, _ = run_live("C0021", "울릉도 수건 언제 와요", ["배송조회"], ["ORD-20261125-0002"])
    assert "도서산간" in lv22.required(["배송조회"]) and "도서산간" not in lv22.required(["쿠폰문의"])


def test_facts_unowned_and_live_state_for_actions():
    lv, _, _ = run_live("C0003", "ORD-20261126-0001 취소해 주세요", ["주문취소"])
    assert lv.facts["ORD-20261126-0001 주문 상세"] == {"error": "FORBIDDEN"} and not lv.orders
    lv, res, _ = run_live("C0023", "키보드 안 받을래요", ["주문취소"], ["ORD-20261124-0001"])
    assert "get_shipment" in [t["tool"] for t in res.tool_calls]  # 취소 판단에 지금 배송 상태가 필요
    assert lv.shipments["ORD-20261124-0001"]["status"] == "배송완료"
    assert "ORD-20261124-0001 배송" not in lv.facts and lv.facts["ORD-20261124-0001 현재 상태"]["상태"] == "배송완료"  # 원문 대신 한 줄
    assert lv.required(["주문취소"]) == ["배송완료"]  # 주문서 캐시(배송중)와 다른 현재 상태는 답변에 있어야 함
    lv, res, _ = run_live("C0015", "환불 언제 들어와요", ["환불조회"])
    assert [t["tool"] for t in res.tool_calls] == ["get_order"]  # 종결 주문은 배송 재조회 안 함
    assert "입금 예정일 12월 3일(목)" in lv.facts["ORD-20261116-0002 현재 상태"]["내용"]


def test_non_shipping_intents_get_status_not_delivery_detail():
    """취소 질문에는 상태만 — 예정일·이동 경로를 주면 답이 배송 조회처럼 흐름 (취소를 배송 조회로 다루는 과거 오류 패턴)"""
    lv, _, _ = run_live("C0006", "드라이어 안 받을래요 취소요", ["주문취소"], ["ORD-20261126-0003"])
    assert "ORD-20261126-0003 현재 상태" not in lv.facts, lv.facts  # 출처 일치 · 배송중 → 주문 목록과 같은 정보
    lv, _, _ = run_live("C0005", "패딩 취소할래요", ["주문취소"], ["ORD-20261128-0001"])
    state = lv.facts["ORD-20261128-0001 현재 상태"]
    assert state.get("배송") == "출고전" and "도착 예정" not in str(state), state
    lv, _, _ = run_live("C0001", "헤드폰 취소요", ["주문취소"], ["ORD-20261126-0001"], faults={"get_shipment": "timeout"})
    assert "확인하지 못함" in lv.facts["ORD-20261126-0001 현재 상태"]["내용"]  # 확인 불가는 의도와 상관없이 보여줌


def test_patch_rows_for_answer_context():
    lv, _, _ = run_live("C0023", "키보드 아직 오는 중?", ["배송조회"], ["ORD-20261124-0001"])
    rows = ToolBox(Result(), "C0023", NOW).list_orders()
    patched = L.patch_rows(rows, lv.orders)
    row = next(r for r in patched if r["order_id"] == "ORD-20261124-0001")
    assert row["status"] == "배송완료" and row["주문서 상태"] == "배송중"
    assert next(r for r in rows if r["order_id"] == "ORD-20261124-0001")["status"] == "배송중"  # 원본은 그대로 (검증용)


if __name__ == "__main__":
    tests = [(k, v) for k, v in dict(globals()).items() if k.startswith("test_") and callable(v)]
    failed, skipped = 0, 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Skip as e:
            skipped += 1
            print(f"SKIP {name}: {e}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {name}: {e}")
    print(f"\n{len(tests) - failed - skipped}/{len(tests)} 통과" + (f" · 건너뜀 {skipped}" if skipped else ""))
    sys.exit(1 if failed else 0)
