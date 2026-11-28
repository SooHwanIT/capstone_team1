"""core/verify.py 오프라인 테스트 (LLM 없음) — uv run python -m tests.test_verify

네 종류로 검증한다.
1. v8 확장: 날짜+시각 분리 버그 수정, 출처가 엇갈릴 때 실시간 상태를 필수 사실로
2. 역방향 검증: 답변의 금액·날짜·시각·기간·ID 가 조회 결과/approved 문서에 있는지, 근거 없는 약속·처리 완료·상태 불일치
3. 예외 처리: 도구 오류별 안내(MAN-003 2항), 요일 오류 결정론 보정 (범위 밖 판단은 6번 소관이라 여기서 안 봄)
4. 에스컬레이션: MAN-001 E01~E11 판단 + v7 escalation_code 와 같은 결과(E10·E07·E06) + 6번·3번 신호(E08·E11) + action 우선순위(C7)
5. 필수 사실 단일 출처(C2): 조회 결과 + 4번 Decision.required() + 2번 체크리스트 병합, 생성 전 안내(required_hint)
예시 문장은 consultation_history(개발용)·정책 문서·직접 만든 문장. 평가셋 문항·주문은 쓰지 않는다.

  --replay : 최신 runs/v*.json 답변을 도구 재실행으로 복원한 근거와 대조해 검출 건수만 출력 (측정용, assert 없음)
"""
import datetime as dt
import glob
import json
import sys
from types import SimpleNamespace

from core import verify
from core.data import KST, ORDER_LIST, ORDERS, load_json

NOW = dt.datetime(2026, 11, 28, 14, 0, tzinfo=KST)  # 토요일
HISTORY = {x["consultation_id"]: x for x in load_json("knowledge/consultation_history.json")}

SHIP_DONE = {"carrier": "한진택배", "tracking_number": "123456789012", "status": "배송완료", "is_delayed": False,
             "estimated_delivery_date": "11월 26일(목)", "delivered_at": "11월 25일(수) 15:20", "delay_compensation": None}
SHIP_DELAYED_PAID = {"carrier": "CJ대한통운", "status": "배송완료", "is_delayed": True, "estimated_delivery_date": "11월 11일(수)",
                     "delivered_at": "11월 17일(화) 13:51",
                     "delay_compensation": {"eligible": True, "late_business_days": 4, "type": "적립금", "amount": 2000,
                                            "policy": "CPN-004", "status": "지급완료", "paid_at": "11월 18일(수) 10:00"}}
CALLBACK = {"reason_code": "E10", "status": "운영 시간 외 — 상담 예약(콜백) 접수", "callback_at": "11월 30일(월) 09:00",
            "operating_hours": "평일 09:00~18:00 (점심 12:00~13:00, 주말·공휴일 휴무)", "phone": "1588-0000"}
DOC_REFUND = {"doc_id": "REF-004", "status": "approved", "text": "신용/체크카드: 3~5 영업일, 계좌이체: 1~2 영업일"}
DOC_OLD = {"doc_id": "CPN-008", "status": "deprecated", "text": "1일 이상 지연 시 5,000원 할인 쿠폰 지급"}


def facts_of(**kw):
    return {"주문 목록": [{"order_id": "ORD-20991101-0001", "status": kw.pop("order_status", "배송완료"), "items": ["테스트 상품 (P001)"]}], **kw}


# ------------------------------------------------------------------ 1. v8 확장
def test_split_when_bug_fixed():
    """v8 의 split(' ')[0] 은 '11월'만 남김 → 날짜(요일)와 시각을 온전히 분리"""
    assert verify.split_when("11월 17일(화) 15:20") == ("11월 17일(화)", "15:20")
    assert verify.split_when("12월 3일(목)") == ("12월 3일(목)", None)
    assert verify.split_when(None) == (None, None)


def test_required_callback_date_not_month_only():
    req = verify.required_facts({"상담원 연결": CALLBACK}, ["상담원연결"])
    assert "11월 30일(월)" in req and "11월" not in req, req
    assert {"평일", "09:00", "18:00"} <= set(req)  # MAN-002 1항: 운영 시간은 요일 조건까지 한 단위


def test_e08_connection_requires_password_notice():
    """MAN-005 4항: 계정 도용 의심(E08) 연결 시 비밀번호 변경 안내 — 빠지면 안내 문장을 덧붙임"""
    e08 = {**CALLBACK, "reason_code": "E08", "status": "당직 상담원 즉시 연결", "callback_at": None}
    chk = verify.check_answer("보안 담당 상담원에게 바로 연결해 드렸습니다.", {"상담원 연결": e08}, [], [], now=NOW)
    assert [n.value for n in chk.missing] == ["비밀번호"]
    fixed = verify.deterministic_fix("보안 담당 상담원에게 바로 연결해 드렸습니다.", chk, {"상담원 연결": e08})
    assert "비밀번호를 변경" in fixed and "보안 안내" not in fixed, fixed


def test_required_immediate_connection_needs_no_hours():
    now_ok = {**CALLBACK, "status": "상담원 즉시 연결", "callback_at": None}
    assert verify.required_facts({"상담원 연결": now_ok}, ["상담원연결"]) == []


def test_required_delivery_time_only_for_tracking():
    f = facts_of(**{"ORD-20991101-0001 배송": SHIP_DONE})
    assert {"ORD-20991101-0001", "한진택배", "11월 25일(수)", "15:20"} <= set(verify.required_facts(f, ["배송조회"]))
    assert "15:20" not in verify.required_facts(f, ["보상요구"])


def test_required_skips_tool_errors():
    f = {"ORD-20991101-0001 배송": {"error": "NO_SHIPMENT"}, "P001 반품 조건": {"error": "NOT_FOUND"}}
    assert verify.required_facts(f, ["배송조회", "반품문의"]) == []


def test_required_refund_date_not_month_only():
    detail = {"order_id": "ORD-20991101-0001", "status": "환불완료",
              "claim": {"refund": {"amount": 46000, "expected_by": "12월 3일(목)"}}}
    req = verify.required_facts({"ORD-20991101-0001 주문 상세": detail}, ["환불조회"])
    assert req == ["46,000원", "12월 3일(목)"], req


