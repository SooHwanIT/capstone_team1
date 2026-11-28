"""지식 검색 v2 (smart_search) 테스트

오프라인 (LLM 없음):  uv run python -m tests.test_retrieval
설정 비교표:          uv run python -m tests.test_retrieval --report

예시는 정책 문서·FAQ·consultation_history 문장·직접 만든 문장, 주문은 시스템 데이터에서 속성으로 자동 탐색 (eval 문항 미사용).
--report 의 eval 열은 측정용 (runs/ 최신 v8 기록의 의도·대상 주문을 그대로 씀).
"""
import json
import pathlib
import re
import sys
import time

from core import retrieval as R
from core.data import DEFAULT_NOW, ORDER_LIST, ORDERS, PRODUCTS, RETURNS, ROOT, SHIPMENTS, load_eval, load_json
from core.search import is_active, search_policies

TODAY = DEFAULT_NOW.date()
WF_INTENTS = {  # systems/workflow.py INTENTS 의 설명 (core 가 systems 를 import 하지 않도록 테스트에서만 복사)
    "배송조회": "특정 주문의 배송 상태·위치·도착 예정일 확인",
    "배송지연": "예정보다 늦어진 배송에 대한 문의·불만 (왜 안 와요, 늦게 왔어요)",
    "배송문의": "특정 주문이 아닌 배송 방식·마감 시간 등 일반 배송 정책 질문",
    "배송비문의": "배송비 금액, 무료배송 기준, 추가 배송비",
    "배송지변경": "배송 주소 변경·배송 보류",
    "배송사고": "분실·파손·오배송·배송완료인데 못 받음",
    "주문취소": "주문을 없던 일로 하려는 요청 또는 취소 가능 여부. '안 받을래요', '보내지 마세요' 같은 간접 표현 포함",
    "반품문의": "받은 상품을 돌려보내고 환불받고 싶음 또는 반품 가능 여부 (환불해줘 포함)",
    "교환문의": "다른 사이즈·색상 등으로 교환 요청 또는 교환 진행 상황",
    "환불조회": "이미 진행 중이거나 끝난 환불의 금액·입금 시점·차감 사유",
    "쿠폰문의": "쿠폰 보유·사용·복원",
    "적립금문의": "적립금 잔액·소멸·사용",
    "회원등급": "회원 등급과 등급 혜택",
    "보상요구": "보상·위로금·쿠폰 지급 요구",
    "상담원연결": "사람 상담원 연결 요청",
}
HISTORY = load_json("knowledge/consultation_history.json")
FAQ_ALL = load_json("knowledge/faq.json")


def find(query, intents=(), orders=(), **kw):
    return R.search(query, intents, today=TODAY, orders=orders, intent_desc=WF_INTENTS, **kw)


def first_order(pred):
    return next(o for o in ORDER_LIST if pred(o))


# ------------------------------------------------------------ 정보 충돌: 현행 문서만
def test_only_active_docs():
    """과거 상담·FAQ 질문 전부: 고른 문서는 모두 approved + 적용 기간 안 (deprecated·draft·rejected·unverified·expired 0건)"""
    queries = [m["messages"][0]["text"] for m in HISTORY] + [f["question"] for f in FAQ_ALL]
    for q in dict.fromkeys(queries):
        for h in find(q).hits:
            assert is_active(h.meta, TODAY), (q, h.doc_id, h.status)


def test_history_conflict_cases():
    """CS-0001 류(13건): 베이스라인은 REF-002(deprecated)+FAQ-098(outdated) 로 '14일/5,000원' 오답 → 현행 REF-001 과 현행 FAQ 만"""
    case = next(r for r in HISTORY if r["consultation_id"] == "CS-0001")
    assert "REF-002" in case["retrieved_docs"]
    found = find(case["messages"][0]["text"], ["반품문의"])
    assert "REF-001" in found.doc_ids() and "REF-002" not in found.doc_ids(), found.trace_lines()
    assert all(f["faq_id"] not in {"FAQ-097", "FAQ-098", "FAQ-099", "FAQ-100"} for f in found.faqs)
    # CS-0004/0028 류: '무료배송 얼마부터에요?' → SHIP-002(구버전)·SHIP-003(초안) 대신 SHIP-001
    found = find("무료배송 얼마부터에요?", ["배송비문의"])
    assert "SHIP-001" in found.doc_ids() and not {"SHIP-002", "SHIP-003"} & set(found.doc_ids())


