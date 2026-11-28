"""core/rules.py 오프라인 테스트 (LLM 없음) — uv run python -m tests.test_rules

세 종류로 검증한다.
1. 정책 일치: 규칙 상수가 승인 문서 본문과 같은지 (policy_drift)
2. 과거 기록 역검증: orders 에 기록된 배송비·환불액·취소·반품·쿠폰 복원 결과를 규칙이 똑같이 재현하는지
3. 직접 만든 주문으로 경계 조건: 기한 당일/다음날, 상품별 조건 우선(REF-018), 주문제작, 새벽배송, 부분 반품 등
평가셋(eval_public) 문항·주문은 쓰지 않는다.
"""
import copy
import datetime as dt
import json
import re
import sys

from core import rules
from core.data import COUPONS, DATA, KST, ORDER_LIST, ORDERS, POLICY_DOCS, PRODUCTS, SHIPMENTS

NOW = dt.datetime(2026, 11, 28, 14, 0, tzinfo=KST)  # 토요일
CUSTOMER_REASONS = {"단순변심", "사이즈 불만", "배송 지연 우려", "다른 상품으로 재주문", "출고 지연으로 고객 취소"}


def at(s):
    return dt.datetime.fromisoformat(s)


def make_order(items, status="배송완료", delivered="2026-11-24T12:00:00+09:00", shipping_fee=0, coupon=0, coupon_id=None,
               points=0, delivery="일반", region="일반", paid_at="2026-11-20T10:00:00+09:00", method="신용카드", claim=None):
    """테스트용 주문 (주문번호 ORD-TEST-*, shipments 에 없음 → 수령일은 상태 이력에서)"""
    lines = [{"line_id": f"ORD-TEST-L{i + 1}", "product_id": pid, "product_name": PRODUCTS[pid]["name"],
              "category": PRODUCTS[pid]["category"], "option": None, "quantity": 1, "unit_price": amt,
              "line_amount": amt, "line_status": status} for i, (pid, amt) in enumerate(items)]
    subtotal = sum(amt for _, amt in items)
    extra = rules.REGION_FEE.get(region, 0)
    history = [{"status": "결제완료", "at": paid_at}] + ([{"status": "배송완료", "at": delivered}] if delivered else [])
    return {"order_id": "ORD-TEST-0001", "customer_id": "C9999", "ordered_at": paid_at, "status": status, "delivery_type": delivery,
            "items": lines, "amounts": {"subtotal": subtotal, "coupon_discount": coupon, "shipping_fee": shipping_fee,
                                        "extra_shipping_fee": extra, "points_used": points,
                                        "paid_amount": subtotal - coupon + shipping_fee + extra - points},
            "coupon_id": coupon_id, "payment": {"method": method, "paid_at": paid_at},
            "shipping_address": {"region_type": region}, "claim": claim, "status_history": history}


# ------------------------------------------------------------------ 1. 정책 일치
def test_policy_constants_match_docs():
    assert rules.policy_drift(dt.date(2026, 11, 28)) == [], rules.policy_drift(dt.date(2026, 11, 28))


def test_policy_drift_detects_changed_value():
    docs = copy.deepcopy(POLICY_DOCS)
    ref = next(d for d in docs if d["meta"]["doc_id"] == "REF-001")
    ref["text"] = ref["text"].replace("**7일 이내**", "**14일 이내**")
    assert any("REF-001" in p and "7일" in p for p in rules.policy_drift(dt.date(2026, 11, 28), docs))


def test_policy_drift_detects_deprecated_doc():
    docs = copy.deepcopy(POLICY_DOCS)
    next(d for d in docs if d["meta"]["doc_id"] == "SHIP-001")["meta"]["status"] = "deprecated"
    assert any(p.startswith("SHIP-001") for p in rules.policy_drift(dt.date(2026, 11, 28), docs))


# ------------------------------------------------------------------ 2. 과거 기록 역검증
def test_shipping_fee_reproduces_all_orders():
    """200건 전부: SHIP-001(3,000원/30,000원) · SHIP-005(제주·도서산간) · SHIP-006(새벽) · SHIP-007(설치)"""
    for o in ORDER_LIST:
        d = rules.shipping_decision(o)
        assert d.verdict == rules.INFO, (o["order_id"], d.reason)


def test_refund_reproduces_recorded_claims():
    """반품 클레임의 기록된 환불액을 규칙이 재현. 정책과 기록이 다른 1건(상품별 반품비 혼합)은 '모호'로 넘겨야 함"""
    matched, ambiguous = [], []
    for o in ORDER_LIST:
        c = o.get("claim") or {}
        if c.get("type") not in {"반품", "부분반품"}:
            continue
        d = rules.refund_estimate(o, c["target_lines"], rules.reason_type(c["reason"]))
        if d.verdict == rules.AMBIGUOUS:
            ambiguous.append(o["order_id"])
            continue
        assert d.raw["refund"] == c["refund"]["amount"], (o["order_id"], d.raw, c["refund"])
        assert d.raw["points"] == c["refund"]["points_returned"], o["order_id"]
        matched.append(o["order_id"])
    assert len(matched) == 12 and ambiguous == ["ORD-20260911-0001"], (matched, ambiguous)