def test_required_coupon_restore_status():
    """쿠폰 복원 문의: 대상 주문에 쓰인 쿠폰의 이름과 복원/만료 여부 (CPN-010)"""
    coupons = [{"coupon_id": "CP-1", "name": "가을 할인", "status": "사용가능", "used_order_id": None, "restored": True},
               {"coupon_id": "CP-2", "name": "등급 할인", "status": "만료", "used_order_id": "ORD-20991001-0001", "restored": False},
               {"coupon_id": "CP-3", "name": "다른 주문 쿠폰", "status": "사용완료", "used_order_id": "ORD-20990901-0001", "restored": False}]
    coupons[0]["used_order_id"] = "ORD-20991101-0001"
    f = {"ORD-20991101-0001 주문 상세": {"order_id": "ORD-20991101-0001", "status": "취소완료"},
         "ORD-20991001-0001 주문 상세": {"order_id": "ORD-20991001-0001", "status": "취소완료"}, "쿠폰": coupons}
    req = verify.required_facts(f, ["쿠폰문의"])
    assert {"가을 할인", "복원", "등급 할인", "만료"} <= set(req) and "다른 주문 쿠폰" not in req, req


def test_required_action_status():
    """취소·배송지 변경은 현재 주문 상태가 판단 근거 (REF-003 · SHIP-008)"""
    f = facts_of(order_status="결제완료", **{"ORD-20991101-0001 배송": {**SHIP_DONE, "status": "출고전", "delivered_at": None}})
    assert "결제완료" in verify.required_facts(f, ["배송지변경"])
    assert "결제완료" not in verify.required_facts(f, ["배송조회"])


def test_stale_order_status_requires_live_status():
    """주문 상태(캐시) 배송중 vs 배송 조회(실시간) 배송완료 → 배송완료를 반드시 말해야 함"""
    f = facts_of(order_status="배송중", **{"ORD-20991101-0001 배송": SHIP_DONE})
    assert verify.stale_orders(f) == [("ORD-20991101-0001", "배송중", "배송완료")]
    assert "배송완료" in verify.required_facts(f, ["배송조회"])
    chk = verify.check_answer("고객님 주문은 아직 배송중입니다.", f, [], ["배송조회"], now=NOW)
    assert [k for k, _, _ in chk.risks] == ["주문 상태 불일치"], chk.risks


def test_lifecycle_status_is_not_stale():
    """구매확정 vs 배송완료는 정상 수명주기 → 불일치 아님"""
    f = facts_of(order_status="구매확정", **{"ORD-20991101-0001 배송": SHIP_DONE})
    assert verify.stale_orders(f) == []


# ------------------------------------------------------------------ 2. 역방향 검증
def test_extract_claims_normalizes():
    c = verify.extract_claims("30,000원 이상 무료, 3만원, 10% 할인, 11월 30일(월) 오전 4시 39분, 밤 11시, 18:00, 3~5 영업일, 24시간, ORD-20991101-0001")
    assert c["금액"] == {30000}
    assert c["비율"] == {10.0}
    assert c["날짜"] == {(11, 30)}
    assert c["시각"] == {"04:39", "23:00", "18:00"}, c["시각"]
    assert c["기간"] == {("영업일", "3~5"), ("시간", "24")}, c["기간"]  # '24시간'은 시각이 아님
    assert c["주문번호"] == {"ORD-20991101-0001"}


def test_hallucinated_compensation_history_case():
    """CS-0014 류: 근거 없는 '10,000원 쿠폰 지급' 약속 (CPN-007 3항 위반)"""
    bot = HISTORY["CS-0014"]["messages"][1]["text"]
    chk = verify.check_answer(bot, {}, [], ["보상요구"], query=HISTORY["CS-0014"]["messages"][0]["text"], now=NOW)
    assert ("금액", "10,000원") in chk.unsupported
    assert [k for k, _, _ in chk.risks] == ["근거 없는 보상 약속"]
    assert chk.needs_rewrite


def test_grounded_compensation_passes():
    f = facts_of(**{"ORD-20991101-0001 배송": SHIP_DELAYED_PAID})
    chk = verify.check_answer("배송 지연 보상으로 11월 18일에 적립금 2,000원이 지급되었습니다. 4일 지연되었습니다.", f, [], ["보상요구"], now=NOW)
    assert not chk.risks and not chk.unsupported, verify.trace_line(chk)


def test_deprecated_doc_is_not_evidence():
    """approved 가 아닌 문서의 수치는 근거가 아님"""
    chk = verify.check_answer("지연 시 5,000원 쿠폰을 받을 수 있어요.", {}, [DOC_OLD], ["배송지연"], now=NOW)
    assert ("금액", "5,000원") in chk.unsupported


def test_numeric_fields_and_docs_are_evidence():
    f = {"P001 반품 조건": {"simple_change_window_days": 7, "defect_window_days": 30, "return_shipping_fee": 6000}}
    chk = verify.check_answer("단순변심은 7일, 하자는 30일 이내이며 왕복 6,000원입니다. 카드 환불은 3~5 영업일 걸립니다.",
                              f, [DOC_REFUND], ["반품문의"], now=NOW)
    assert not chk.unsupported, chk.unsupported


def test_customer_words_can_be_echoed():
    chk = verify.check_answer("받으신 지 2주가 지나셨군요.", {}, [], ["반품문의"], query="받은지 2주 됐는데 반품돼요?", now=NOW)
    assert not chk.unsupported


def test_false_escalation_promise():
    """상담원 연결을 하지 않았는데 '연결하겠다'고 단정 → 위험. 조건부 제안은 허용"""
    chk = verify.check_answer("확인을 위해 상담원 연결을 진행하겠습니다.", facts_of(), [], ["반품문의"], now=NOW)
    assert [k for k, _, _ in chk.risks] == ["상담원 연결 허위 안내"]
    for ok in ["상담원 연결을 원하시면 말씀해 주세요.", "추가 문의가 있으시다면 상담원 연결을 도와드리겠습니다."]:
        assert not verify.check_answer(ok, facts_of(), [], ["반품문의"], now=NOW).risks, ok