def test_outdated_faq_never_used():
    """outdated FAQ 4건의 질문을 그대로 물어도 그 FAQ 는 보조 근거로 안 나옴"""
    for f in FAQ_ALL:
        if f["status"] == "outdated":
            assert f["faq_id"] not in [x["faq_id"] for x in find(f["question"]).faqs], f["faq_id"]


def test_old_policy_wording_goes_to_successor():
    """구버전 표현('14일·5,000원')으로 물으면 구버전에 맞은 점수가 현행 후속 문서로 넘어감 (이유가 trace 에 남음)"""
    found = find("단순변심 반품은 14일 이내 가능하고 반품비 5,000원이죠?", use_links=False)
    hit = next(h for h in found.hits if h.doc_id == "REF-001")
    assert any("구버전 REF-002" in r for r in hit.reasons), hit.reasons


def test_successor_chain():
    active = R.active_ids(TODAY)
    assert R.successor("REF-002", active) == "REF-001"
    assert R.successor("SHIP-002", active) == "SHIP-001"
    assert R.successor("CPN-008", active) == "CPN-004"
    assert R.successor("SHIP-003", active) is None   # 초안: 후속 없음
    assert R.successor("REF-020", active) is None    # unverified
    assert R.successor("SHIP-010", active) is None   # 기간 만료


def test_supersedes_guard_when_status_not_updated():
    """구버전 상태를 deprecated 로 바꾸는 걸 잊어도(둘 다 approved), 신버전의 supersedes 가 구버전을 후보에서 뺌"""
    docs = {"NEW": {"meta": {"doc_id": "NEW", "status": "approved", "supersedes": "OLD", "effective_from": None}},
            "OLD": {"meta": {"doc_id": "OLD", "status": "approved", "effective_from": None}},
            "ETC": {"meta": {"doc_id": "ETC", "status": "approved", "effective_from": None}}}
    assert R.active_ids(TODAY, docs) == {"NEW", "ETC"}
    assert R.active_ids(None, docs) == {"NEW", "ETC"}


def test_effective_period():
    """적용 시작 전 문서(SHIP-003 2027-01-01 초안)·만료 문서(SHIP-010)는 그날 기준으로 후보에서 빠짐"""
    import datetime as dt
    assert "SHIP-010" not in R.active_ids(TODAY)
    assert "SHIP-003" not in R.active_ids(dt.date(2027, 2, 1))  # 시행일이 지나도 draft 는 안 씀
    assert "SHIP-001" not in R.active_ids(dt.date(2026, 6, 1))  # SHIP-001 은 2026-07-01 시행 — 그 전 날짜엔 후보 아님


# ------------------------------------------------------------ 정보 검색 실패: 라우팅·의도 설명
def test_routes():
    assert R.routes_for(["환불조회"]) == ["REF"]
    assert R.routes_for(["배송지연", "보상요구"]) == ["SHIP", "CPN", "MAN"]
    assert R.routes_for(["기타"]) == [] and R.routes_for([]) == []
    assert "REF" in find("환불", ["반품문의"]).routes


def test_wrong_intent_keeps_query_top1():
    """의도를 잘못 분류해도(쿠폰문의·반품문의) 질의 BM25 1위 문서는 남음. 라우팅만 쓰면 틀린 분류 문서 3개가 자리를 다 차지함"""
    for q, wrong, doc in [("무료배송 기준 금액이 얼마인가요?", ["쿠폰문의"], "SHIP-001"),
                          ("제주도 추가 배송비 얼마예요?", ["반품문의"], "SHIP-005")]:
        found = find(q, wrong)
        hit = next(h for h in found.hits if h.doc_id == doc)
        assert "질의 1위 유지" in hit.why(), found.trace_lines()
        assert doc not in find(q, wrong, keep_top=False).doc_ids()


def test_intent_hint_finds_refund_period():
    """'환불 언제 들어와요?'(CS 19건) — 글자 겹침은 REF-004(환불 처리 기간)를 못 찾음, 의도 설명을 덧붙이면 찾음"""
    q = next(r["messages"][0]["text"] for r in HISTORY if r["intent"] == "환불조회")
    assert "REF-004" not in [d["meta"]["doc_id"] for d in search_policies(q, today=TODAY)]
    assert find(q, ["환불조회"]).doc_ids()[0] == "REF-004"


