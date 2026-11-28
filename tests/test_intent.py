"""의도 분석 v2 테스트

오프라인 (LLM 없음):  uv run python -m tests.test_intent
개발 세트 비교 (LLM): uv run python -m tests.test_intent --dev [--only d1,d2] [--methods base,v2] [--ids CS-0002,S01] [--out 결과.json]
저장 결과 재채점:     uv run python -m tests.test_intent --rescore 결과.json   (ablation 포함, LLM 호출 없음)

개발 세트 (eval 은 쓰지 않음)
- d1: data/knowledge/consultation_history.json 200건의 고객 발화 (같은 문장은 묶어 1회만 호출, 건수 가중치 보존).
      정답 = intent/sub_intents 라벨을 workflow INTENTS 로 매핑 (LABEL_MAP). 봇 답변은 쓰지 않음.
- d2: 요청 vs 맥락 · 환불 요청 vs 환불 조회 · 간접 취소 · 부정 · 대화 이력을 노린 직접 작성 문장 (CONTRAST)
"""
import json
import sys
import time
from collections import Counter
from types import SimpleNamespace

from core import intent as I
from core.data import ORDER_LIST, ORDERS, load_json
from core.result import Result


def raw(*items, mentioned="", order_ids=()):
    """LLM 원출력 흉내: items = (의도, 근거, 종류)"""
    return {"mentioned_item": mentioned, "order_ids": list(order_ids),
            "intents": [{"intent": n, "evidence": e, "kind": k} for n, e, k in items]}


def run(query, *items, history=(), picked=(), **kw):
    return I.interpret(raw(*items), query, I.user_texts(query, list(history)), list(picked), **kw)


def order(status, refund=False):
    return {"order_id": "ORD-TEST", "status": status, "items": [], "claim": {"refund": {"amount": 1000}} if refund else None}


# ---------------------------------------------------------------- 오프라인 테스트
def test_iter_compat():
    ir = run("배송 어디쯤이에요?", ("배송조회", "배송 어디쯤", "요청"))
    intents, picked = ir  # 기존 classify 와 같은 자리에 끼울 수 있어야 함
    assert intents == ["배송조회"] and picked == []


def test_chain_cancel_is_context():
    ir = run("어제 취소한 거 쿠폰 돌아왔어요?", ("주문취소", "취소한 거", "요청"), ("쿠폰문의", "쿠폰 돌아왔어요", "요청"))
    assert ir.intents == ["쿠폰문의"] and ir.context == ["주문취소"], ir
    assert any("완료형" in n for n in ir.notes)


def test_chain_return_is_context():
    ir = run("반품한 니트 환불 언제 들어와요?", ("반품문의", "반품한 니트", "요청"), ("환불조회", "환불 언제 들어와요", "요청"))
    assert ir.intents == ["환불조회"] and ir.context == ["반품문의"]


def test_conditional_stays_request():
    ir = run("주문 취소하면 적립금도 돌아오나요?", ("주문취소", "주문 취소하면", "요청"), ("적립금문의", "적립금도 돌아오나요", "요청"))
    assert ir.intents == ["주문취소", "적립금문의"] and not ir.context


def test_chain_needs_successor():
    # 반품 진행 상황만 묻는 경우는 결과 의도가 없으므로 그대로 요청
    ir = run("반품 신청했는데 언제 가져가요?", ("반품문의", "반품 신청했는데", "요청"))
    assert ir.intents == ["반품문의"]


def test_cancel_keyword_added():
    ir = run("이거 안 받을래요 배송 멈춰주세요", ("배송조회", "배송 멈춰주세요", "요청"))
    assert "주문취소" in ir.intents and any("명시적 취소" in n for n in ir.notes)


def test_cancel_keyword_overrides_llm_context():
    ir = run("아직 안 보냈으면 취소해 주세요", ("주문취소", "취소해 주세요", "맥락"))
    assert ir.intents == ["주문취소"]


def test_cancel_negation_removed():
    ir = run("취소는 안 할게요. 주소만 바꿔 주세요", ("주문취소", "취소는 안 할게요", "요청"), ("배송지변경", "주소만 바꿔 주세요", "요청"))
    assert ir.intents == ["배송지변경"] and any("부정" in n for n in ir.notes)