def test_recorded_customer_cancels_were_allowed():
    """고객이 취소한 주문은 취소 접수 시점에 규칙상 취소 가능했어야 함 (새벽배송 SHIP-006 기한 포함)"""
    count = 0
    for o in ORDER_LIST:
        c = o.get("claim") or {}
        if c.get("type") != "취소" or c.get("initiated_by") != "customer":
            continue
        when = at(c["requested_at"])
        status = [h["status"] for h in o["status_history"] if at(h["at"]) < when][-1]
        past = {**o, "status": status, "claim": None}
        d = rules.can_cancel(past, when)
        assert d.verdict in {rules.POSSIBLE, rules.CONDITIONAL}, (o["order_id"], d.reason)
        count += 1
    assert count == 17


def test_recorded_returns_were_within_window():
    """반품·교환 클레임은 접수 시점에 기한 이내였어야 함"""
    for o in ORDER_LIST:
        c = o.get("claim") or {}
        if c.get("type") not in {"반품", "부분반품", "교환"}:
            continue
        when, reason = at(c["requested_at"]), rules.reason_type(c["reason"])
        for line in o["items"]:
            if line["line_id"] not in c["target_lines"]:
                continue
            fresh = {**line, "line_status": "배송완료"}
            if c["type"] == "교환":
                d = rules.can_exchange({**o, "claim": None}, fresh, when, reason)
            else:
                d = rules.can_return(o, fresh, when, reason)
            assert d.verdict == rules.POSSIBLE, (o["order_id"], line["product_id"], d.reason)


def test_coupon_restore_matches_coupon_records():
    """쿠폰 데이터의 복원 기록(restored / restore_note)과 규칙 판단이 일치 (REF-017 1항 · CPN-010)"""
    checked = 0
    for c in COUPONS:
        o = ORDERS.get(c["used_order_id"] or "")
        claim = (o or {}).get("claim") or {}
        if claim.get("type") not in {"취소", "반품", "부분반품"}:
            continue
        d = rules.coupon_restore(o, c, claim["type"] != "부분반품", at(claim["requested_at"]), claim["type"])
        recorded = c["restored"] or "복원 (" in (c["restore_note"] or "")
        assert (d.verdict == rules.POSSIBLE) == recorded, (c["coupon_id"], d.reason, c["restore_note"])
        checked += 1
    restored_note = next(c for c in COUPONS if c["restored"])  # 복원된 쿠폰은 restore_note 에 원 주문이 있음
    o = ORDERS[restored_note["restore_note"].split()[0]]
    d = rules.coupon_restore(o, restored_note, True, at(o["claim"]["requested_at"]))
    assert d.verdict == rules.POSSIBLE and "연장 없음" in d.reason
    assert checked >= 2


def test_history_answers_never_use_deprecated_values():
    """과거 상담 이력(정보 충돌 오답: 14일·5,000원·50,000원)의 질문을 규칙에 넣으면 폐기 값이 나오지 않음"""
    history = json.loads((DATA / "knowledge/consultation_history.json").read_text(encoding="utf-8"))
    seen = 0
    for x in history:
        o = ORDERS.get(x.get("order_id") or "")
        if x["intent"] not in {"반품문의", "배송비문의"}:
            continue
        ds = rules.decide([x["intent"]], [o] if o and x["intent"] == "반품문의" else [], at(x["created_at"]), x["messages"][0]["text"])
        for d in ds:
            v = d.values
            assert "14일" not in v.get("반품 가능 기간", "") and v.get("반품 배송비") != "5,000원", (x["consultation_id"], v)
            assert "50,000원" not in v.get("무료배송 기준", "") and v.get("기본 배송비") != "2,500원", (x["consultation_id"], v)
        seen += 1
    assert seen >= 15


# ------------------------------------------------------------------ 3. 직접 만든 주문 — 반품
def test_return_deadline_with_weekday():
    o = make_order([("P005", 189000)])  # 의류 7일, 11/24 수령
    d = rules.can_return(o, o["items"][0], NOW)
    assert d.verdict == rules.POSSIBLE and d.values["반품 기한"] == "12월 1일(화)", d.values
    assert d.values["반품 배송비"] == "6,000원" and "택(Tag) 제거" in d.values["반품 불가 조건"]
    last_day = rules.can_return(o, o["items"][0], dt.datetime(2026, 12, 1, 23, 0, tzinfo=KST))
    next_day = rules.can_return(o, o["items"][0], dt.datetime(2026, 12, 2, 9, 0, tzinfo=KST))
    assert last_day.verdict == rules.POSSIBLE and next_day.verdict == rules.IMPOSSIBLE
    assert "기한" in next_day.reason and next_day.values["하자 접수 기한"] == "12월 24일(목)"