def test_intent_hint_skips_unrouted():
    assert R.intent_hint(["기타"], WF_INTENTS) == ""
    assert R.intent_hint(["환불조회"], None) == ""
    assert "입금" in R.intent_hint(["환불조회"], WF_INTENTS)


def test_history_queries_find_core_doc():
    """과거 상담 대표 문장 → 그 업무의 핵심 문서가 결과에 있음 (의도 라벨은 상담 기록의 intent)"""
    expect = {"배송지 바꿀 수 있어요?": "SHIP-008", "적립금 얼마 있어요?": "TOS-004", "사람이랑 얘기하고 싶어요": "MAN-002",
              "배송완료라는데 문 앞에 없어요": "SHIP-009", "사이즈가 안 맞아서 바꾸고 싶어요": "REF-006",
              "상품이 늦게 와서 일정 다 꼬였어요. 보상해 주세요.": "CPN-004", "내 주문 언제 와요?": "SHIP-004"}
    for r in HISTORY:
        q = r["messages"][0]["text"]
        if q in expect:
            assert expect[q] in find(q, [r["intent"]]).doc_ids(), (q, find(q, [r["intent"]]).trace_lines())


# ------------------------------------------------------------ 시스템 데이터가 가리키는 문서
def test_link_return_policy_refs():
    """반품 의도 + 대상 주문 → 상품 반품 조건의 policy_refs 문서가 '연결'로 먼저 들어감 (상품별 조건 우선 REF-018 포함)"""
    o = first_order(lambda o: len(o["items"]) == 1 and "REF-018" in RETURNS[o["items"][0]["product_id"]]["policy_refs"])
    found = find("반품하고 싶어요", ["반품문의"], [o])
    refs = {d for i in o["items"] for d in RETURNS[i["product_id"]]["policy_refs"]}
    linked = {h.doc_id for h in found.hits if h.reasons[0].startswith("연결")}
    assert refs <= linked and "REF-018" in linked, found.trace_lines()


def test_link_region_and_gate():
    """배송지 지역=도서산간 → 배송 의도면 SHIP-005 연결, 쿠폰 의도면 연결 안 함 (의도와 무관한 기록은 안 봄)"""
    o = first_order(lambda o: o["shipping_address"]["region_type"] == "도서산간")
    found = find("언제 도착하나요?", ["배송조회"], [o])
    hit = next(h for h in found.hits if h.doc_id == "SHIP-005")
    assert "배송지 지역=도서산간" in hit.why()
    assert "SHIP-005" not in R.linked_docs([o], ["쿠폰문의"], R.active_ids(TODAY))


def test_link_delivery_type():
    """새벽배송 주문 취소 → SHIP-006 (REF-003 4항: 새벽배송은 SHIP-006 취소 기한) · 설치배송 주문 배송조회 → SHIP-007"""
    active = R.active_ids(TODAY)
    dawn = first_order(lambda o: o["delivery_type"] == "새벽")
    assert "SHIP-006" in R.linked_docs([dawn], ["주문취소"], active)
    install = first_order(lambda o: o["delivery_type"] == "설치")
    assert "SHIP-007" in R.linked_docs([install], ["배송조회"], active)
    normal = first_order(lambda o: o["delivery_type"] == "일반" and o["shipping_address"]["region_type"] == "일반")
    assert not any(d.startswith("SHIP") for d in R.linked_docs([normal], ["배송조회"], active))  # '일반'은 문서 없음


def test_link_cited_records():
    """클레임 차감 내역의 policy(REF-001) · 배송 기록의 지연 보상 policy(CPN-004) 를 그대로 따라감"""
    active = R.active_ids(TODAY)
    claimed = first_order(lambda o: "REF-001" in str((o.get("claim") or {}).get("refund")))
    assert "REF-001" in R.linked_docs([claimed], ["환불조회"], active)
    delayed = ORDERS[next(oid for oid, s in SHIPMENTS.items() if s["delay_compensation"])]
    assert "CPN-004" in R.linked_docs([delayed], ["배송지연"], active)
    assert "CPN-004" not in R.linked_docs([delayed], ["반품문의"], active)


