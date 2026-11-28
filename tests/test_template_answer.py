"""core/template_answer.py 오프라인 테스트 (LLM 없음) — uv run python -m tests.test_template_answer

1. 정책 원문 구절: 템플릿이 인용하는 구절이 approved 문서 본문의 부분 문자열인지 (v16 과 같은 규칙)
2. 적용 조건: 하나라도 어긋나면 LLM 경로 (복수 의도·모호·escalate/confirm/clarify·가드·이력·도구 오류·지연)
3. 템플릿 답변: 실제 데이터 주문으로 조회 단계를 재현(도구 → 3번 live → 4번 rules → 5번 verify 필수 사실)하고,
   만든 답변이 필수 사실을 전부 담는지 (못 담으면 LLM 경로)
평가셋(eval_public) 문항·문구는 쓰지 않는다. 주문은 평가셋에 나오지 않는 고객의 데이터 주문 또는 직접 만든 값.
"""
import datetime as dt
import sys

from core import intent, live, rules, template_answer as ta, verify
from core.data import CUSTOMERS, KST, ORDER_LIST, ORDERS, POLICY_DOCS
from core.result import Result
from core.search import is_active
from core.tools import ToolBox

NOW = dt.datetime(2026, 11, 28, 14, 0, tzinfo=KST)
OPTS = {"korean_dates": True, "account_tools": True, "live_facts": True, "business_rules": True, "canonical_conclusions": True}


def pipeline_context(customer_id, intents, order_ids, now=NOW, faults=None, query=None, official=False):
    """workflow 의 조회·규칙·필수 사실 단계를 LLM 없이 재현 → (facts, orders, decisions, live_facts, needs)"""
    caller = live.SafeCaller(ToolBox(Result(), customer_id, now, OPTS), faults=faults)
    orders = [ORDERS[i] for i in order_ids]
    facts = {"주문 목록": caller.shown("list_orders", {})}
    lv = live.build_facts(caller, live.Targets(orders, note="test"), set(intents), now)
    facts.update(lv.facts)
    if "쿠폰문의" in intents:
        facts["쿠폰"] = caller.shown("list_coupons", {} if orders else {"status": "사용가능"})
    if {"적립금문의", "회원등급"} & set(intents):
        facts["고객 정보"] = caller.shown("get_customer_profile", {})
    grade = CUSTOMERS[customer_id]["grade"] if official else None
    decisions = rules.decide(intents, orders, now, query, live=lv, grade=grade, official=official)
    concl = rules.conclusion_items(decisions, official=official)
    needs = verify.required_items(facts, intents, decisions + concl, extra=lv.required(intents),
                                  checklist=intent.checklist(intents), audit=True)
    return facts, orders, decisions, lv, needs


def run(customer_id, intents, order_ids=(), query=None, official=False, **kw):
    facts, orders, decisions, lv, needs = pipeline_context(customer_id, intents, list(order_ids), query=query, official=official)
    out = ta.answer(intents, CUSTOMERS[customer_id], facts, needs, orders=orders, decisions=decisions, live_facts=lv,
                    official=official, **kw)
    return out, needs


def _order(pred):
    return next(o for o in ORDER_LIST if pred(o))


# ------------------------------------------------------------------ 1. 정책 원문 구절
def test_policy_phrases_are_doc_substrings():
    active = {d["meta"]["doc_id"] for d in POLICY_DOCS if is_active(d["meta"], NOW.date())}
    for key, (doc_id, text) in ta.POLICY.items():
        assert doc_id in active and text in ta.normalized_policy_text(doc_id), (key, doc_id)
    table = ta.grade_table()
    body = ta.normalized_policy_text(ta.GRADE_DOC)
    assert set(table) == {"일반", "실버", "골드", "VIP"}
    assert all(cell in body for row in table.values() for cell in row)  # 등급 혜택 셀도 TOS-005 원문 그대로