def test_product_condition_overrides_category():
    """REF-018: F/W 프로모션 상품은 30일 무료 반품 (카테고리 기본 7일·6,000원보다 우선)"""
    o = make_order([("P002", 89000)], delivered="2026-11-11T15:00:00+09:00")
    d = rules.can_return(o, o["items"][0], NOW)
    assert d.verdict == rules.POSSIBLE and d.values["반품 기한"] == "12월 11일(금)", d.values
    assert d.values["반품 배송비"] == "0원" and "REF-018" in d.refs and "30일" in d.reason


def test_not_returnable_categories():
    fresh = make_order([("P043", 29000)], delivered="2026-11-28T05:54:00+09:00", delivery="새벽")
    d = rules.can_return(fresh, fresh["items"][0], NOW)
    assert d.verdict == rules.IMPOSSIBLE and "단순변심 전체" in d.reason
    assert d.values["하자 접수 기한"] == "11월 29일(일) 05:54" and "24시간" in d.values["하자 접수 기간"]
    final = make_order([("P023", 59000)])
    assert rules.can_return(final, final["items"][0], NOW).verdict == rules.IMPOSSIBLE
    frozen = make_order([("P036", 15000)])
    assert "냉동식품" in rules.can_return(frozen, frozen["items"][0], NOW).reason


def test_installed_and_opened_block_return():
    o = make_order([("P063", 2390000)], delivery="설치", delivered="2026-11-27T15:00:00+09:00")
    shipment = {"delivered_at": "2026-11-27T15:00:00+09:00", "events": [{"status": "설치완료"}]}
    d = rules.can_return(o, o["items"][0], NOW, shipment=shipment)
    assert d.verdict == rules.IMPOSSIBLE and "설치 완료" in d.reason
    not_yet = rules.can_return(o, o["items"][0], NOW, shipment={"delivered_at": "2026-11-27T15:00:00+09:00", "events": []})
    assert not_yet.verdict == rules.POSSIBLE and not_yet.values["반품 배송비"] == "30,000원"  # 설치가전 상품별 반품비
    gadget = make_order([("P057", 35000)])
    assert rules.can_return(gadget, gadget["items"][0], NOW).verdict == rules.POSSIBLE
    opened = rules.can_return(gadget, gadget["items"][0], NOW, opened=True)
    assert opened.verdict == rules.IMPOSSIBLE and "박스 실링 개봉" in opened.reason


def test_multiple_block_reasons_are_all_reported():
    o = make_order([("P063", 2390000)], delivery="설치", delivered="2026-11-10T15:00:00+09:00")
    d = rules.can_return(o, o["items"][0], NOW, shipment={"delivered_at": "2026-11-10T15:00:00+09:00", "events": [{"status": "설치완료"}]})
    assert "설치 완료" in d.reason and "기한" in d.reason


def test_defect_return():
    o = make_order([("P057", 35000)], delivered="2026-11-09T12:00:00+09:00")
    change = rules.can_return(o, o["items"][0], NOW)
    defect = rules.can_return(o, o["items"][0], NOW, reason="하자")
    assert change.verdict == rules.IMPOSSIBLE and defect.verdict == rules.POSSIBLE
    assert defect.values["하자 접수 기한"] == "12월 9일(수)" and defect.values["반품 배송비"].startswith("0원")
    assert rules.reason_type("받자마자 불량이에요") == "하자" and rules.reason_type("색이 생각과 달라요") == "단순변심"


def test_not_received_yet():
    o = make_order([("P057", 35000)], status="배송중", delivered=None)
    d = rules.can_return(o, o["items"][0], NOW)
    assert d.verdict == rules.CONDITIONAL and "수령 후 7일" in d.reason and "박스 실링 개봉" in d.values["반품 불가 조건"]


# ------------------------------------------------------------------ 반품 배송비 · 환불액
def test_return_fee_variants():
    paid_shipping = make_order([("P005", 25000)], shipping_fee=3000)
    assert rules.return_fee(paid_shipping, paid_shipping["items"]).raw["fee"] == 3000      # 배송비 낸 주문: 편도만
    free = make_order([("P005", 45000)])
    assert rules.return_fee(free, free["items"]).raw["fee"] == 6000                          # 무료배송 전체 반품: 왕복
    sofa = make_order([("P073", 890000)], delivery="설치")
    assert rules.return_fee(sofa, sofa["items"]).raw["fee"] == 80000                         # 가구 상품별 반품비
    assert rules.return_fee(free, free["items"], "하자").raw["fee"] == 0                     # 하자: 회사 부담