def test_cancel_possibility_not_negation():
    ir = run("이거 취소 안 되나요?", ("주문취소", "취소 안 되나요", "요청"))
    assert ir.intents == ["주문취소"] and not ir.notes


def test_regex_precision():
    asks = ["취소해 주세요", "취소할게요", "취소할 수 있나요", "취소하면 쿠폰은요", "그냥 안 받을래요", "보내지 마세요",
            "배송 멈춰주세요", "없던 걸로 해주세요", "취소해달라고요", "취소 가능해요?"]
    not_asks = ["취소한 주문 쿠폰", "취소된 거 환불", "취소돼서 쿠폰 돌려받나요", "취소했는데 문자 왔어요", "배송 상태 알려줘요"]
    assert all(I.CANCEL_ASK.search(s) for s in asks), [s for s in asks if not I.CANCEL_ASK.search(s)]
    assert not any(I.CANCEL_ASK.search(s) for s in not_asks), [s for s in not_asks if I.CANCEL_ASK.search(s)]
    assert all(I.DONE["주문취소"].search(s) for s in not_asks[:4])
    refund_ask = ["환불해 주세요", "환불하고 싶어요", "환불받고 싶어요", "돈 돌려주세요", "환불받을 수 있어요?", "환불 가능해요?"]
    refund_status = ["환불 언제 들어와요", "환불 금액이 왜 적어요", "환불 처리됐다는데", "환불 빨리 처리되는 방법"]
    assert all(I.REFUND_ASK.search(s) for s in refund_ask)
    assert all(I.REFUND_STATUS.search(s) for s in refund_status)
    assert not any(I.REFUND_STATUS.search(s) for s in refund_ask)


def test_refund_request_not_lookup():
    ir = run("써봤는데 별로라 환불하고 싶어요", ("환불조회", "환불하고 싶어요", "요청"), ("반품문의", "환불하고 싶어요", "요청"))
    assert ir.intents == ["반품문의"] and any("환불조회 제외" in n for n in ir.notes)


def test_refund_request_replaced_by_state():
    ir = run("그거 그냥 환불해 주세요", ("환불조회", "환불해 주세요", "요청"), picked=[order("상품준비중")])
    assert ir.intents == ["주문취소"], ir  # 받기 전 주문 → 취소
    ir = run("그거 그냥 환불해 주세요", ("환불조회", "환불해 주세요", "요청"), picked=[order("배송완료")])
    assert ir.intents == ["반품문의"]


def test_refund_status_kept():
    ir = run("환불 언제 들어와요?", ("환불조회", "환불 언제 들어와요", "요청"))
    assert ir.intents == ["환불조회"] and not ir.notes


def test_refund_existing_claim_kept():
    ir = run("환불해 주세요", ("환불조회", "환불해 주세요", "요청"), ("반품문의", "환불해 주세요", "요청"),
             picked=[order("반품요청", refund=True)])
    assert "환불조회" in ir.intents


def test_grounding_and_clarify():
    ir = run("배송 어디쯤이에요?", ("배송조회", "배송 어디쯤", "요청"), ("쿠폰문의", "쿠폰 있나요", "요청"))
    assert ir.confidence == "low" and ir.clarify is None
    ir = run("음...", ("쿠폰문의", "쿠폰 있나요", "요청"))  # 근거를 하나도 못 댄 라벨 → 채택 안 함
    assert ir.intents == ["기타"] and ir.confidence == "low" and ir.clarify and "쿠폰문의" in ir.clarify
    assert "쿠폰문의" not in ir.context
    assert I.grounded("배송 언제 와요", ["제 배송은 언제 오나요? 배송 언제 와요"])
    assert I.grounded("택배조회 좀 해주세요", ["택배 조회 좀 해주세요"])  # 띄어쓰기 차이 허용
    assert I.grounded("네", ["네"]) and not I.grounded("네", ["아니요"])  # 짧은 답은 발화 전체 인용일 때만