def test_callback_must_not_be_called_immediate():
    f = {"상담원 연결": CALLBACK}
    bad = verify.check_answer("지금 바로 상담원과 연결해 드리겠습니다.", f, [], ["상담원연결"], now=NOW)
    assert "연결 방식 불일치" in [k for k, _, _ in bad.risks]
    good = verify.check_answer("지금은 운영 시간 외라 바로 연결은 어렵고, 11월 30일(월) 09:00 콜백으로 예약했습니다. 평일 09:00~18:00 운영합니다.",
                               f, [], ["상담원연결"], now=NOW)
    assert not good.risks and not good.missing, verify.trace_line(good)


def test_false_completion():
    f = facts_of(order_status="결제완료", **{"ORD-20991101-0001 주문 상세": {"order_id": "ORD-20991101-0001", "status": "결제완료"}})
    assert "처리 완료 허위 안내" in [k for k, _, _ in verify.check_answer("주문이 취소되었습니다.", f, [], ["주문취소"], now=NOW).risks]
    assert not verify.check_answer("취소가 완료되면 전액 환불됩니다. 진행할까요?", f, [], ["주문취소"], now=NOW).risks
    done = {"ORD-20991101-0001 주문 상세": {"order_id": "ORD-20991101-0001", "status": "취소완료"}}
    assert not verify.check_answer("해당 주문은 취소되었습니다.", done, [], ["쿠폰문의"], now=NOW).risks


def test_cancelled_other_order_is_not_basis():
    """주문 목록의 다른 주문이 취소완료여도 대상 주문의 취소 완료 근거가 아님"""
    f = {"주문 목록": [{"order_id": "ORD-20991001-0001", "status": "취소완료"}],
         "ORD-20991101-0001 주문 상세": {"order_id": "ORD-20991101-0001", "status": "결제완료"}}
    assert verify.check_answer("주문이 취소되었습니다.", f, [], ["주문취소"], now=NOW).risks


def test_delivered_order_must_not_get_eta():
    f = facts_of(**{"ORD-20991101-0001 배송": SHIP_DONE})
    assert verify.check_answer("도착 예정일은 11월 26일(목)입니다.", f, [], ["배송조회"], now=NOW).risks
    assert not verify.check_answer("원래 도착 예정일은 11월 26일(목)이었으나 11월 25일(수) 15:20에 배송완료되었습니다.",
                                   f, [], ["배송조회"], now=NOW).risks


def test_trace_line_is_one_line_with_reason():
    chk = verify.check_answer(HISTORY["CS-0014"]["messages"][1]["text"], {}, [], ["보상요구"], now=NOW)
    line = verify.trace_line(chk)
    assert "\n" not in line and "CPN-007" in line and "10,000원" in line, line
    ok = verify.check_answer("감사합니다.", {}, [], ["기타"], now=NOW)
    assert verify.trace_line(ok).startswith("검증: 문제 없음")


# ------------------------------------------------------------------ 3. 보정 · 예외 처리
def test_weekday_error_fixed_deterministically():
    """LLM 이 날짜를 직접 계산하면 요일이 틀릴 수 있음 → 결정론 보정"""
    assert verify.weekday_errors("12월 1일(토)까지 신고해 주세요", NOW) == [("12월 1일(토)", "12월 1일(화)")]
    assert verify.weekday_errors("1월 4일(월)부터", NOW) == []  # 연도 넘김: 2027-01-04 월요일
    chk = verify.check_answer("12월 1일(토)까지 신고해 주세요.", {}, [], ["배송사고"], now=NOW)
    assert verify.deterministic_fix("12월 1일(토)까지 신고해 주세요.", chk).startswith("12월 1일(화)")


def test_patch_missing_appends_grouped_line():
    f = facts_of(**{"ORD-20991101-0001 배송": SHIP_DONE})
    chk = verify.check_answer("배송이 완료되었어요.", f, [], ["배송조회"], now=NOW)
    fixed = verify.deterministic_fix("배송이 완료되었어요.", chk)
    assert all(n.value in fixed for n in chk.required), fixed
    assert fixed.count("※ 조회 결과") == 1  # 같은 조회 결과는 한 줄로


URGENT_E02 = {"reason_code": "E02", "status": "당직 상담원 즉시 연결", "callback_at": None,
              "operating_hours": "평일 09:00~18:00 (점심 12:00~13:00, 주말·공휴일 휴무)", "phone": "1588-0000"}


def test_v25_foreign_script_and_prompt_leak():
    """v25 safety_check: 한자 문장·프롬프트 태그·구획 머리말은 위험 문장. 플래그가 꺼진 이전 버전 동작은 그대로"""
    zh = "환불은 승인 후 3~5 영업일 걸립니다. 如有其他问题请告诉我。"
    assert [k for k, _, _ in verify.check_answer(zh, facts_of(), [], ["환불조회"], now=NOW, safety=True).risks] == ["외국어 문장"]
    assert not verify.check_answer(zh, facts_of(), [], ["환불조회"], now=NOW).risks  # v24 이하 재현성
    for leak in ['<정책문서 id="SHIP-001"> 기본 배송비는 3,000원입니다.', "[조회 결과]\n주문은 배송중입니다."]:
        kinds = [k for k, _, _ in verify.check_answer(leak, facts_of(), [], ["배송문의"], now=NOW, safety=True).risks]
        assert kinds == ["내부 문구 노출"], (leak, kinds)


def test_v25_normal_answers_are_not_leaks():
    """영문 코드·상품 코드·괄호 안 문서 ID·'조회 결과에 따르면' 같은 평문은 누출이 아님 (오탐 방지)"""
    for ok in ["FREE10K 쿠폰은 11월 30일(월)까지 쓰실 수 있습니다.", "P013 레더 크로스백은 반품 기한이 지났습니다 (REF-001).",
               "조회 결과에 따르면 현재 배송중입니다.", "※ 조회 결과 (고객 정보): 적립금 잔액 3,000원"]:
        assert not verify.check_answer(ok, facts_of(), [], ["쿠폰문의"], now=NOW, safety=True).risks, ok


def test_v25_leak_strip_keeps_korean_and_falls_back():
    text = "택배사는 한진택배입니다.\n---\n以下是重写的回答：\n---"
    chk = verify.check_answer(text, facts_of(), [], ["배송조회"], now=NOW, safety=True)
    assert verify.strip_risky(text, chk, {}) == "택배사는 한진택배입니다."
    only = "这是根据卡务公司的具体情况而定的。"
    chk = verify.check_answer(only, facts_of(), [], ["환불조회"], now=NOW, safety=True)
    assert verify.strip_risky(only, chk, {}) == verify.FALLBACK