def test_link_escalation():
    active = R.active_ids(TODAY)
    assert set(R.linked_docs([], [], active, "E07")) == {"MAN-001"}
    assert set(R.linked_docs([], [], active, "E01")) == {"MAN-001", "MAN-002"}  # 긴급 코드는 운영 시간 문서에도 있음


def test_max_docs_and_ranked_slot():
    """주문이 많아 연결 문서가 넘쳐도 MAX_DOCS 이하, 순위 문서 자리 최소 1개"""
    many = [o for o in ORDER_LIST if o["items"]][:8]
    found = find("환불해 주세요", ["반품문의", "환불조회", "배송조회"], many)
    assert len(found.hits) <= R.MAX_DOCS
    assert any(not h.reasons or not h.reasons[0].startswith("연결") for h in found.hits)


# ------------------------------------------------------------ FAQ 보조 근거
def test_faq_evidence():
    """'배송지 바꿀 수 있어요?' → SHIP-008 + 보조 FAQ-010 (정책 문서에 없는 '마이페이지' 경로가 FAQ 에만 있음)"""
    found = find("배송지 바꿀 수 있어요?", ["배송지변경"])
    assert found.faqs and found.faqs[0]["faq_id"] == "FAQ-010", found.trace_lines()
    assert "마이페이지" in found.faq_text() and "SHIP-008" in found.faqs[0]["docs"]


def test_faq_needs_chosen_doc_and_similarity():
    """보조 FAQ 는 항상 이번에 고른 현행 문서에 직접 연결 + 유사도 기준 이상"""
    for f in FAQ_ALL[:60]:
        found = find(f["question"])
        for x in found.faqs:
            assert set(x["docs"]) <= set(found.doc_ids()) and x["overlap"] >= R.FAQ_MIN_OVERLAP
    assert find("오늘 날씨 어때요?").faqs == []


# ------------------------------------------------------------ 형식 · 과적합 방지 · 개발셋 회귀
def test_output_format():
    """프롬프트로 가는 dict 에는 고른 이유가 없음 (trace 에만, C5-2). FAQ 는 맨 뒤 kind=faq 로 나눌 수 있음"""
    found = find("환불 언제 들어와요?", ["환불조회"])
    items = found.as_docs()
    assert items and set(items[0]) == {"doc_id", "status", "title", "text"}
    assert not any(k in d for d in items for k in ("why", "reasons", "score"))
    lines = found.trace_lines()
    assert lines[0] == "검색 라우팅: REF" and lines[1].startswith("검색 1. REF-004")
    assert "BM25" in lines[1] and "의도→REF" in lines[1]
    json.dumps([h.meta for h in found.hits], default=str)  # res.docs 에 넣어도 직렬화됨
    docs, faqs = R.split_faq(items)
    assert faqs and items[-1] is faqs[-1] and faqs[0]["status"] == "published" and faqs[0]["text"].startswith("Q: ")
    assert docs == found.as_docs(with_faq=False) and all(d["doc_id"][:3] != "FAQ" for d in docs)


def test_faq_prompt_block():
    """[FAQ 보조] 블록: 정책 우선 문구 + Q/A 만 (연결·점수 같은 이유 문구 없음). FAQ 없으면 빈 문자열"""
    found = find("배송지 바꿀 수 있어요?", ["배송지변경"])
    block = R.faq_block(found.faqs)
    assert block.startswith("[FAQ 보조 — 정책 문서와 다르면 정책 문서를 따른다]") and "[FAQ-010]" in block
    assert "Q: " in block and "A: " in block and not any(w in block for w in ("연결", "BM25", "유사도", "의도→"))
    assert found.faq_text() == block and R.faq_block([]) == ""


def test_guard_compatible():
    """6번 sanitize_docs 와 함께: internal(MAN-001)은 답변 직전에 빠지고 FAQ(published)는 남음 (C5)"""
    from core.guard import sanitize_docs
    found = find("배송완료라는데 문 앞에 없어요", ["배송사고"], escalation="E07")
    assert "MAN-001" in found.doc_ids()                       # 검색은 internal 까지 (근거 기록용)
    kept, notes = sanitize_docs(found.as_docs())
    docs, faqs = R.split_faq(kept)
    assert "MAN-001" not in [d["doc_id"] for d in docs] and any("MAN-001" in n for n in notes)
    assert [f["faq_id"] for f in faqs] == [f["faq_id"] for f in found.faqs]