# ------------------------------------------------------------------ 2. 적용 조건
def test_eligibility_gates():
    o = _order(lambda o: o["status"] == "배송중" and o["customer_id"] == "C0029")
    facts, orders, decisions, lv, needs = pipeline_context("C0029", ["배송조회"], [o["order_id"]])
    base = dict(orders=orders, ambiguous=False, action="answer", escalation_code=None, facts=facts, live_facts=lv)
    assert ta.eligible(["배송조회"], **base).ok
    assert "2개" in ta.eligible(["배송조회", "배송지연"], **base).reason
    assert "단순 조회 의도 아님" in ta.eligible(["반품문의"], **base).reason
    assert not ta.eligible(["배송조회"], **{**base, "ambiguous": True}).ok
    assert not ta.eligible(["배송조회"], **{**base, "orders": []}).ok
    assert not ta.eligible(["배송조회"], **{**base, "action": "escalate", "escalation_code": "E07"}).ok
    assert not ta.eligible(["배송조회"], **{**base, "action": "confirm"}).ok
    assert not ta.eligible(["배송조회"], **base, guard_intervened=True).ok
    assert "이전 대화" in ta.eligible(["배송조회"], **base, history=[{"role": "user", "content": "x"}]).reason
    assert ta.eligible(["배송조회"], **base, pointed=False).ok  # 배송조회는 기본 대상(진행 중 주문 전부)도 질문 그대로의 답
    refund = _order(lambda o: (o.get("claim") or {}).get("refund") and o["customer_id"] not in {f"C{i:04d}" for i in range(1, 26)})
    f2, o2, _, lv2, _ = pipeline_context(refund["customer_id"], ["환불조회"], [refund["order_id"]])
    plan = ta.eligible(["환불조회"], o2, False, "answer", None, f2, lv2, pointed=False)
    assert not plan.ok and "가리키지 않음" in plan.reason  # 환불조회 기본 대상 규칙은 추측 → LLM 경로


def test_tool_failure_goes_to_llm():
    """3번 장애 주입: get_shipment 타임아웃 → '확인 불가' 사실 → 템플릿 아님"""
    o = _order(lambda o: o["status"] == "배송중" and o["customer_id"] == "C0029")
    facts, orders, decisions, lv, needs = pipeline_context("C0029", ["배송조회"], [o["order_id"]],
                                                           faults=live.parse_faults("get_shipment=timeout"))
    plan = ta.eligible(["배송조회"], orders, False, "answer", None, facts, lv)
    assert not plan.ok and "확인 불가" in plan.reason


def test_delayed_shipment_goes_to_llm():
    o = next(o for o in ORDER_LIST if o["status"] == "배송중"
             and (lambda s: s and s.get("is_delayed"))(__import__("core.data", fromlist=["SHIPMENTS"]).SHIPMENTS.get(o["order_id"])))
    out, _ = run(o["customer_id"], ["배송조회"], [o["order_id"]])
    assert out.text is None and "지연" in out.plan.reason


# ------------------------------------------------------------------ 3. 템플릿 답변 — 필수 사실 전부 포함
def test_shipping_in_transit():
    o = _order(lambda o: o["status"] == "배송중" and o["customer_id"] == "C0029")
    out, needs = run("C0029", ["배송조회"], [o["order_id"]])
    assert out.text and all(verify.satisfied(n, out.text) for n in needs), (out.plan.reason, out.text)
    assert out.text.startswith("안녕하세요, ") and out.text.endswith(ta.CLOSING)
    assert ta.policy("배송·예정일") in out.text and o["order_id"] in out.text and "SHIP-004" in out.plan.basis


def test_shipping_delivered_with_time():
    o = _order(lambda o: o["status"] == "구매확정" and o["customer_id"] == "C0040")
    out, needs = run("C0040", ["배송조회"], [o["order_id"]])
    assert out.text and "배송완료" in out.text and ta.policy("배송·예정일") not in out.text
    assert all(verify.satisfied(n, out.text) for n in needs)