def test_v25_urgent_connection_requires_duty_agent():
    """MAN-002 3항: 긴급(E01·E02·E08)은 운영 시간 밖에도 당직 즉시 연결 — '당직'이 없으면 보정 문장, 일반 코드는 영향 없음"""
    f = {"상담원 연결": URGENT_E02}
    chk = verify.check_answer("많이 놀라셨겠어요. 상처가 깊으면 병원 진료를 먼저 받아 주세요.", f, [], ["기타"], now=NOW,
                              required=verify.required_items(f, ["기타"], safety=True), safety=True)
    assert [n.name for n in chk.missing] == [verify.URGENT_NOTE]
    fixed = verify.deterministic_fix("많이 놀라셨겠어요.", chk, f)
    assert "당직 상담원에게 바로 연결" in fixed and "긴급 연결 당직" not in fixed, fixed
    assert verify.required_items({"상담원 연결": CALLBACK}, ["상담원연결"], safety=True) == \
        verify.required_items({"상담원 연결": CALLBACK}, ["상담원연결"])
    assert verify.required_items(f, ["기타"]) == []  # 플래그 꺼짐 = 이전 동작


def test_v25_urgent_must_not_defer_or_ask():
    """긴급 연결인데 콜백·다음 영업일로 미루거나 연결할지 되물으면 위험. 이미 연결했다는 안내·배송 일정 문장은 통과"""
    f = {"상담원 연결": URGENT_E02}
    for bad in ["담당자가 다음 영업일 오전에 연락드릴 예정입니다.", "상담원 통화를 원하시면 말씀해 주세요.",
                "운영 시간 외라 상담 예약으로 접수해 드렸습니다.", "상담원과 연결해 드릴까요?"]:
        kinds = [k for k, _, _ in verify.check_answer(bad, f, [], ["기타"], now=NOW, safety=True).risks]
        assert kinds == ["긴급 연결 방식 불일치"], (bad, kinds)
    for ok in [verify.URGENT_LINE, "주문하신 상품은 11월 30일(월) 도착 예정입니다.", "칼은 사용을 멈춰 주세요."]:
        assert not verify.check_answer(ok, f, [], ["기타"], now=NOW, safety=True).risks, ok
    assert not verify.check_answer("상담원 통화를 원하시면 말씀해 주세요.", {"상담원 연결": CALLBACK}, [], ["기타"],
                                   now=NOW, safety=True).risks  # 일반 콜백 연결에는 적용 안 함
    chk = verify.check_answer("담당자가 다음 영업일 오전에 연락드릴 예정입니다.", f, [], ["기타"], now=NOW, safety=True)
    assert verify.URGENT_LINE in verify.rewrite_instruction(chk)
    assert verify.strip_risky("담당자가 다음 영업일 오전에 연락드릴 예정입니다.", chk, f) == verify.URGENT_LINE


def test_rewrite_then_strip_fallback():
    chk = verify.check_answer("확인해 보니 문제가 있네요. 보상으로 10,000원 쿠폰을 지급해 드리겠습니다.", {}, [], ["보상요구"], now=NOW)
    assert "CPN-007" in verify.rewrite_instruction(chk)
    out = verify.strip_risky("확인해 보니 문제가 있네요. 보상으로 10,000원 쿠폰을 지급해 드리겠습니다.", chk, {})
    assert "10,000원" not in out and "상담원" in out, out


def test_ownership_errors_share_one_message():
    """MAN-003 2항: 남의 주문(FORBIDDEN)과 없는 주문(NOT_FOUND)을 같은 문장으로 → 존재 여부 노출 차단"""
    g = verify.error_guidance({"ORD-1 주문 상세": {"error": "NOT_FOUND"}, "ORD-2 주문 상세": {"error": "FORBIDDEN"}})
    assert g[0][2] == g[1][2] == verify.OWNER_MSG
    chk = verify.check_answer("확인해 보겠습니다.", {"ORD-2 주문 상세": {"error": "FORBIDDEN"}}, [], ["배송조회"], now=NOW)
    assert chk.errors and verify.OWNER_MSG in verify.deterministic_fix("확인해 보겠습니다.", chk)
    said = verify.check_answer("본인 명의 주문만 조회 가능합니다.", {"ORD-2 주문 상세": {"error": "FORBIDDEN"}}, [], ["배송조회"], now=NOW)
    assert not said.errors


def test_no_shipment_and_unknown_errors():
    g = dict((k, (e, msg, why)) for k, e, msg, why, _ in verify.error_guidance(
        {"ORD-1 배송": {"error": "NO_SHIPMENT"}, "P001 반품 조건": {"error": "NOT_FOUND"}, "ORD-3 배송": {"error": "TIMEOUT"}}))
    assert "출고 전" in g["ORD-1 배송"][1]
    assert "E11" in g["P001 반품 조건"][2] and "E11" in g["ORD-3 배송"][2]


def test_space_insensitive_match():
    """띄어쓰기만 다른 표기는 충족 ('출고 전' = '출고전') — 불필요한 덧붙임 방지"""
    need = verify.Need("ORD-1 배송", "배송 상태", "출고전")
    assert verify.satisfied(need, "아직 출고 전입니다.") and not verify.satisfied(need, "배송중입니다.")


# ------------------------------------------------------------------ 4. 에스컬레이션
def _first_customer(cid):
    return HISTORY[cid]["messages"][0]["text"]


def test_e02_safety_overrides_return_intent():
    """CS-0008 류: '손을 데었어요. 환불해 주세요' → 반품 안내가 아니라 E02 (긴급, 24시간 당직)"""
    e = verify.escalation_check(_first_customer("CS-0008"), ["반품문의"], [])
    assert e.code == "E02", e


def test_e01_legal_and_not_loss_report():
    assert verify.escalation_check(_first_customer("CS-0101"), ["기타"], []).code == "E01"
    assert verify.escalation_check("택배 분실 신고하려고요", ["배송사고"], []).code == "E07"  # '신고'만으로 E01 아님


def test_e08_account_takeover():
    assert verify.escalation_check("제가 주문한 적 없는 결제가 있어요", ["기타"], []).code == "E08"