def test_partial_return_shipping_threshold():
    """SHIP-001 4항: 부분 반품 후 남은 결제금액이 30,000원 미만이면 면제됐던 배송비 3,000원 추가 차감"""
    o = make_order([("P005", 25000), ("P009", 20000)])
    d = rules.refund_estimate(o, ["ORD-TEST-L2"])
    assert d.raw["refund"] == 20000 - 6000 and "초기배송비" in d.reason, d.reason
    big = make_order([("P005", 50000), ("P009", 20000)])
    assert rules.refund_estimate(big, ["ORD-TEST-L2"]).raw["refund"] == 20000 - 3000


def test_partial_return_coupon_rules():
    coupon = next(c for c in COUPONS if c["min_order_amount"] == 30000)
    o = make_order([("P005", 40000), ("P009", 20000)], coupon=6000, coupon_id=coupon["coupon_id"])
    d = rules.refund_estimate(o, ["ORD-TEST-L1"])  # 남은 상품금액 20,000원 < 최소 30,000원 → 쿠폰 전액 차감 (REF-017 3항)
    assert d.values["쿠폰할인 안분 차감"] == "6,000원", d.values
    ok = rules.refund_estimate(o, ["ORD-TEST-L2"])  # 남은 40,000원 ≥ 30,000원 → 비율 안분 6,000×20,000/60,000
    assert ok.values["쿠폰할인 안분 차감"] == "2,000원" and ok.raw["refund"] == 20000 - 2000 - 3000
    assert rules.coupon_restore(o, coupon, False, NOW).verdict == rules.IMPOSSIBLE


def test_ambiguous_cases_are_not_decided():
    points = make_order([("P005", 40000), ("P009", 20000)], points=2000)
    assert rules.refund_estimate(points, ["ORD-TEST-L2"]).verdict == rules.AMBIGUOUS   # 부분 반품 적립금 배분 규칙 없음
    jeju = make_order([("P005", 45000)], region="제주")
    assert rules.refund_estimate(jeju, ["ORD-TEST-L1"]).verdict == rules.AMBIGUOUS     # 단순변심 시 지역 추가비 환불 규칙 없음
    mixed = make_order([("P005", 45000), ("P073", 890000)])
    assert rules.return_fee(mixed, mixed["items"]).verdict == rules.AMBIGUOUS          # 상품별 반품비 혼합


# ------------------------------------------------------------------ 취소 · confirm
def test_cancel_by_status():
    paid = make_order([("P005", 45000)], status="결제완료", delivered=None)
    d = rules.can_cancel(paid, NOW)
    assert d.verdict == rules.POSSIBLE and d.values["환불 예정 금액"] == "45,000원" and "3~5 영업일" in d.values["환불 소요"]
    assert "해당 없음" in d.values["품절 보상(CPN-006)"]
    preparing = make_order([("P005", 45000)], status="상품준비중", delivered=None)
    assert rules.can_cancel(preparing, NOW).verdict == rules.CONDITIONAL
    shipping = make_order([("P057", 35000)], status="배송중", delivered=None)
    assert rules.can_cancel(shipping, NOW).verdict == rules.IMPOSSIBLE
    assert rules.can_cancel(make_order([("P005", 45000)], status="취소완료"), NOW).verdict == rules.IMPOSSIBLE


def test_custom_made_cancel():
    """REF-015 2항: 주문제작은 결제완료(제작 착수 전)에만 취소 가능"""
    paid = make_order([("P078", 590000)], status="결제완료", delivered=None, delivery="설치")
    making = make_order([("P078", 590000)], status="상품준비중", delivered=None, delivery="설치")
    assert rules.can_cancel(paid, NOW).verdict == rules.POSSIBLE
    d = rules.can_cancel(making, NOW)
    assert d.verdict == rules.IMPOSSIBLE and "주문제작" in d.reason and "REF-015" in d.refs
    mixed = make_order([("P078", 590000), ("P005", 45000)], status="상품준비중", delivered=None)
    assert rules.can_cancel(mixed, NOW).verdict == rules.AMBIGUOUS