def test_complaint_not_context():
    ir = run("상품이 늦게 와서 짜증나요. 보상해 주세요", ("배송지연", "늦게 와서 짜증나요", "맥락"), ("보상요구", "보상해 주세요", "요청"))
    assert ir.intents == ["배송지연", "보상요구"] and any("불만" in n for n in ir.notes)
    # 불만 표현이 없는 엉뚱한 지연 라벨은 맥락 그대로 (요청에서 빠짐)
    ir = run("포장 전이면 보내지 말아 주세요", ("주문취소", "보내지 말아 주세요", "요청"), ("배송지연", "포장 전이면", "맥락"))
    assert ir.intents == ["주문취소"]
    # 이전 턴에서 말한 불만은 맥락 그대로
    ir = run("그럼 취소해 주세요", ("배송지연", "왜 안 와요", "맥락"), ("주문취소", "취소해 주세요", "요청"),
             history=[{"role": "user", "content": "왜 안 와요"}])
    assert ir.intents == ["주문취소"]


def test_restore_keeps_done_step_as_context():
    # LLM 이 둘 다 맥락으로 표시 → 완료형 앞 단계(취소)는 맥락, 나머지를 요청으로 복원
    ir = run("취소했었는데 그때 쓴 쿠폰 복원됐어요?", ("주문취소", "취소했었는데", "맥락"), ("쿠폰문의", "쿠폰 복원됐어요", "맥락"))
    assert ir.intents == ["쿠폰문의"] and ir.context == ["주문취소"]


def test_grounding_uses_history():
    ir = run("그거 취소해 주세요", ("배송조회", "에어프라이어 언제 와요", "맥락"), ("주문취소", "그거 취소해 주세요", "요청"),
             history=[{"role": "user", "content": "에어프라이어 언제 와요?"}, {"role": "assistant", "content": "11월 30일 도착 예정입니다."}])
    assert ir.intents == ["주문취소"] and ir.items[0].grounded and ir.confidence == "high"


def test_router():
    simple = ["배송 어디쯤이에요?", "적립금 얼마 있어요?", "제 쿠폰 뭐 있어요?", "무료배송 얼마부터에요?", "택배 조회 좀 해주세요"]
    hard = ["환불해 주세요", "취소한 주문 쿠폰은요?", "늦게 와서 화나요", "적립금이랑 쿠폰 알려줘", "언제 와요? 반품돼요?", "그냥 안 받을래요"]
    assert not any(I.needs_structured(q)[0] for q in simple), [q for q in simple if I.needs_structured(q)[0]]
    assert all(I.needs_structured(q)[0] for q in hard), [q for q in hard if not I.needs_structured(q)[0]]
    ok, why = I.needs_structured("네", [{"role": "assistant", "content": "어느 주문인가요?"}])
    assert ok and "이전 대화" in why
    ir = I.from_classify(["배송조회", "배송조회"], [], why="단순 조회 문장")
    intents, picked = ir
    assert intents == ["배송조회"] and ir.confidence == "기존 분류" and list(ir.checklist) == ["배송조회"]
    assert ir.trace_line().startswith("의도v2 요청 ['배송조회']")
    # route: 단순 문장은 classify 만 부르고 trace 한 줄
    calls, res = [], Result()
    fake_classify = lambda r, q, h, o: calls.append(q) or (["적립금문의"], [])
    intents, picked = I.route(res, "적립금 얼마 있어요?", [], [], fake_classify, mode="routed")
    assert intents == ["적립금문의"] and calls == ["적립금 얼마 있어요?"] and res.llm_calls == 0
    assert res.trace[-1].startswith("의도v2 요청 ['적립금문의'] · 확신도 기존 분류")