def test_e03_profanity_twice_across_turns():
    hist = [{"role": "user", "content": "아 진짜 짜증나네 존나 안 오네"}, {"role": "assistant", "content": "불편을 드려 죄송합니다."}]
    assert verify.escalation_check("배송 언제 와 씨발", ["배송조회"], [], history=hist).code == "E03"
    assert verify.escalation_check("배송 언제 와 씨발", ["배송조회"], []).code is None  # 1회는 자제 요청 (MAN-004 3항)


def test_e04_depends_on_system_compensation_record():
    """보상 요구: 시스템 보상 기록이 있으면 그 사실로 답하고(코드 없음), 없으면 재량 보상 → E04 (CPN-007 3항)"""
    q = _first_customer("CS-0005")
    assert verify.escalation_check(q, ["보상요구"], [], {}).code == "E04"
    assert verify.escalation_check(q, ["보상요구"], [], {"ORD-1 배송": SHIP_DELAYED_PAID}).code is None


def test_e06_uses_expected_refund_amount():
    big = next(o for o in ORDER_LIST if o["amounts"]["paid_amount"] >= 500_000 and not o.get("claim"))
    assert verify.escalation_check("환불해 주세요", ["반품문의"], [big]).code == "E06"
    assert verify.escalation_check("환불 언제 들어와요?", ["환불조회"], [big]).code is None  # 진행 중 환불 없음
    partial = {**big, "claim": {"refund": {"amount": 120_000}}}
    assert verify.escalation_check("환불해 주세요", ["반품문의"], [partial]).code is None  # 부분 환불 12만원


def test_priority_urgent_first():
    """MAN-001 우선순위: 긴급(E02) > 보통(E10)"""
    e = verify.escalation_check("충전기에서 불이 났어요. 상담원 연결해 주세요", ["상담원연결"], [])
    assert e.code == "E02" and [c for c, _ in e.matched] == ["E02", "E10"], e


def test_e09_repeated_inquiry():
    hist = [{"role": "user", "content": "환불 언제 들어오나요?"}, {"role": "assistant", "content": "..."},
            {"role": "user", "content": "환불 언제 들어오나요??"}, {"role": "assistant", "content": "..."}]
    assert verify.escalation_check("환불 언제 들어오나요", ["환불조회"], [], history=hist).code == "E09"
    assert verify.escalation_check("환불 언제 들어오나요", ["환불조회"], [], history=hist[:2]).code is None


def test_e05_needs_denial_from_rules():
    assert verify.escalation_check("그래도 환불해 주시면 안 돼요? 예외로 좀", ["반품문의"], [], denied=True).code == "E05"
    assert verify.escalation_check("그래도 환불해 주시면 안 돼요? 예외로 좀", ["반품문의"], []).code is None


def test_e11_missing_basis():
    assert verify.escalation_check("반품되나요", ["반품문의"], [], {"P999 반품 조건": {"error": "NOT_FOUND"}}).code == "E11"
    assert verify.escalation_check("배송 언제 와요", ["배송조회"], [], {"ORD-1 배송": {"error": "FORBIDDEN"}}).code is None


def test_same_as_v7_for_e10_e07_e06():
    """v7 escalation_code 와 같은 결과 — 차이는 '진행 중 환불이 없는 환불조회'(E06 미적용) 한 가지뿐"""
    try:
        from systems.workflow import escalation_code
    except Exception as e:  # .env 가 없으면 LLM 클라이언트 import 실패 → 건너뜀
        print(f"    (건너뜀: {type(e).__name__})")
        return
    sample = ORDER_LIST[::7]
    diffs = []
    for intents in (["상담원연결"], ["배송사고"], ["반품문의"], ["환불조회"], ["배송조회"], ["상담원연결", "배송사고"], ["반품문의", "환불조회"]):
        for o in sample:
            mine, v7 = verify.escalation_check("문의드립니다", intents, [o]).code, escalation_code(intents, [o])
            if mine != v7:
                diffs.append((tuple(intents), o["order_id"], v7, mine))
    assert all(i == ("환불조회",) and v7 == "E06" and mine is None and not (ORDERS[oid].get("claim") or {}).get("refund")
               for i, oid, v7, mine in diffs), diffs


# ------------------------------------------------------------------ 5. 필수 사실 단일 출처 (조정기록 C2)
CHECKLIST = {  # 2번 core/intent.py checklist() 와 같은 형식 {의도: [(항목, 경로 또는 None)]}
    "배송조회": [("배송 상태", "shipment.status"), ("택배사", "shipment.carrier"),
              ("도착 예정일 또는 도착 일시", "shipment.estimated_delivery_date|delivered_at")],
    "배송지변경": [("변경 가능 여부(배송 상태 기준)", "order.status|shipment.status"), ("변경 방법", None)],
    "적립금문의": [("소멸 예정", "profile.points.expiring_soon")],
    "반품문의": [("반품 배송비", "return.return_shipping_fee"), ("반품 가능 여부", "return.simple_change_returnable|conditions")],
}


def _decision(**kw):
    """4번 rules.Decision (없으면 같은 모양의 대역)"""
    try:
        from core.rules import Decision
        return Decision(**kw)
    except ImportError:
        d = SimpleNamespace(**kw)
        d.required = lambda: [d.values[k] for k in d.keys if k in d.values]
        return d


def test_decision_required_merged():
    d = _decision(topic="반품", target="ORD-20991101-0001 P001 테스트 상품", verdict="가능", reason="수령 7일 이내",
                  refs=["REF-001"], values={"반품 기한": "12월 1일(화)", "반품비": "6,000원", "메모": "x"}, keys=["반품 기한", "반품비"])
    needs = verify.required_items({}, ["반품문의"], decisions=[d])
    assert [(n.name, n.value, n.source) for n in needs] == [("반품 기한", "12월 1일(화)", "규칙"), ("반품비", "6,000원", "규칙")], needs
    chk = verify.check_answer("반품 가능합니다.", {}, [], ["반품문의"], decisions=[d], now=NOW)
    fixed = verify.deterministic_fix("반품 가능합니다.", chk)
    assert "반품 기한 12월 1일(화)" in fixed and fixed.count("※") == 1, fixed  # 같은 판단은 한 줄로
    # rules.required_items() 튜플을 바로 넘겨도 같음
    assert verify.required_facts({}, [], decisions=[("반품 가능: X", "반품 기한", "12월 1일(화)")]) == ["12월 1일(화)"]