def test_dawn_delivery_cancel_deadline():
    """SHIP-006 5항: 결제 후 1시간 이내 또는 밤 11시 이전 중 빠른 시점"""
    o = make_order([("P043", 49800)], status="결제완료", delivered=None, delivery="새벽", paid_at="2026-11-27T21:39:00+09:00")
    ok = rules.can_cancel(o, at("2026-11-27T22:30:00+09:00"))
    assert ok.verdict == rules.POSSIBLE and ok.values["취소 기한"] == "11월 27일(금) 22:39"
    assert rules.can_cancel(o, at("2026-11-27T22:45:00+09:00")).verdict == rules.IMPOSSIBLE
    late = make_order([("P043", 49800)], status="결제완료", delivered=None, delivery="새벽", paid_at="2026-11-27T22:30:00+09:00")
    assert rules.can_cancel(late, at("2026-11-27T22:40:00+09:00")).values["취소 기한"] == "11월 27일(금) 23:00"
    after = make_order([("P043", 49800)], status="결제완료", delivered=None, delivery="새벽", paid_at="2026-11-27T23:10:00+09:00")
    assert rules.can_cancel(after, at("2026-11-27T23:20:00+09:00")).verdict == rules.AMBIGUOUS


def test_needs_confirm_only_for_executable_cancel():
    paid = make_order([("P005", 45000)], status="결제완료", delivered=None)
    shipping = make_order([("P057", 35000)], status="배송중", delivered=None)
    yes, why = rules.needs_confirm(["주문취소"], rules.decide(["주문취소"], [paid], NOW))
    assert yes and "REF-003" in why
    assert not rules.needs_confirm(["주문취소"], rules.decide(["주문취소"], [shipping], NOW))[0]
    assert not rules.needs_confirm(["반품문의"], rules.decide(["반품문의"], [paid], NOW))[0]


def test_cancel_refused_shows_return_conditions():
    """REF-003 3항: 배송중이면 취소 불가 → 수령 후 반품 조건(개봉 시 불가 등)을 함께 판단"""
    o = make_order([("P057", 35000)], status="배송중", delivered=None)
    ds = rules.decide(["주문취소"], [o], NOW)
    assert [d.topic for d in ds] == ["취소", "반품"] and ds[1].verdict == rules.CONDITIONAL
    assert "박스 실링 개봉" in ds[1].values["반품 불가 조건"]


# ------------------------------------------------------------------ 교환 · 배송지 · 배송비 · 환불 진행
def test_exchange_rules():
    o = make_order([("P018", 129000)])
    d = rules.can_exchange(o, o["items"][0], NOW)
    assert d.verdict == rules.POSSIBLE and d.values["교환 배송비"] == "6,000원" and d.values["교환 기한"] == "12월 1일(화)"
    claimed = make_order([("P018", 129000)], claim={"type": "교환", "status": "교환요청", "exchange_to_option": {"사이즈": "270"},
                                                   "exchange_fee": 6000, "target_lines": ["ORD-TEST-L1"]})
    again = rules.can_exchange(claimed, claimed["items"][0], NOW, target_option={"색상": "블랙"})
    assert again.verdict == rules.IMPOSSIBLE and "1회" in again.reason and again.values["기존 교환 옵션"] == "사이즈 270"
    assert again.required() == ["교환요청", "6,000원"]  # 진행 중 클레임 상태 + 비용은 답변에 꼭
    assert rules.can_exchange(o, o["items"][0], NOW, target_option={"색상": "블랙"}).verdict == rules.IMPOSSIBLE  # 없는 옵션
    assert rules.can_exchange(o, o["items"][0], NOW, target_option={"사이즈": "260"}).verdict == rules.POSSIBLE
    final = make_order([("P023", 59000)])
    assert "Final Sale" in rules.can_exchange(final, final["items"][0], NOW).reason
    promo = make_order([("P002", 89000)], delivered="2026-11-11T15:00:00+09:00")
    assert rules.can_exchange(promo, promo["items"][0], NOW).values["교환 배송비"] == "0원"


def test_address_change():
    paid = make_order([("P005", 45000)], status="결제완료", delivered=None)
    d = rules.can_change_address(paid)
    assert d.verdict == rules.POSSIBLE and "마이페이지" in d.values["변경 방법"]
    assert rules.can_change_address(make_order([("P005", 45000)], status="배송중", delivered=None)).verdict == rules.IMPOSSIBLE


def test_shipping_general_and_region():
    g = rules.shipping_decision(None)
    assert g.values["기본 배송비"] == "3,000원" and "30,000원 이상" in g.values["무료배송 기준"]
    island = make_order([("P005", 45000)], region="도서산간")
    d = rules.shipping_decision(island)
    assert d.values["지역 추가 배송비"] == "5,000원" and "1~2 영업일" in d.values["지역 추가 소요"]
    assert rules.shipping_fee(29000) == (3000, 0) and rules.shipping_fee(30000) == (0, 0)
    assert rules.shipping_fee(39000, "새벽") == (3500, 0) and rules.shipping_fee(10000, "설치", "제주") == (0, 3000)