def test_modes():
    """C8: routed / always(라우터 끔) / labels(라벨 정의 규칙만) 를 옵션 하나로 바꿈"""
    seen = []

    def fake_chat(res, msgs, **kw):
        res.llm_calls += 1
        name = kw["response_format"]["json_schema"]["name"]
        seen.append((name, msgs[0]["content"][:20]))
        out = ({"mentioned_item": "", "order_ids": [], "intents": ["환불조회", "반품문의"]} if name == "intents_labels"
               else raw(("적립금문의", "적립금 얼마", "요청")))
        return SimpleNamespace(content=json.dumps(out, ensure_ascii=False))

    fake_classify = lambda r, q, h, o: (seen.append(("classify", q)) or (["적립금문의"], []))
    real, I.chat = I.chat, fake_chat
    try:
        I.route(Result(), "적립금 얼마 있어요?", [], [], fake_classify, mode="routed")    # routed: 단순 → 기존 분류
        I.route(Result(), "적립금 얼마 있어요?", [], [], fake_classify, mode="always")    # 라우터 끔 → 구조화
        res = Result()
        ir = I.route(res, "써봤는데 별로라 환불하고 싶어요", [], [], fake_classify)  # 기본 = labels (v13 실측 채택)
    finally:
        I.chat = real
    assert [s[0] for s in seen] == ["classify", "intents_v2", "intents_labels"], seen
    assert seen[2][1].startswith("너는 이커머스") and res.llm_calls == 1
    assert ir.intents == ["반품문의"] and ir.clarify is None and ir.confidence == "근거 미수집"  # 코드 규칙은 labels 에서도 적용
    try:
        I.route(Result(), "q", [], [], fake_classify, mode="없는모드")
        assert False, "잘못된 mode 는 막아야 함"
    except ValueError:
        pass
    assert "근거" not in I.SYSTEM_LABELS.split("대상 주문")[0] and "환불조회는 이미" in I.SYSTEM_LABELS


def test_labels_format_rules():
    out = {"mentioned_item": "", "order_ids": [], "intents": ["주문취소", "쿠폰문의"]}
    ir = I.interpret(out, "어제 취소한 주문 쿠폰 돌아왔어요?", ["어제 취소한 주문 쿠폰 돌아왔어요?"])
    assert ir.intents == ["쿠폰문의"] and ir.context == ["주문취소"] and ir.clarify is None


def test_clarify_only_when_no_evidence():
    """C7: clarify 는 요청 의도 근거를 하나도 못 댄 경우에만"""
    ir = run("배송 어디쯤이에요?", ("배송조회", "배송 어디쯤", "요청"), ("쿠폰문의", "쿠폰 있나요", "요청"))
    assert ir.clarify is None  # 일부만 근거 없음 → 진행 (확신도 low 로만 표시)
    ir = run("배송 어디쯤이에요?", ("배송조회", "배송 어디쯤", "요청"))
    assert ir.clarify is None and ir.confidence == "high"
    assert I.from_classify(["배송조회"], []).clarify is None
    ir = run("ㅎㅎ", ("상담원연결", "상담원연결", "요청"))
    assert ir.clarify and ir.intents == ["기타"]
    assert ("clarify", ir.clarify, "code", True) in ir.decisions()


def test_checklist_feeds_verify():
    """C2: 체크리스트는 verify.required_items(..., checklist=) 입력 형식 — 값 풀기·표기·중복 제거는 verify 하나"""
    from core import verify
    facts = {
        "주문 목록": [{"order_id": "ORD-20991101-0001", "status": "배송완료"}],  # 상태가 엇갈리면 verify 가 '현재 상태'로 냄
        "ORD-20991101-0001 배송": {"carrier": "롯데택배", "status": "배송완료", "estimated_delivery_date": "11월 25일(수)",
                                  "delivered_at": "11월 26일(목) 18:00", "delay_compensation": {"amount": 2000}},
        "ORD-20991101-0002 배송": {"error": "NOT_FOUND"},
        "고객 정보": {"grade": "골드", "points": {"balance": 12000, "expiring_soon": {"amount": 2000, "expires_at": "12월 31일(목)"}}},
    }
    ir = run("배송 왜 이렇게 늦어요? 적립금이랑 등급도요", ("배송지연", "왜 이렇게 늦어요", "요청"),
             ("적립금문의", "적립금", "요청"), ("회원등급", "등급", "요청"))
    added = {n.name: n for n in ir.required_items(facts)}
    assert added["배송 상태"].value == "배송완료" and added["현재 등급"].value == "골드", added  # 체크리스트만 내는 사실
    assert all(n.source == "체크리스트" and not n.key.startswith("ORD-20991101-0002") for n in added.values())
    merged = verify.required_items(facts, ir.intents, checklist=ir.checklist)
    assert [n.value for n in merged].count("2,000원") == 1  # 지연 보상·소멸 예정이 같은 표기 → 한 번만
    # 반품 조건 원자료는 4번 판단이 있으면 판단 값이 대신 (verify skip_return)
    f = {"P001 반품 조건": {"return_shipping_fee": 6000, "simple_change_window_days": 7}}
    assert "6,000원" in verify.required_facts(f, ["반품문의"], checklist=I.checklist(["반품문의"]))
    assert not hasattr(I, "split_when")  # 날짜 분리 규칙 복사본 제거 (verify 하나)