def test_coupons_held_and_points_and_grade():
    """계정 조회 (대상 주문 없음): 쿠폰 보유 · 적립금 · 회원등급 — 평가셋에 없는 고객"""
    cid = next(c for c in CUSTOMERS if c not in {f"C{i:04d}" for i in range(1, 26)} and CUSTOMERS[c]["points"]["balance"])
    for name in ("쿠폰문의", "적립금문의", "회원등급"):
        out, needs = run(cid, [name])
        assert out.text, (name, out.plan.reason)
        assert all(verify.satisfied(n, out.text) for n in needs), (name, [n.value for n in needs], out.text)
    grade = CUSTOMERS[cid]["grade"]
    out, _ = run(cid, ["회원등급"])
    assert f"현재 회원 등급은 {grade}" in out.text and ta.grade_table()[grade][2] in out.text


def test_refund_status_uses_rule_conclusion():
    """환불조회: 기록된 환불 금액·차감 + v16 결론 문장(REF-004). 재계산이 기록과 다르면(정책 미정 1건) LLM 경로"""
    done = _order(lambda o: (o.get("claim") or {}).get("type") == "반품" and o["claim"]["refund"].get("approved_at")
                  and o["customer_id"] not in {f"C{i:04d}" for i in range(1, 26)} and o["order_id"] != "ORD-20260911-0001")
    out, needs = run(done["customer_id"], ["환불조회"], [done["order_id"]])
    assert out.text and all(verify.satisfied(n, out.text) for n in needs), (out.plan.reason, out.text)
    assert "환불 승인 후 소요 기간은" in out.text
    mixed = ORDERS["ORD-20260911-0001"]  # 상품별 반품비 혼합 → 규칙 재계산 '판단 불가' (04 문서 8절)
    out, _ = run(mixed["customer_id"], ["환불조회"], [mixed["order_id"]])
    assert out.text is None


def test_coupon_restore_uses_record_and_conclusion():
    """쿠폰을 쓴 취소 주문은 데이터에 한 고객(2건)뿐이라 그 기록을 씀. 두 주문 모두 대상이면 쿠폰 기록(restore_note) +
    v16 결론 문장으로 필수 사실을 다 담고, 한 주문만 대상이면 감사(v17)가 다른 쿠폰 만료일도 요구해 LLM 경로로 돌아감"""
    c_orders = [o for o in ORDER_LIST if o["status"] == "취소완료" and o.get("coupon_id")]
    cid = c_orders[0]["customer_id"]
    both = [o["order_id"] for o in c_orders if o["customer_id"] == cid]
    out, needs = run(cid, ["쿠폰문의"], both)
    assert out.text and all(verify.satisfied(n, out.text) for n in needs), (out.plan.reason, out.text)
    assert "만료" in out.text and "사용가능" not in out.text  # 복원 쿠폰도 쿠폰 기록(restore_note) 그대로
    notes = [c["restore_note"] for c in __import__("core.data", fromlist=["COUPONS"]).COUPONS
             if c["customer_id"] == cid and c.get("restore_note")]
    assert notes and all(n in out.text for n in notes)
    one, _ = run(cid, ["쿠폰문의"], both[:1])
    assert one.text is None and one.missing  # 못 담으면 LLM 경로 (안전 장치)


def test_missing_need_falls_back():
    """템플릿이 담지 못하는 필수 사실이 있으면 LLM 경로 (안전 장치)"""
    o = _order(lambda o: o["status"] == "배송중" and o["customer_id"] == "C0029")
    facts, orders, decisions, lv, needs = pipeline_context("C0029", ["배송조회"], [o["order_id"]])
    extra = needs + [verify.Need("가상", "가상 사실", "존재하지 않는 표기")]
    out = ta.answer(["배송조회"], CUSTOMERS["C0029"], facts, extra, orders=orders, decisions=decisions, live_facts=lv)
    assert out.text is None and out.missing and "존재하지 않는 표기" in out.plan.reason