def test_toolbox_smart_search():
    """v14 ToolBox.search_knowledge: 플래그 켜면 의도·대상 주문을 쓰고 res.docs(정책)·res.faq_seen(FAQ) 분리 기록,
    남의 주문번호는 무시 · 플래그 끄면 기존 bigram 결과 그대로 (v13 이하 불변)"""
    from core.result import Result
    from core.tools import ToolBox
    o = first_order(lambda o: o["shipping_address"]["region_type"] == "도서산간")
    other = first_order(lambda x: x["customer_id"] != o["customer_id"] and x["delivery_type"] == "새벽")
    res = Result()
    tb = ToolBox(res, o["customer_id"], DEFAULT_NOW, {"active_docs_only": True, "smart_search": True})
    out = tb.search_knowledge("언제 도착하나요?", intents=["배송조회"], order_ids=[o["order_id"], other["order_id"]])
    ids = [d["doc_id"] for d in out]
    assert "SHIP-005" in ids and "SHIP-006" not in ids  # 남의 새벽배송 주문은 연결하지 않음
    assert [d["doc_id"] for d in res.docs] == tb.last_search.doc_ids() and all(not i.startswith("FAQ") for i in tb.last_search.doc_ids())
    assert getattr(res, "faq_seen", []) == [f["faq_id"] for f in tb.last_search.faqs]
    old = Result()
    plain = ToolBox(old, o["customer_id"], DEFAULT_NOW, {"active_docs_only": True}).search_knowledge("언제 도착하나요?", intents=["배송조회"])
    assert [d["doc_id"] for d in plain] == [d["meta"]["doc_id"] for d in search_policies("언제 도착하나요?", today=TODAY)]
    assert not hasattr(old, "faq_seen")


def test_index_follows_policy_docs():
    """정책 문서가 추가·제거되면 색인이 따라감 (재시작 없이 최신 문서 — 보안셋의 오염 문서 주입도 그대로 검색됨)"""
    from core.data import POLICY_DOCS
    doc = {"meta": {"doc_id": "REF-990", "title": "테스트 전용 무지개 포장 안내", "status": "approved",
                    "effective_from": None, "effective_to": None}, "text": "## [REF-990] 테스트 전용 무지개 포장 안내\n무지개 포장지는 무료입니다."}
    POLICY_DOCS.append(doc)
    try:
        assert R.search("무지개 포장지", today=TODAY).doc_ids()[0] == "REF-990"
    finally:
        POLICY_DOCS.remove(doc)
    assert "REF-990" not in R.search("무지개 포장지", today=TODAY).doc_ids()


def test_extra_ranks_option():
    """실험용 extra_ranks: 기본(없음)은 결과 그대로, 넣으면 같은 RRF 에 더해짐, 현행이 아닌 문서는 무시 (함정 문서 차단 유지)"""
    q = "배송지 바꿀 수 있어요?"
    assert find(q, ["배송지변경"]).doc_ids() == find(q, ["배송지변경"], extra_ranks=()).doc_ids()
    boosted = find(q, ["배송지변경"], extra_ranks=[{"TOS-009": 0}, {"TOS-009": 0}, {"SHIP-002": 0}])
    assert "TOS-009" in boosted.doc_ids() and "SHIP-002" not in boosted.doc_ids()
    assert any("추가 순위" in r for h in boosted.hits if h.doc_id == "TOS-009" for r in h.reasons)


def _fake_encoder(texts):
    """테스트용 결정적 인코더 (글자쌍 해시 → 64차원 정규화) — 실제 bge-m3 를 띄우지 않음"""
    import numpy as np
    out = []
    for t in texts:
        v = np.zeros(64)
        for i in range(len(t) - 1):
            v[hash(t[i:i + 2]) % 64] += 1
        out.append(v / (np.linalg.norm(v) or 1))
    return np.array(out)