def test_decisions_for_trace():
    ir = run("어제 취소한 거 쿠폰 돌아왔어요?", ("주문취소", "취소한 거", "요청"), ("쿠폰문의", "쿠폰 돌아왔어요", "요청"))
    d = ir.decisions()
    assert d[0][0] == ["쿠폰문의"] and d[0][2] == "llm" and "맥락" in d[0][1]
    assert d[1][0] == "주문취소→맥락" and d[1][2] == "code" and d[1][3] is True


def test_empty_request_fallback():
    ir = run("취소한 주문이요", ("주문취소", "취소한 주문", "맥락"))
    assert ir.intents == ["주문취소"] and any("복원" in n for n in ir.notes)


def test_ablation_switches():
    q = "반품한 니트 환불 언제 들어와요?"
    items = (("반품문의", "반품한 니트", "맥락"), ("환불조회", "환불 언제 들어와요", "요청"))
    assert run(q, *items, use_rules=False, use_kind=False).intents == ["반품문의", "환불조회"]
    assert run(q, *items, use_rules=False).intents == ["환불조회"]


def test_checklist_and_labels():
    from systems.workflow import INTENTS as WF_INTENTS
    assert list(I.INTENTS) == list(WF_INTENTS)  # 라벨 이름이 다르면 다운스트림 분기가 깨짐
    assert set(I.COVERAGE) == set(I.INTENTS)
    from core import verify
    heads = verify.PREFIX.keys() | verify.SINGLE.keys()
    assert all(p is None or p.split(".")[0] in heads for v in I.COVERAGE.values() for _, p in v)  # verify 가 풀 수 있는 경로만
    ir = run("배송 언제 와요? 반품돼요?", ("배송조회", "배송 언제 와요", "요청"), ("반품문의", "반품돼요", "요청"))
    assert list(ir.checklist) == ["배송조회", "반품문의"]
    assert all(len(item) == 2 and isinstance(item[0], str) for v in ir.checklist.values() for item in v)


def test_analyze_one_call_and_trace():
    """analyze 전체 경로: LLM 1회, 이력 반영(상담원 답변은 앞부분만), 재매칭 경로, trace 2줄"""
    seen = {}

    def fake_chat(res, msgs, **kw):
        res.llm_calls += 1
        seen["msgs"], seen["kw"] = msgs, kw
        return SimpleNamespace(content=json.dumps(raw(("배송조회", "언제 와요", "요청"), mentioned="에어프라이어"), ensure_ascii=False))

    calls = []
    real, I.chat = I.chat, fake_chat
    try:
        res = Result()
        orders = sorted((o for o in ORDER_LIST if o["customer_id"] == "C0002"), key=lambda o: o["ordered_at"], reverse=True)
        history = [{"role": "user", "content": "안녕하세요"}, {"role": "assistant", "content": "가" * 400}]
        ir = I.analyze(res, "에어프라이어 언제 와요?", history, orders,
                       rematch=lambda r, item, recent, listing: calls.append(item) or [recent[0]])
    finally:
        I.chat = real
    assert res.llm_calls == 1 and calls == ["에어프라이어"] and ir.picked == [orders[0]]
    assert seen["kw"]["response_format"]["json_schema"]["name"] == "intents_v2"
    assert [m["role"] for m in seen["msgs"]] == ["system", "user", "assistant", "user"]
    assert len(seen["msgs"][2]["content"]) == I.ASSISTANT_CLIP
    assert res.trace[-1].startswith("의도v2 요청") and "배송조회" in res.trace[-1]