def test_no_llm_and_deterministic():
    o = _order(lambda o: o["status"] == "배송중" and o["customer_id"] == "C0029")
    first, _ = run("C0029", ["배송조회"], [o["order_id"]])
    assert all(run("C0029", ["배송조회"], [o["order_id"]])[0].text == first.text for _ in range(5))


def test_official_wording_in_templates():
    """v23: 템플릿 답변도 공식 고객 안내 문구 사전의 결론 문장을 씀 (계좌 환불 → FAQ-038, 등급 혜택 없음 → FAQ-076)"""
    refund = _order(lambda o: (o.get("claim") or {}).get("type") == "반품" and o["claim"]["refund"].get("approved_at")
                    and o["claim"]["refund"].get("method") in {"계좌이체", "무통장입금"} and o["order_id"] != "ORD-20260911-0001")
    v16, needs16 = run(refund["customer_id"], ["환불조회"], [refund["order_id"]])
    v23, needs23 = run(refund["customer_id"], ["환불조회"], [refund["order_id"]], official=True)
    assert "계좌이체/무통장입금: 1~2 영업일" in v16.text and "결제 계좌로 환불됩니다" in v23.text
    assert all(verify.satisfied(n, v23.text) for n in needs23)
    cid = next(c for c in CUSTOMERS if c not in {f"C{i:04d}" for i in range(1, 26)})
    out, needs = run(cid, ["회원등급"], query="제 등급이면 반품비 면제돼요?", official=True)
    assert out.text and "현재 등급별 반품 배송비 면제 혜택은 없습니다" in out.text
    assert all(verify.satisfied(n, out.text) for n in needs)


def test_v24_draft_prompt_with_fake_llm():
    """v24 template_draft: 템플릿 조건을 만족해도 답변 LLM 을 부르고, 프롬프트에 초안 블록·대화체 지시를 넣음.
    v23(template_answer 만)은 그대로 답변 LLM 0회 — 플래그 off 불변"""
    import json

    import core.llm
    from systems import VERSIONS
    from tests.test_app import _Obj, sample
    calls = []

    class Recorder:
        def create(self, model=None, messages=None, response_format=None, **kw):
            calls.append((messages, response_format))
            if response_format and response_format.get("type") == "json_schema":
                content = json.dumps(sample(response_format["json_schema"]["schema"]), ensure_ascii=False)
            else:
                content = "가짜 대화체 답변입니다."
            return _Obj(choices=[_Obj(message=_Obj(content=content, tool_calls=None, role="assistant"))],
                        usage=_Obj(prompt_tokens=10, completion_tokens=5))

    old = core.llm.client
    core.llm.client = _Obj(chat=_Obj(completions=Recorder()))
    try:
        session = {"customer_id": "C0029", "authenticated": True, "now": None}
        query = "주문한 물건 언제쯤 받을 수 있을까요?"
        v23 = VERSIONS["v23"].run(query, session)
        n23 = len(calls)
        v24 = VERSIONS["v24"].run(query, session)
        answer_calls = [m for m, rf in calls[n23:] if not rf]
    finally:
        core.llm.client = old
    assert getattr(v23, "template", False) and not any(not rf for _, rf in calls[:n23])  # v23: 답변 LLM 0회
    assert getattr(v24, "template_draft", False) and len(answer_calls) == 1, (v24.trace[-5:], len(answer_calls))
    system, user = answer_calls[0][0]["content"], answer_calls[0][-1]["content"]
    assert ta.DRAFT_RULES in system and ta.DRAFT_HEADER in user and v23.answer.split("\n")[1] in user  # 템플릿 문장이 초안으로
    assert v24.answer.startswith("가짜 대화체 답변입니다.")  # 답은 LLM 것 (빠진 사실은 v12 템플릿 보정이 뒤에 덧붙임)
    assert v24.llm_calls == v23.llm_calls + 1


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, func in tests:
        try:
            func()
            print(f"  ✅ {name}")
        except Exception as e:
            failed += 1
            print(f"  ❌ {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} 통과")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