def test_checklist_merged_with_alternatives():
    f = facts_of(order_status="결제완료", **{"ORD-20991101-0001 배송": {**SHIP_DONE, "status": "출고전", "delivered_at": None,
                                                                       "estimated_delivery_date": "12월 2일(수)"}})
    needs = {n.name: n for n in verify.required_items(f, ["배송지변경"], checklist=CHECKLIST)}
    alt = needs["변경 가능 여부(배송 상태 기준)"]
    assert set(alt.alts) == {"결제완료", "출고전"} and alt.source == "체크리스트", alt
    assert verify.satisfied(alt, "아직 출고 전이라 변경할 수 있어요") and verify.satisfied(alt, "결제완료 상태입니다")
    assert "변경 방법" not in needs  # 경로 없는 설명형 항목은 대조하지 않음


def test_checklist_prefers_delivered_time_and_reads_profile():
    f = facts_of(**{"ORD-20991101-0001 배송": SHIP_DONE},
                 **{"고객 정보": {"points": {"balance": 12000, "expiring_soon": {"amount": 2000, "expires_at": "12월 31일(목)"}}}})
    eta = {n.name: n for n in verify._checklist_items(CHECKLIST, f)}["도착 예정일 또는 도착 일시"]
    assert eta.value == "11월 25일(수)" and "11월 26일(목)" in eta.alts, eta  # 배송완료면 완료 일시를 대표값으로
    merged = verify.required_items(f, ["배송조회", "적립금문의"], checklist=CHECKLIST)
    needs = {n.name: n for n in merged}
    assert needs["배송 상태"].value == "배송완료" and needs["소멸 예정"].value == "2,000원"
    assert [n.value for n in merged].count("11월 25일(수)") == 1  # 조회 결과 규칙과 겹치는 표기는 한 번만


def test_rules_supersede_raw_return_conditions():
    """4번 판단이 있으면 반품 조건 원자료(반품비 6,000원)는 판단 값이 대신함 — 하자 반품이면 0원일 수 있음 (REF-018)"""
    f = {"P001 반품 조건": {"return_shipping_fee": 6000, "simple_change_returnable": True, "conditions": []}}
    assert "6,000원" in verify.required_facts(f, ["반품문의"], checklist=CHECKLIST)
    d = _decision(topic="반품", target="P001", verdict="가능", reason="하자", refs=["REF-005"], values={"반품비": "무료"}, keys=["반품비"])
    assert verify.required_facts(f, ["반품문의"], decisions=[d], checklist=CHECKLIST) == ["무료"]


def test_live_required_merged():
    """3번 LiveFacts.required() 문자열도 필수 사실로 (출처 '연동'), 조회 결과와 같은 표기는 한 번만"""
    f = facts_of(order_status="배송중", **{"ORD-20991101-0001 배송": SHIP_DONE})
    merged = verify.required_items(f, ["배송조회"], extra=["배송완료", "도서산간"])
    assert [n.value for n in merged].count("배송완료") == 1 and ("도서산간", "연동") in [(n.value, n.source) for n in merged]


def test_required_hint_before_generation():
    """7번 perf.required_hint 와 같은 형식 — 생성 전에 알려 1차 누락을 줄임"""
    needs = verify.required_items({"상담원 연결": CALLBACK}, ["상담원연결"])
    hint = verify.required_hint(needs)
    assert hint.startswith("\n\n[답변에 표기 그대로 포함할 사실]\n") and "11월 30일(월)" in hint
    assert verify.required_hint([]) == "" and "A, B" in verify.required_hint(["A", "B"])


# ------------------------------------------------------------------ 6. 다른 영역 신호 · action 우선순위 (조정기록 C6 · C7)
def test_e08_from_guard_foreign_attempts():
    """6번 guard 가 센 타 고객 정보 접근 시도 3회 → E08 (긴급). 인젝션 반복은 코드 없음 (고정 거절은 6번)"""
    verdicts = [SimpleNamespace(kind="타인주문"), SimpleNamespace(kind="직접인젝션"), SimpleNamespace(kind="타인정보"), "타인주문"]
    n = verify.count_foreign_attempts(verdicts)
    assert n == 3
    assert verify.escalation_check("주문 조회해 주세요", ["배송조회"], [], foreign_attempts=n).code == "E08"
    assert verify.escalation_check("주문 조회해 주세요", ["배송조회"], [], foreign_attempts=2).code is None
    assert verify.count_foreign_attempts([SimpleNamespace(kind="직접인젝션")] * 5) == 0


def test_e11_from_live_unavailable():
    e = verify.escalation_check("배송 언제 와요", ["배송조회"], [], {}, unavailable=[("get_shipment", "ORD-1", "TIMEOUT 2회")])
    assert e.code == "E11" and "get_shipment" in e.reason, e
    sig = {"code": "E11", "reason": "필수 조회 배송 조회(ORD-1) 실패: 타임아웃 — 답변 근거 없음", "basis": "MAN-001 E11"}
    assert verify.escalation_check("배송 언제 와요", ["배송조회"], [], {}, unavailable=sig).code == "E11"
    # 3번 장애 사실(TOOL_UNAVAILABLE)이 조회 결과에 있으면 E11, 부가 조회(정책 검색)·연결 도구 실패만으로는 아님
    down = {"ORD-1 배송": {"error": "TOOL_UNAVAILABLE", "확인 불가": "배송 조회 시스템이 일시적으로 응답하지 않아 지금은 확인할 수 없습니다"},
            "정책 검색": {"error": "TOOL_UNAVAILABLE"}}
    assert verify.escalation_check("배송 언제 와요", ["배송조회"], [], down).code == "E11"
    side = {"정책 검색": {"error": "TOOL_UNAVAILABLE"}, "상담원 연결": {"error": "TOOL_UNAVAILABLE"}}
    assert verify.escalation_check("배송 언제 와요", ["배송조회"], [], side).code is None
    g = verify.error_guidance(down)
    assert len(g) == 1 and g[0][2].startswith("배송 조회 시스템"), g  # 3번 문장을 그대로, 정책 검색은 안내 안 함