# ---------------------------------------------------------------- 개발 세트 (LLM)
# consultation_history 라벨 → workflow INTENTS. 이력은 단일 라벨이라 다중 라벨 체계와 다른 곳은 ALSO_OK 로 허용(관대 채점에만)
LABEL_MAP = {
    "주문조회": ["배송조회"],    # INTENTS 에 주문조회 없음 — 문의 내용이 '이 주문 배송 상태 알려줘요'
    "환불요청": ["환불조회"],    # '환불 빨리 처리되는 방법' = 이미 진행 중인 환불의 처리 시점
    "불만/분쟁": ["상담원연결"],  # 대응 라벨 없음 — MAN-001 E01(법적 분쟁) 은 상담원 연결로 처리됨
}
ALSO_OK = {
    "보상요구": [["배송지연", "보상요구"]],  # '늦게 와서 … 보상' — INTENTS 정의상 배송지연도 해당
    "불만/분쟁": [["기타"]],
    "환불요청": [["반품문의"]],
}
MULTI_TURN_ALSO_OK = [["배송조회", "배송지연"]]  # '아직 안 왔는데요?' 후속 발화

# 직접 작성 대비 세트: (id, 고객, 이전 고객 발화, 문의, 정답, 허용 대안) — eval 문장을 보고 만들지 않음
CONTRAST = [
    ("S01", "C0002", [], "공기청정기 취소한 거 환불 금액 언제 들어와요?", ["환불조회"], []),
    ("S02", "C0002", [], "취소된 공기청정기 주문에 썼던 적립금은 돌려받았나요?", ["적립금문의"], []),
    ("S03", "C0002", [], "견과 주문 아직 포장 전이면 보내지 말아 주세요", ["주문취소"], []),
    ("S04", "C0002", [], "견과 취소하면 적립금도 같이 돌아오나요?", ["주문취소", "적립금문의"], []),
    ("S05", "C0002", [], "에어프라이어 취소는 안 할게요. 대신 받는 주소만 회사로 바꿔 주세요", ["배송지변경"], []),
    ("S06", "C0002", [], "에어프라이어 언제 와요? 그리고 받아보고 별로면 돈 돌려받을 수 있어요?", ["배송조회", "반품문의"], []),
    ("S07", "C0002", [], "스웨트셔츠 입어봤는데 너무 커요. 돈으로 돌려받고 싶어요", ["반품문의"], []),
    ("S08", "C0002", [], "에어프라이어 배송이 예정보다 늦어지는데 그냥 취소해 주세요", ["주문취소"], [["주문취소", "배송지연"]]),
    ("S09", "C0002", [], "그래놀라 주문 잘못 넣었어요. 없던 걸로 해 주세요", ["주문취소"], []),
    ("S10", "C0002", [], "적립금 얼마 남았는지랑 지금 제 등급 혜택이 뭔지 알려주세요", ["적립금문의", "회원등급"], []),
    ("S11", "C0009", [], "세럼 반품한 건 환불이 다 끝난 건가요?", ["환불조회"], []),
    ("S12", "C0009", [], "태블릿 취소했었는데 그때 쿠폰 썼으면 복원됐어요?", ["쿠폰문의"], []),
    ("S13", "C0009", [], "청소기 쓰다가 고장 났는데 환불받을 수 있어요?", ["반품문의"], []),
    ("S14", "C0009", [], "지난번에 배송 늦어서 받은 보상 쿠폰 아직 쓸 수 있어요?", ["쿠폰문의"], []),
    ("S15", "C0009", [], "환불 처리됐다는데 카드 내역에 아직 안 보여요", ["환불조회"], []),
    ("S16", "C0002", ["에어프라이어 언제 와요?"], "아 그냥 그거 취소해 주세요", ["주문취소"], []),
    ("S17", "C0009", ["세럼 반품한 거요"], "그거 환불 얼마 들어왔어요?", ["환불조회"], []),
    ("S18", "C0002", [], "에어프라이어 배송 조회해 주시고 견과는 취소할게요", ["배송조회", "주문취소"], []),
]


def customer_orders(cid):
    return sorted((o for o in ORDER_LIST if o["customer_id"] == cid), key=lambda o: o["ordered_at"], reverse=True)