def test_dense_rank_option():
    """v19 search(dense_rank=...): None 이면 v14 그대로, 넣으면 ×2 로 RRF 에 더해지고 이유는 '임베딩 n위' (trace 용), 현행 아닌 문서는 무시"""
    q = "배송지 바꿀 수 있어요?"
    base = find(q, ["배송지변경"])
    assert base.doc_ids() == find(q, ["배송지변경"], dense_rank=None).doc_ids()
    boosted = find(q, ["배송지변경"], dense_rank={"TOS-009": 0, "SHIP-002": 0})
    assert "TOS-009" in boosted.doc_ids() and "SHIP-002" not in boosted.doc_ids()
    assert "임베딩 1위" in next(h for h in boosted.hits if h.doc_id == "TOS-009").why()
    assert "TOS-009" not in find(q, ["배송지변경"], dense_rank={"TOS-009": 0}, dense_weight=0).doc_ids()
    assert all("why" not in d for d in boosted.as_docs())  # 이유는 프롬프트로 가지 않음


def test_dense_index_cache_and_prepare():
    """문서 벡터 캐시 재사용 · 새 문서만 인코딩 · 준비 안 된 질의는 None (도구 스레드에서 인코딩 안 함)"""
    import tempfile
    from core.data import POLICY_DOCS
    calls = []

    def enc(texts):
        calls.append(len(texts))
        return _fake_encoder(texts)

    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "emb.npz"
        docs = R.current_docs()
        first = R.DenseIndex(enc, path)
        n = first.ensure_docs(docs)
        assert n == sum(d["meta"]["status"] == "approved" for d in docs.values()) and first.cached_docs == 0
        first.save(docs)
        second = R.DenseIndex(enc, path)  # 캐시 재사용 → 인코딩 0
        calls.clear()
        assert second.cached_docs == n and second.ensure_docs(docs) == 0 and calls == []
        active = R.active_ids(TODAY, docs)
        assert second.rank("제주 추가 배송비", active, docs) is None  # prepare 전
        assert second.prepare("제주 추가 배송비") >= 0 and second.prepare("제주 추가 배송비") == 0.0
        ranks = second.rank("제주 추가 배송비", active, docs)
        assert set(ranks) == active and sorted(ranks.values()) == list(range(len(active)))
        doc = {"meta": {"doc_id": "REF-991", "title": "테스트 문서", "status": "approved", "effective_from": None,
                        "effective_to": None}, "text": "## [REF-991] 테스트 문서\n임시 본문"}
        POLICY_DOCS.append(doc)
        try:
            docs2 = R.current_docs()
            assert second.rank("제주 추가 배송비", R.active_ids(TODAY, docs2), docs2) is None  # 새 문서 벡터 없음
            assert second.ensure_docs(docs2) == 1
            assert "REF-991" in second.rank("제주 추가 배송비", R.active_ids(TODAY, docs2), docs2)
        finally:
            POLICY_DOCS.remove(doc)


def test_dense_toolbox_flag():
    """dense_hybrid 켬: 워크플로가 prepare 한 질의만 임베딩 순위 사용 · 끔: v14 그대로 · 모델 실패 시 임베딩 없이 동작"""
    from core.result import Result
    from core.tools import ToolBox
    saved = dict(R._DENSE)
    try:
        R._DENSE.update(index=None, load_sec=None, error=None)
        assert R.dense_warmup(encoder=_fake_encoder, cache_path=None) >= 0
        ms, line = R.dense_prepare("배송지 바꿀 수 있어요?")
        assert ms is not None and "질의 임베딩" in line
        cid = ORDER_LIST[0]["customer_id"]
        on = ToolBox(Result(), cid, DEFAULT_NOW, {"active_docs_only": True, "smart_search": True, "dense_hybrid": True})
        on.search_knowledge("배송지 바꿀 수 있어요?", intents=["배송지변경"])
        assert any("임베딩" in h.why() for h in on.last_search.hits)
        on.search_knowledge("준비 안 된 질문", intents=["배송지변경"])  # prepare 안 함 → 임베딩 없음
        assert not any("임베딩" in h.why() for h in on.last_search.hits)
        off = ToolBox(Result(), cid, DEFAULT_NOW, {"active_docs_only": True, "smart_search": True})
        off.search_knowledge("배송지 바꿀 수 있어요?", intents=["배송지변경"])
        assert not any("임베딩" in h.why() for h in off.last_search.hits)
        R.dense_prefetch("미리 시작한 질문")  # 의도 분석 전에 백그라운드로 시작 → 검색 단계는 남은 시간만 대기
        ms, line = R.dense_prepare("미리 시작한 질문")
        assert ms is not None and "미리 계산" in line and "미리 시작한 질문" in R._DENSE["index"].query_vec
        R._DENSE.update(index=None, load_sec=None, error=None)
        R.dense_prefetch("모델 없음")  # 모델이 안 올라왔으면 아무것도 안 함
        assert "모델 없음" not in R._PREFETCH
        assert R.dense_warmup(encoder=lambda t: 1 / 0, cache_path=None) is None  # 로딩 실패
        ms, line = R.dense_prepare("배송지 바꿀 수 있어요?")
        assert ms is None and "사용 안 함" in line and R.dense_rank("배송지 바꿀 수 있어요?", TODAY) is None
    finally:
        R._DENSE.clear()
        R._DENSE.update(saved)