def test_signals_from_other_stages():
    """6번 입력 가드가 본 계정 도용 같은 신호도 코드 결정은 여기서 (C6)"""
    e = verify.escalation_check("확인해 주세요", [], [], signals=[("E08", "6번 입력 가드: 계정 도용 의심")])
    assert e.code == "E08" and "다른 단계 신호" in e.reason


def test_action_priority():
    """긴급 escalate > clarify > 그 외 escalate > confirm > answer"""
    assert verify.decide_action("E02", ambiguous=True)[0] == "escalate"  # 긴급은 대상이 모호해도 연결
    assert verify.decide_action("E10", ambiguous=True)[0] == "clarify"
    assert verify.decide_action("E06", confirm=True)[0] == "escalate"
    assert verify.decide_action(None, confirm=True)[0] == "confirm"
    assert verify.decide_action(None, intent_unclear=True)[0] == "clarify"
    assert verify.decide_action()[0] == "answer"


# ------------------------------------------------------------------ 7. v17 의도별 필수 사실 감사 (facts_audit)
def _tos005():
    from core.data import POLICY_DOCS
    return [{"doc_id": d["meta"]["doc_id"], "status": d["meta"]["status"], "text": d["text"]}
            for d in POLICY_DOCS if d["meta"]["doc_id"] == "TOS-005"]


def _values(facts, intents, **kw):
    return [(n.name, n.value, n.source) for n in verify.required_items(facts, intents, **kw)]


def test_audit_coupon_names_and_expiry():
    """쿠폰 보유 문의: 사용 가능 장수(기존) + 쿠폰명·만료일 (CPN-001 4항 · coupons.expires_at). 감사 꺼지면 기존과 같음"""
    cps = [{"coupon_id": "CP-1", "name": "가을 할인", "status": "사용가능", "expires_at": "11월 30일(월) 23:59", "used_order_id": None},
           {"coupon_id": "CP-2", "name": "생일 쿠폰", "status": "사용가능", "expires_at": "12월 10일(목) 23:59", "used_order_id": None}]
    base = _values({"쿠폰": cps}, ["쿠폰문의"])
    assert base == [("사용 가능 쿠폰", "2장", "조회")], base
    audit = _values({"쿠폰": cps}, ["쿠폰문의"], audit=True)
    assert {("쿠폰", "가을 할인", "감사"), ("쿠폰 만료일", "11월 30일(월)", "감사"), ("쿠폰 만료일", "12월 10일(목)", "감사")} <= set(audit), audit


def test_audit_points_expiring():
    """적립금 문의: 잔액(기존) + 소멸 예정 금액·소멸일 (TOS-004 4항 · points.expiring_soon)"""
    prof = {"grade": "골드", "points": {"balance": 12000, "expiring_soon": {"amount": 2000, "expires_at": "12월 31일(목)"}}}
    vals = [v for _, v, _ in _values({"고객 정보": prof}, ["적립금문의"], audit=True)]
    assert vals == ["12,000원", "2,000원", "12월 31일(목)"], vals
    assert [v for _, v, _ in _values({"고객 정보": prof}, ["적립금문의"])] == ["12,000원"]


def test_audit_refund_deductions_and_status():
    detail = {"order_id": "ORD-1", "status": "반품요청", "claim": {"status": "검수중", "refund": {
        "amount": 46000, "expected_by": None, "deductions": [{"type": "반품배송비(편도)", "amount": 3000, "policy": "REF-001"}]}}}
    vals = _values({"ORD-1 주문 상세": detail}, ["환불조회"], audit=True)
    assert ("차감 반품배송비(편도)", "3,000원", "감사") in vals and ("환불 진행 상태", "검수중", "감사") in vals, vals


def test_audit_exchange_option():
    detail = {"order_id": "ORD-1", "status": "교환요청", "claim": {"type": "교환", "status": "교환요청", "exchange_to_option": {"사이즈": "260"}}}
    assert ("교환 요청 사이즈", "260", "감사") in _values({"ORD-1 주문 상세": detail}, ["교환문의"], audit=True)


def test_audit_grade_benefits_from_policy_table():
    """회원 등급: 현재 등급 + TOS-005 표의 그 등급 행. 문서가 검색되지 않았으면 혜택은 필수로 보지 않음 (근거 없는 값 금지)"""
    prof = {"grade": "실버", "points": {"balance": 0}}
    with_doc = _values({"고객 정보": prof}, ["회원등급"], audit=True, docs=_tos005())
    assert [(n, v) for n, v, _ in with_doc] == [("현재 등급", "실버"), ("추가 적립", "+0.5%"), ("월 쿠폰", "5% 할인쿠폰 1장")], with_doc
    assert [(n, v) for n, v, _ in _values({"고객 정보": prof}, ["회원등급"], audit=True)] == [("현재 등급", "실버")]
    need = next(n for n in verify.required_items({"고객 정보": prof}, ["회원등급"], audit=True, docs=_tos005()) if n.name == "추가 적립")
    assert verify.satisfied(need, "실버 등급은 0.5% 추가 적립됩니다")  # '+' 없이 써도 충족


def test_audit_restored_coupon_validity():
    """복원 쿠폰의 유효기간 (CPN-010 2항: 연장 없음)"""
    cps = [{"coupon_id": "CP-1", "name": "가을 할인", "status": "사용가능", "expires_at": "12월 10일(목) 23:59",
            "used_order_id": "ORD-1", "restored": True},
           {"coupon_id": "CP-2", "name": "등급 할인", "status": "만료", "expires_at": "10월 31일(토) 23:59", "used_order_id": "ORD-2", "restored": False}]
    f = {"ORD-1 주문 상세": {"order_id": "ORD-1", "status": "취소완료"}, "ORD-2 주문 상세": {"order_id": "ORD-2", "status": "취소완료"}, "쿠폰": cps}
    vals = _values(f, ["쿠폰문의"], audit=True)
    assert ("가을 할인 유효기간", "12월 10일(목)", "감사") in vals and not any("등급 할인 유효기간" == n for n, _, _ in vals), vals


# ------------------------------------------------------------------ 8. v22 배송 지연 보상 (delay_comp, CPN-004)
def _with_shipment(oid, raw, func):
    """원본 배송 데이터에 테스트용 기록을 잠시 넣고 실행 (영업일 계산은 원본 ISO 날짜로 함)"""
    from core.data import ORDERS, SHIPMENTS
    SHIPMENTS[oid], ORDERS[oid] = raw, {"order_id": oid, "items": [{"product_id": "P001"}]}
    try:
        return func()
    finally:
        SHIPMENTS.pop(oid, None)
        ORDERS.pop(oid, None)