def dev_history():
    """consultation_history → 문장 단위로 묶은 케이스 (주문번호는 가려서 같은 문장으로 봄)"""
    import re
    groups = {}
    for r in load_json("knowledge/consultation_history.json"):
        turns = [m["text"] for m in r["messages"] if m["role"] == "customer"]
        key = tuple(re.sub(r"ORD-\d{8}-\d{4}", "ORD-…", t) for t in turns)
        label = r["intent"]
        gold = r["sub_intents"] if label == "복합" else LABEL_MAP.get(label, [label])
        alts = ALSO_OK.get(label, []) + (MULTI_TURN_ALSO_OK if len(turns) > 1 and label == "배송조회" else [])
        if key not in groups:
            groups[key] = {"id": r["consultation_id"], "customer": r["customer_id"], "history": turns[:-1], "query": turns[-1],
                           "gold": gold, "alts": alts, "label": label, "weight": 0}
        groups[key]["weight"] += 1
    return list(groups.values())


def dev_contrast():
    return [{"id": i, "customer": c, "history": h, "query": q, "gold": g, "alts": a, "label": "직접작성", "weight": 1}
            for i, c, h, q, g, a in CONTRAST]


def call_method(method, case):
    from systems import workflow as wf
    rematched = []
    wf.match_item = lambda res, item, recent, listing: rematched.append(item) or []  # 재매칭 LLM 호출은 세지만 실행하지 않음
    res, orders = Result(), customer_orders(case["customer"])
    history = [{"role": "user", "content": t} for t in case["history"]]
    t0 = time.perf_counter()
    if method == "base":
        intents, _ = wf.classify(res, case["query"], history, orders)
        rawout = None
    else:
        ir = I.analyze(res, case["query"], history, orders, rematch=wf.match_item)
        intents, rawout = ir.intents, ir.raw
    return {"pred": intents, "raw": rawout, "sec": time.perf_counter() - t0, "tokens": res.prompt_tokens + res.completion_tokens,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens, "rematch": bool(rematched),
            "trace": res.trace[-1]}


def score(cases, preds):
    """정확 일치(엄격·관대), 재현율, 불필요 라벨, 누락, 환불조회 과다, 취소 탐지 — 가중치(건수) 반영"""
    s = Counter()
    for c, p in zip(cases, preds):
        w, gold, pred = c["weight"], set(c["gold"]), set(p)
        accept = [gold] + [set(a) for a in c["alts"]]
        best = min(accept, key=lambda g: len(pred ^ g))
        s["n"] += w
        s["strict"] += w * (pred == gold)
        s["lenient"] += w * (pred in accept)
        s["recall"] += w * len(pred & gold) / len(gold)
        s["extra"] += w * len(pred - best)
        s["missing"] += w * len(gold - pred)
        s["refund_over"] += w * ("환불조회" in pred and "환불조회" not in gold)
        s["cancel_gold"] += w * ("주문취소" in gold)
        s["cancel_hit"] += w * ("주문취소" in gold and "주문취소" in pred)
    return s


def fmt_score(s):
    n = s["n"]
    return (f"엄격 {s['strict']}/{n} · 관대 {s['lenient']}/{n} · 재현율 {s['recall'] / n:.0%} · 불필요 {s['extra']} · 누락 {s['missing']}"
            f" · 환불조회 과다 {s['refund_over']} · 취소 탐지 {s['cancel_hit']}/{s['cancel_gold']}")


def reinterpret(case, row, **kw):
    """저장된 LLM 원출력을 현재 코드 규칙으로 다시 해석 (LLM 호출 없음)"""
    history = [{"role": "user", "content": t} for t in case["history"]]
    picked = [ORDERS[i] for i in row["raw"]["order_ids"] if i in ORDERS]
    return I.interpret(row["raw"], case["query"], I.user_texts(case["query"], history), picked, **kw)