def test_refund_period_and_status():
    assert rules.refund_period("신용카드") == "3~5 영업일" and rules.refund_period("무통장입금") == "1~2 영업일"
    assert rules.refund_period("네이버페이") == "1~3 영업일" and rules.refund_period("모르는수단") is None
    assert rules.refund_period("휴대폰결제", at("2026-11-02T10:00:00+09:00"), NOW).startswith("즉시")
    assert rules.refund_period("휴대폰결제", at("2026-10-30T10:00:00+09:00"), NOW).startswith("계좌")
    done = next(o for o in ORDER_LIST if (o.get("claim") or {}).get("refund", {}) and o["claim"]["refund"].get("approved_at")
                and o["payment"]["method"] == "신용카드")
    d = rules.refund_status(done, NOW)
    assert "3~5 영업일" in d.values["환불 소요"] and d.values["환불 예정일"].endswith(")")


def test_general_return_policy_without_order():
    ds = rules.decide(["회원등급", "반품문의"], [], NOW)
    assert len(ds) == 1 and ds[0].values["회원 등급별 반품비 면제"].startswith("없음") and "6,000원" in ds[0].values["반품 배송비"]


# ------------------------------------------------------------------ 출력 형식
def test_decision_output_format():
    o = make_order([("P002", 89000)], delivered="2026-11-11T15:00:00+09:00")
    d = rules.can_return(o, o["items"][0], NOW)
    fact = d.fact()
    assert set(fact) == {"판단", "대상", "결론", "이유", "근거", "값"} and fact["결론"] == "가능"
    line = d.line()
    assert line.startswith("반품 가능: ORD-TEST-0001 P002") and "REF-018" in line and "반품 기한 12월 11일(금)" in line
    assert d.required() == ["12월 11일(금)", "0원"]
    assert len(d.refs) == len(set(d.refs))


def test_required_contract_for_verify():
    """메인 C1·C2: 규칙은 필수 사실을 내보내기만 함. 5번 verify 는 [k for k in keys if k in values] 와 required() 를 짝지음
    → 모든 판단에서 길이가 같아야 이름이 어긋나지 않음. verify 가 import 되면 Need 변환·템플릿 보정까지 확인"""
    orders = [make_order([("P005", 189000)]), make_order([("P023", 59000)]), make_order([("P005", 45000), ("P073", 890000)]),
              make_order([("P005", 45000)], status="결제완료", delivered=None)]
    ds = [d for o in orders for d in rules.decide(["주문취소", "반품문의", "교환문의", "배송비문의"], [o], NOW)]
    claimed = [o for o in ORDER_LIST if (o.get("claim") or {}).get("refund")]
    ds += [d for o in claimed for d in rules.decide(["환불조회", "쿠폰문의"], [o], NOW)]
    ds += rules.decide(["반품문의", "배송비문의"], [], NOW)
    for d in ds:
        names = [k for k in d.keys if k in d.values]
        assert len(names) == len(d.required()) and all(isinstance(v, str) and v for v in d.required()), d.line()
        # v8 검증은 표기를 문자열 그대로 찾으므로 필수 값은 짧은 원자 표기여야 함 ('3~5 영업일 (환불 승인 후…)' 같은 설명문 금지)
        assert all(len(v) <= 25 and " (" not in v for v in d.required()), (d.head, d.required())
    try:
        from core import verify
    except SyntaxError:  # 5번이 편집 중일 때 — 계약 검사는 위에서 끝남
        print("    (core/verify.py 를 불러올 수 없어 통합 확인은 건너뜀)")
        return
    needs = verify.required_items({}, ["반품문의"], decisions=rules.decide(["반품문의"], orders[:1], NOW))
    assert {(n.name, n.value) for n in needs if n.source == "규칙"} >= {("반품 기한", "12월 1일(화)"), ("반품 배송비", "6,000원")}
    patched = verify.patch_missing("반품 가능합니다.", [n for n in needs if n.source == "규칙"])
    assert "12월 1일(화)" in patched and patched.startswith("반품 가능합니다.")


def test_ambiguous_amount_is_pending_not_escalated():
    """정책에 계산 규칙이 없는 금액 → '모호' + '확정 금액 회수·검수 후 안내' (상담원 연결 문구 없음)"""
    mixed = make_order([("P005", 45000), ("P073", 890000)])
    d = rules.refund_estimate(mixed, ["ORD-TEST-L1", "ORD-TEST-L2"])
    assert d.verdict == rules.AMBIGUOUS and d.values["확정 금액"] == rules.PENDING_AMOUNT
    assert d.required() == [rules.PENDING_AMOUNT] and "상담원" not in d.reason + json.dumps(d.values, ensure_ascii=False)