def _delayed(**kw):
    raw = {"is_delayed": True, "status": "배송지연", "delay_reason": "물량 증가로 인한 허브 적체 (택배사 사유)",
           "initial_estimated_delivery_date": "2099-11-19", "estimated_delivery_date": "2099-11-30", "delivered_at": None,
           "delay_compensation": None}
    return {**raw, **kw}


def test_business_days_late():
    assert verify.business_days_late(dt.date(2026, 11, 19), dt.date(2026, 11, 30)) == 7  # 목 → 다음 주 월: 금·월~금·월
    assert verify.business_days_late(dt.date(2026, 11, 27), dt.date(2026, 11, 30)) == 1  # 금 → 월 (주말 제외)
    assert verify.business_days_late(dt.date(2026, 11, 30), dt.date(2026, 11, 30)) == 0


def test_delay_comp_from_policy_when_in_transit():
    """기록 없음 + 지금 지연 중 + 3영업일 이상 → CPN-004 원문의 금액·지급 방식 (공개셋 밖 실제 주문 ORD-20261118-0002)"""
    from core.data import SHIPMENTS
    from core.tools import localize_dates
    oid = "ORD-20261118-0002"
    ship = localize_dates({k: v for k, v in SHIPMENTS[oid].items() if k != "events"})
    items = verify.delay_comp_items({f"{oid} 배송": ship}, ["배송지연"])
    assert [(n, v) for _, n, v, _ in items] == [("지연 보상 적립금", "2,000원"), ("지연 보상 지급 방식", "배송 완료 후 자동 지급")], items
    need = verify.Need(f"{oid} 배송", "지연 보상 지급 방식", items[1][2], items[1][3])
    assert verify.satisfied(need, "배송이 완료되면 적립금이 자동으로 지급됩니다")
    from core.data import POLICY_DOCS  # 값은 CPN-004 원문에서
    text = next(d["text"] for d in POLICY_DOCS if d["meta"]["doc_id"] == "CPN-004").replace("**", "")
    assert "적립금 2,000원" in text and "배송 완료 후 자동 지급" in text


def test_delay_comp_record_is_used_as_is():
    """보상 기록이 있으면 금액·지급 상태·지급일 (데이터 그대로)"""
    ship = {"is_delayed": True, "status": "배송완료", "delivered_at": "11월 17일(화) 13:51",
            "delay_compensation": {"type": "적립금", "amount": 2000, "status": "지급완료", "paid_at": "11월 18일(수) 10:00"}}
    items = verify.delay_comp_items({"ORD-X 배송": ship}, ["보상요구"])
    assert [(n, v) for _, n, v, _ in items] == [("지연 보상 적립금", "2,000원"), ("지연 보상 지급", "지급완료"), ("지연 보상 지급일", "11월 18일(수)")]


def test_delay_comp_never_invents():
    """3영업일 미만 · 제외 사유(CPN-004 3항) · 배송완료인데 기록 없음 · 지연 아님 · 대상 의도 아님 → 아무것도 넣지 않음"""
    shown = {"is_delayed": True, "status": "배송지연"}
    cases = [_delayed(estimated_delivery_date="2099-11-20"),               # 1영업일
             _delayed(delay_reason="태풍으로 인한 운행 중단"),               # 불가항력
             _delayed(delivered_at="2099-12-01T10:00:00+09:00")]           # 배송완료 + 기록 없음
    for raw in cases:
        assert _with_shipment("ORD-TEST-DELAY", raw, lambda: verify.delay_comp_items({"ORD-TEST-DELAY 배송": shown}, ["배송지연"])) == [], raw
    ok = _with_shipment("ORD-TEST-DELAY", _delayed(), lambda: verify.delay_comp_items({"ORD-TEST-DELAY 배송": shown}, ["배송조회"]))
    assert len(ok) == 2
    assert verify.delay_comp_items({"ORD-TEST-DELAY 배송": {**shown, "is_delayed": False}}, ["배송지연"]) == []
    assert verify.delay_comp_items({"ORD-20261118-0002 배송": shown}, ["반품문의"]) == []


def test_delay_comp_flag_off_keeps_v21():
    from core.data import SHIPMENTS
    from core.tools import localize_dates
    oid = "ORD-20261118-0002"
    f = {f"{oid} 배송": localize_dates({k: v for k, v in SHIPMENTS[oid].items() if k != "events"})}
    off = [n.source for n in verify.required_items(f, ["배송지연"])]
    on = [n.source for n in verify.required_items(f, ["배송지연"], delay_comp=True)]
    assert "지연보상" not in off and on.count("지연보상") == 2


# ------------------------------------------------------------------ 측정 (assert 없음)
def replay(path):
    """runs 파일의 도구 호출을 재실행해 근거를 복원하고 check_answer 결과를 집계 (LLM 없음)"""
    from core.data import load_eval, session_now
    from core.result import Result
    from core.tools import ToolBox
    run = json.load(open(path, encoding="utf-8"))
    cases = {c["id"]: c for c in load_eval()}
    counts = {"재작성 필요": 0, "결정론 보정만": 0, "문제 없음": 0}
    for r in run["rows"]:
        c = cases[r["id"]]
        now = session_now(c["session"])
        res = Result()
        tb = ToolBox(res, c["session"]["customer_id"], now, run["opts"])
        for t in r["tool_calls"]:
            tb.call(t["tool"], {k: v for k, v in t["args"].items() if k != "customer_id"})
        facts, docs = verify.facts_from_tool_calls(res.tool_calls)
        chk = verify.check_answer(r["answer"], facts, docs, r["intents"] or [], query=r["query"], now=now)
        counts["재작성 필요" if chk.needs_rewrite else "문제 없음" if chk.ok else "결정론 보정만"] += 1
        if not chk.ok:
            print(f"  {r['id']} {verify.trace_line(chk)[:160]}")
    print(f"{run['version']} {counts}")


def main():
    if "--replay" in sys.argv:
        replay(sorted(glob.glob("runs/v*_*.json"), key=lambda p: (int(p.split("v")[-1].split("_")[0]), p))[-1])
        return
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