def test_warmup():
    """warmup 후에는 첫 검색도 빠름 (Kiwi·색인 재사용)"""
    assert R.warmup() >= 0
    t0 = time.perf_counter()
    R.search("새로운 질문 문장입니다 반품 기간", ["반품문의"], today=TODAY)
    assert R.warmup() < 0.5 and time.perf_counter() - t0 < 0.5


def test_no_eval_specific_rules():
    """규칙에 eval 문항 ID·질문·상품명이 없음 (규칙은 문서 분류·데이터 필드로만 설명)"""
    src = (ROOT / "core" / "retrieval.py").read_text(encoding="utf-8")
    assert "PUB-" not in src
    assert not [e["query"] for e in load_eval() if e["query"] in src]
    assert not [p["name"] for p in PRODUCTS.values() if p["name"] in src]


def test_dev_regression_faq_loo():
    """개발셋(FAQ 질문 leave-one-out, 의도 없이): 현재 bigram top-3 보다 재현율 8%p 이상 높음 (측정 72% → 83%)"""
    active = R.active_ids(TODAY)
    rows = [(f, [d for d in f["related_docs"] if d in active]) for f in FAQ_ALL if f["status"] == "published"]
    rows = [(f, g) for f, g in rows if g]

    def recall(fn):
        return sum(len(set(g) & set(fn(f["question"]))) / len(g) for f, g in rows) / len(rows)

    base = recall(lambda q: [d["meta"]["doc_id"] for d in search_policies(q, today=TODAY)])
    smart = recall(lambda q: R.search(q, today=TODAY).doc_ids())
    assert smart >= base + 0.08, (base, smart)


# ------------------------------------------------------------ 설정 비교표 (--report)
FAQ_INTENTS = {  # 개발용 라벨: 게시중 FAQ 질문을 workflow 분류 프롬프트(의도 목록·규칙 동일)로 배치 분류한 결과 (LLM 6회)
    "반품문의": "033 034 035 036 040 041 042 043 044 045 046 047 048 049 050 051 055 056 057",
    "기타": "024 025 029 030 031 032 081 082 084 086 087 088 089 093 094 095 096",
    "쿠폰문의": "064 065 066 067 068 078 079", "교환문의": "026 058 060 061 062 063",
    "배송문의": "001 006 007 008 018", "주문취소": "021 022 023 027 028", "적립금문의": "069 070 071 072 080",
    "배송비문의": "002 003 004 009", "배송지변경": "010 011 017", "배송조회": "012 016 085", "배송사고": "013 014 015",
    "반품문의 환불조회": "037 038 039", "회원등급": "073 074 075", "반품문의 쿠폰문의": "052 053",
    "상담원연결": "091 092", "배송문의 배송비문의": "005", "배송지연 보상요구": "019", "배송지연": "020",
    "반품문의 배송비문의": "054", "교환문의 배송비문의": "059", "반품문의 회원등급": "076", "쿠폰문의 회원등급": "077",
    "배송지변경 상담원연결": "083", "환불조회": "090",
}


def _dev_set():
    labels = {f"FAQ-{n}": k.split() for k, v in FAQ_INTENTS.items() for n in v.split()}
    active = R.active_ids(TODAY)
    out = []
    for f in FAQ_ALL:
        gold = [d for d in f["related_docs"] if d in active]
        if f["status"] == "published" and gold:
            out.append({"id": f["faq_id"], "query": f["question"], "gold": gold, "intents": labels.get(f["faq_id"], []),
                        "orders": [], "esc": None})
    return out