def test_live_effective_status_and_shipments():
    """메인 C3: 3번 live 가 있으면 상태는 live.effective(order), 수령일은 live.shipments 우선. 실시간 확인 실패면 배송 원본으로 우회하지 않음"""
    from core.live import LiveFacts, reconcile
    cached = make_order([("P005", 45000)], status="배송중", delivered=None)  # 주문서 캐시는 배송중
    ship = copy.deepcopy(SHIPMENTS["ORD-20260901-0001"])
    ship.update(order_id=cached["order_id"], status="배송완료", delivered_at="2026-11-24T12:00:00+09:00")
    ship["events"][-1]["at"] = "2026-11-24T12:00:00+09:00"
    lv = LiveFacts({}, orders={cached["order_id"]: reconcile(cached, ship, NOW)})
    cancel, ret = rules.decide(["주문취소", "반품문의"], [cached], NOW, live=lv)
    assert cancel.verdict == rules.IMPOSSIBLE and "shipments.status" in cancel.refs  # 캐시만 보면 '배송중'
    assert ret.verdict == rules.POSSIBLE and ret.values["반품 기한"] == "12월 1일(화)"
    down = make_order([("P005", 45000)], status="배송중", delivered=None)
    down["order_id"] = "ORD-20260901-0001"  # 배송 원본에는 9월 배송완료 기록이 있는 주문번호
    lv_down = LiveFacts({}, orders={down["order_id"]: reconcile(down, {"error": "TIMEOUT"}, NOW)})
    d = rules.decide(["반품문의"], [down], NOW, live=lv_down)[0]
    assert d.verdict == rules.CONDITIONAL and "실시간 배송 확인 불가" in d.reason
    assert rules.decide(["반품문의"], [down], NOW)[0].verdict == rules.IMPOSSIBLE  # live 없으면 원본 기록으로 판단


def test_adapters_for_other_areas():
    """8번 trace(Span.decide_all) 튜플 형식 · 5번 escalation_check(denied=) 입력"""
    final = make_order([("P023", 59000)])
    ds = rules.decide(["반품문의"], [final], NOW)
    what, reason, by, intervened, basis = ds[0].trace_item()
    assert what.startswith("반품 불가: ORD-TEST-0001 P023") and by == "code" and intervened is False
    assert "REF-016" in basis and "product_return_conditions[P023]" in basis
    assert rules.policy_denied(ds) and not rules.policy_denied(rules.decide(["반품문의"], [make_order([("P005", 45000)])], NOW))
    reasons = rules.denied_reasons(ds)  # 5번 E05 판단·상담 요약에 쓰는 정책상 불가 사유
    assert len(reasons) == 1 and "Final Sale" in reasons[0] and "REF-016" in reasons[0] and "product_return" not in reasons[0]


# ------------------------------------------------------------------ v16 결론 문장 (canonical_conclusions)
def _doc_texts(today=dt.date(2026, 11, 28)):
    """approved·적용 기간 안 문서 본문 (** · ` 제거) — 결론 문장의 원문 구절은 여기의 부분 문자열이어야 함"""
    from core.search import is_active
    return {d["meta"]["doc_id"]: re.sub(r"\*\*|`", "", d["text"]) for d in POLICY_DOCS if is_active(d["meta"], today)}


def test_canonical_phrases_are_policy_substrings():
    """과적합 방지: 모든 결론 템플릿의 원문 구절·핵심 표기는 근거 문서(doc_id) 본문에 그대로 있어야 함.
    예외는 confirm 질문 하나뿐이며, 그 템플릿도 정책 구절(REF-003 6항)은 원문에서 가져와야 함"""
    docs = _doc_texts()
    for key, (phrases, cores, templates) in rules.CANON.items():
        for doc_id, text in phrases:
            assert doc_id in docs and text in docs[doc_id], (key, doc_id, text)
        for doc_id, text in cores:
            if key in rules.CANON_EXCEPTIONS and doc_id is None:
                continue  # 질문 표지('까요?') — 원문 근거 없음 (제안서에 명시)
            assert doc_id in docs and text in docs[doc_id], (key, doc_id, text)
        for tpl in templates.values():
            assert all(f"<p{i + 1}>" in tpl for i in range(len(phrases))), (key, tpl)
    assert rules.CANON_EXCEPTIONS == {"확인 요청"}


def _all_decisions():
    out = []
    for o in ORDER_LIST:
        for intents in (["주문취소"], ["반품문의", "교환문의"], ["배송비문의", "배송지변경"], ["환불조회", "쿠폰문의"]):
            out += rules.decide(intents, [o], NOW)
            out += rules.decide(intents, [o], NOW, reason="하자")
    synthetic = [make_order([("P078", 590000)], status="상품준비중", delivered=None, delivery="설치"),
                 make_order([("P043", 49800)], status="결제완료", delivered=None, delivery="새벽", paid_at="2026-11-28T09:00:00+09:00")]
    out += [d for o in synthetic for d in rules.decide(["주문취소"], [o], NOW)]
    gadget = make_order([("P057", 35000)])
    out.append(rules.can_return(gadget, gadget["items"][0], NOW, opened=True))
    out.append(rules.can_exchange(gadget, gadget["items"][0], NOW, target_option={"색상": "블랙"}))
    return out + rules.decide(["반품문의", "배송비문의"], [], NOW)