def report(results):
    """results = {set: {"cases": [...], "runs": {method: [call 결과]}}} → 표 출력.
    v2 는 원출력을 현재 규칙으로 다시 해석해 채점하고, ablation(규칙·요청/맥락 끄기)도 같은 원출력으로 계산"""
    for sname, block in results.items():
        cases = block["cases"]
        unit = [{**c, "weight": 1} for c in cases]
        preds_by = {}
        for method, rows in block["runs"].items():
            if method.startswith("v2"):
                irs = [reinterpret(c, r) for c, r in zip(cases, rows)]
                preds = [ir.intents for ir in irs]
                for r, ir in zip(rows, irs):
                    r["trace"] = ir.trace_line()
            else:
                preds = [r["pred"] for r in rows]
            preds_by[method] = preds
            lat = sum(r["sec"] for r in rows) / len(rows)
            tok = sum(r["tokens"] for r in rows) / len(rows)
            ctok = sum(r["completion_tokens"] for r in rows) / len(rows)
            print(f"[{sname} · {method}] 문장 {len(rows)}개: {fmt_score(score(unit, preds))}")
            if sname == "d1":
                print(f"    200건 가중: {fmt_score(score(cases, preds))}")
            print(f"    평균 {lat:.2f}초 · 평균 {tok:.0f} tokens (출력 {ctok:.0f}) · 재매칭 필요 {sum(r['rematch'] for r in rows)}건")
            if method.startswith("v2"):
                for label, kw in (("ablation: LLM 라벨만(종류·규칙 무시)", {"use_rules": False, "use_kind": False}),
                                  ("ablation: + LLM 요청/맥락(규칙 없음)", {"use_rules": False}),
                                  ("ablation: LLM 라벨 + 코드 규칙(요청/맥락 무시)", {"use_kind": False})):
                    alt = [reinterpret(c, r, **kw).intents for c, r in zip(cases, rows)]
                    print(f"    {label}: {fmt_score(score(unit, alt))}")
                    if sname == "d1":
                        print(f"      200건 가중: {fmt_score(score(cases, alt))}")
                fixes = Counter(n.split(":")[0] for c, r in zip(cases, rows) for n in reinterpret(c, r).notes)
                print(f"    코드 보정 발생: {dict(fixes)}")
        if {"base", "v2"} <= set(block["runs"]):  # 라우터 모의: 단순 문장은 base, 나머지는 v2 (둘 다 실행했으므로 LLM 없이 계산)
            routed, lat, n2 = [], 0.0, 0
            for i, c in enumerate(cases):
                use_v2 = I.needs_structured(c["query"], [{"role": "user", "content": t} for t in c["history"]])[0]
                routed.append(preds_by["v2" if use_v2 else "base"][i])
                lat += block["runs"]["v2" if use_v2 else "base"][i]["sec"] * c["weight"]
                n2 += c["weight"] * use_v2
            total = sum(c["weight"] for c in cases)
            print(f"[{sname} · 라우터(base+v2)] v2 로 보낸 비율 {n2}/{total} (가중): {fmt_score(score(cases, routed))} · 가중 평균 {lat / total:.2f}초")
        print(f"  오답 ({sname})")
        for i, c in enumerate(cases):
            marks = {m: p[i] for m, p in preds_by.items()}
            if any(set(p) != set(c["gold"]) for p in marks.values()):
                print(f"   - {c['id']} [{c['label']}] {c['query']}  정답={c['gold']}  " + " | ".join(f"{m}={p}" for m, p in marks.items()))
                for m, rows in block["runs"].items():
                    if m.startswith("v2"):
                        print(f"       {m}: {rows[i]['trace']}")


def dev(argv):
    only = argv[argv.index("--only") + 1].split(",") if "--only" in argv else ["d1", "d2"]
    methods = argv[argv.index("--methods") + 1].split(",") if "--methods" in argv else ["base", "v2"]
    sets = {"d1": dev_history, "d2": dev_contrast}
    results = {}
    ids = set(argv[argv.index("--ids") + 1].split(",")) if "--ids" in argv else None
    for sname in only:
        cases = [c for c in sets[sname]() if ids is None or c["id"] in ids]
        results[sname] = {"cases": cases, "runs": {m: [call_method(m, c) for c in cases] for m in methods}}
    if "--out" in argv:
        path = argv[argv.index("--out") + 1]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1, default=str)
    report(results)


if __name__ == "__main__":
    if "--dev" in sys.argv:
        dev(sys.argv)
    elif "--rescore" in sys.argv:
        with open(sys.argv[sys.argv.index("--rescore") + 1], encoding="utf-8") as f:
            report(json.load(f))
    else:
        tests = [(k, v) for k, v in dict(globals()).items() if k.startswith("test_") and callable(v)]
        failed = 0
        for name, fn in tests:
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # assert 실패뿐 아니라 예외도 실패로 세고 계속 진행
                failed += 1
                print(f"FAIL {name}: {type(e).__name__} {e}")
        print(f"\n{len(tests) - failed}/{len(tests)} 통과")
        sys.exit(1 if failed else 0)