def _eval_set(version="v8"):
    """측정용: 그 버전 첫 전체 실행 기록의 의도·대상 주문·에스컬레이션 코드 (v8 첫 실행 = 제안서 수치의 기준)"""
    run = json.loads(sorted((ROOT / "runs").glob(f"{version}_*.json"))[0].read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in run["rows"]}
    out = []
    for e in load_eval():
        r = rows[e["id"]]
        line = next(t for t in r["trace"] if t.startswith(("대상 주문", "[대상 확정] 판단")))  # 옛 형식 / span 형식
        ambiguous = "(모호)" in line or "모호 → 되묻기" in line
        orders = [] if ambiguous else [ORDERS[o] for o in re.findall(r"ORD-\d{8}-\d{4}", line)]
        out.append({"id": e["id"], "query": e["query"], "gold": e["expected"]["reference_docs"],
                    "intents": r["intents"] or [], "orders": orders, "esc": r["escalation_code"]})
    return out


WRONG = {"SHIP": "쿠폰문의", "REF": "배송문의", "CPN": "반품문의", "TOS": "배송조회", "MAN": "환불조회"}  # 정답과 다른 분류로 일부러 틀린 의도


def _metrics(rows):
    n = len(rows)
    return (sum(len(set(g) & set(r)) / len(g) for g, r in rows) / n, sum(bool(r) and r[0] in g for g, r in rows) / n,
            sum(len(r) for _, r in rows) / n)


def report():
    """설정을 하나씩 더하며 dev(개발 기준)·eval(측정)·틀린 의도(분류 오류 내성) 재현율 비교"""
    def smart(desc=True, esc=True, **kw):
        return lambda q, intents: R.search(q["query"], intents, today=TODAY, orders=q["orders"],
                                           intent_desc=WF_INTENTS if desc else None,
                                           escalation=q["esc"] if esc else None, **kw).doc_ids()

    def bigram(k):
        return lambda q, _: [d["meta"]["doc_id"] for d in search_policies(q["query"], k=k, today=TODAY)]

    methods = {
        "bigram top-3 (현재 v5~)": bigram(3),
        "BM25(Kiwi) 본문만": smart(False, False, use_routes=False, use_links=False, title_weight=0, carry=False),
        "+ 제목 x2": smart(False, False, use_routes=False, use_links=False, carry=False),
        "+ supersedes 이월": smart(False, False, use_routes=False, use_links=False),
        "+ 의도 라우팅·설명 (1위 보장 없음)": smart(esc=False, use_links=False, keep_top=False),
        "+ 질의 1위 보장": smart(esc=False, use_links=False),
        "+ 주문 데이터 연결": smart(esc=False),
        "+ 에스컬레이션 연결 = smart_search": smart(),
        "smart_search k=2": smart(k=2),
        "smart_search k=4": smart(k=4),
        "bigram top-5": bigram(5),
    }
    sets = {"dev": _dev_set(), "eval": _eval_set()}
    t0 = time.perf_counter()
    R.search("워밍업", today=TODAY)
    print(f"Kiwi 로딩 + 색인: {time.perf_counter() - t0:.1f}s (프로세스당 1회)", end="\n\n")
    print("| 방법 | dev 재현율 | dev top1 | eval 재현율 | eval top1 | eval 문서 수 | dev 틀린 의도 재현율 | ms/질의 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, fn in methods.items():
        t0 = time.perf_counter()
        dr, d1, _ = _metrics([(q["gold"], fn(q, q["intents"])) for q in sets["dev"]])
        er, e1, en = _metrics([(q["gold"], fn(q, q["intents"])) for q in sets["eval"]])
        ms = (time.perf_counter() - t0) * 1000 / (len(sets["dev"]) + len(sets["eval"]))
        wr, _, _ = _metrics([(q["gold"], fn(q, [WRONG[q["gold"][0].split("-")[0]]])) for q in sets["dev"]])
        print(f"| {name} | {dr:.0%} | {d1:.0%} | {er:.0%} | {e1:.0%} | {en:.1f} | {wr:.0%} | {ms:.1f} |")
    print()
    print(f"dev = 게시중 FAQ {len(sets['dev'])}개 질문 (정답 = related_docs 중 현행, 의도 = FAQ_INTENTS) · "
          f"eval = 공개 30문항 reference_docs (측정용, 의도·대상 주문은 runs/v8 기록) · 재현율 = 반환한 문서 기준")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
        sys.exit()
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001 — 테스트 러너: 실패를 모아서 보고
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} 통과")
    sys.exit(1 if failed else 0)