def test_every_conclusion_quotes_its_phrases():
    """만들어진 결론 문장은 템플릿의 원문 구절을 빠짐없이 그대로 포함하고, 채우지 못한 자리(<…>)가 없어야 함"""
    n = 0
    for d in _all_decisions():
        for key, sentence, alts in d.conclusions():
            phrases, cores, _ = rules.CANON[key]
            assert all(text in sentence for _, text in phrases), (key, sentence)
            assert "<" not in sentence and alts[0] == sentence and set(t for _, t in cores) <= set(alts[1:]), (key, sentence)
            n += 1
    assert n > 200


def test_conclusions_cover_all_decision_types():
    """같은 규칙을 모든 판단 유형에 일괄 적용 — 원문 구절이 있는 판단 유형은 전부 결론 문장을 가짐"""
    topics = {d.topic for d in _all_decisions() if d.canon}
    assert topics >= {"취소", "반품", "교환", "추가 교환", "배송비", "배송지 변경", "쿠폰 복원", "환불 진행", "반품 정책"}, topics
    used = {k for d in _all_decisions() for k in d.canon}
    assert set(rules.CANON) - used - rules.CANON_EXCEPTIONS <= {"반품·임박", "반품·개봉뷰티", "반품·개봉도서", "반품·개봉위생",
                                                                "환불·적립금", "환불·휴대폰", "쿠폰·무료배송", "교환·하자"}
    no_canon = [d for d in _all_decisions() if not d.canon and d.verdict not in {rules.AMBIGUOUS}]
    assert all(d.reason.startswith("이미") for d in no_canon if d.topic in {"취소", "반품"}), [d.line() for d in no_canon][:3]


def test_canonical_flag_off_keeps_v11_facts():
    """플래그가 꺼지면(v11~v14) 사실·필수 표기가 그대로 — 결론 문장은 fact(canonical=True) 에서만"""
    o = make_order([("P005", 189000)])
    d = rules.can_return(o, o["items"][0], NOW)
    assert "결론 문장" not in d.fact() and d.required() == ["12월 1일(화)", "6,000원"]
    assert d.fact(canonical=True)["결론 문장"] == ["단순변심 반품은 상품 수령일로부터 7일 이내 신청할 수 있습니다 "
                                                 "(수령일 11월 24일(화) · 반품 기한 12월 1일(화))."]


def test_conclusion_items_feed_verify():
    """결론 문장 → 5번 verify 필수 사실(Need.alts): 원문 핵심 표기를 쓰면 충족, 없으면 템플릿 보정이 문장을 덧붙임.
    confirm 이면 확인 질문(유일한 예외 문장)이 추가됨"""
    from core import verify
    paid = make_order([("P005", 45000)], status="결제완료", delivered=None)
    ds = rules.decide(["주문취소"], [paid], NOW)
    items = rules.conclusion_items(ds, confirm=True)
    assert [i[1] for i in items] == ["결론", "확인 질문"] and items[1][2].endswith("주문 취소를 실행할까요?")
    assert "명시적 의사 확인 후 실행" in items[1][2]  # 질문 앞 문장은 REF-003 6항 표현
    needs = verify.required_items({}, ["주문취소"], ds + items)
    concl = next(n for n in needs if n.name == "결론")
    assert concl.alts and verify.satisfied(concl, "결제완료라 즉시 취소되며 전액 환불됩니다.")
    assert not verify.satisfied(concl, "취소 가능합니다.")
    patched = verify.patch_missing("취소 가능합니다.", [concl])
    assert "즉시 취소되며 전액 환불됩니다" in patched
    assert rules.conclusion_items(ds, confirm=False)[-1][1] == "결론"


def test_deterministic():
    """같은 입력이면 같은 판단 (LLM 없음) — 100회 반복"""
    o = ORDERS[next(iter(ORDERS))]
    first = [d.fact() for d in rules.decide(["반품문의", "교환문의", "배송비문의"], [o], NOW)]
    assert all([d.fact() for d in rules.decide(["반품문의", "교환문의", "배송비문의"], [o], NOW)] == first for _ in range(100))


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, func in tests:
        try:
            func()
            print(f"  ✅ {name}")
        except Exception as e:  # 실패해도 나머지 계속
            failed += 1
            print(f"  ❌ {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} 통과")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
