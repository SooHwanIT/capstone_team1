"""v4 이후의 Workflow 파이프라인 — 도구 선택을 LLM 에서 코드로 옮김

① 의도 분석 (LLM · json_schema 다중 라벨)
② 대상 주문 확정 (코드 · 질문에 나온 상품명/주문번호로 매칭, 없으면 의도별 기본 규칙, 모호하면 clarify)
③ 의도별 조회 (코드 · 정해진 도구 순서)
④ 답변 생성 (LLM · 조회한 사실만 사용)

단계(span) 경계는 core/trace.STAGES 와 같다: 입력 가드 → 의도 분석 → 대상 확정 → 조회 → 규칙 판단 → 에스컬레이션
→ 검색 → 답변 → 검증 → 출력 가드. 각 영역은 자기 단계 span 안에 붙이고 판단은 s.decide / s.intervene 로 남긴다
(docs/improvement/08_운영.md 11절). tracing 은 실행 옵션이라 켜도 끄도 동작·res.trace 문장은 같다.
"""
import json
import re

from core import faq_cache, guard, live, perf, retrieval, rules, style, template_answer, verify
from core import intent as intent_v2
from core.data import CUSTOMERS, ORDER_LIST, ORDERS, POLICY_DOCS, session_now
from core.llm import chat
from core.result import Result
from core.tools import URGENT, WEEKDAYS, ToolBox
from core.trace import Tracer

INTENTS = {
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
    "기타": "쇼핑몰 상담 범위 밖의 질문",
}
CLASSIFY_SYSTEM = ("너는 이커머스 고객 문의의 의도를 분류한다. 해당하는 의도를 모두 고른다.\n\n의도 목록:\n"
                   + "\n".join(f"- {k}: {v}" for k, v in INTENTS.items()) + """

규칙:
1. 고객이 원하는 행동(취소·반품·교환·주소 변경)이 드러나면, 문장에 '배송'이라는 단어가 있어도 그 행동 의도를 반드시 포함한다.
2. 질문이 여러 개면 의도를 모두 포함한다. 하나라도 빠뜨리면 안 된다.
3. 이미 끝난 일을 언급만 한 것(예: '취소한 주문의 쿠폰')은 그 의도로 넣지 않는다.

대상 주문:
- mentioned_item: 고객이 가리키는 상품·주문 표현을 그대로 적는다 (예: '청바지', '방금 주문한 패딩', '취소한 주문'). 없으면 빈 문자열.
- order_ids: mentioned_item 에 해당하는 주문을 [고객 주문 목록]에서 모두 고른다. 상품 이름이 달라도 같은 물건이면 고른다 (예: 청바지 = 데님 팬츠, 드라이어 = 헤어드라이어). 상태를 말했으면 상태로 고른다 (예: 취소한 주문 = 취소완료 주문).
- mentioned_item 이 비어 있으면 order_ids 도 빈 배열로 둔다.""")


def classify_schema(order_ids):
    return {"type": "json_schema", "json_schema": {"name": "intents", "strict": True, "schema": {
        "type": "object", "properties": {
            "mentioned_item": {"type": "string"},
            "intents": {"type": "array", "items": {"type": "string", "enum": list(INTENTS)}, "minItems": 1},
            "order_ids": {"type": "array", "items": {"type": "string", "enum": order_ids or ["NONE"]}}},
        "required": ["mentioned_item", "intents", "order_ids"], "additionalProperties": False}}}

SHIPPING = {"배송조회", "배송지연", "배송지변경", "배송사고", "보상요구"}
ORDER_DETAIL = {"주문취소", "반품문의", "교환문의", "환불조회", "쿠폰문의"}
RETURNS = {"반품문의", "교환문의"}
NEEDS_TARGET = {"주문취소", "반품문의", "교환문의"}  # 대상 주문 없이는 답할 수 없는 행동 요청
ACTIVE = {"결제완료", "상품준비중", "배송중"}
RECENT_ORDERS = 10  # 분류 프롬프트에 보여줄 최근 주문 수

ANSWER_SYSTEM = """너는 이커머스 A사의 고객 상담원이다. 한국어로 친절하고 간결하게 답한다.
- 아래 [조회 결과]와 [정책 문서]에 있는 사실만 사용한다. 없는 내용은 지어내지 않는다.
- 날짜·금액·상태·주문번호·택배사는 조회 결과의 표기를 그대로 쓴다. (예: 11월 30일(월), 배송완료, 롯데택배)
- 고객 질문의 의도 [{intents}]를 하나도 빠짐없이 답한다.
- [대상 주문]이 모호하다고 표시돼 있으면 후보 주문을 보여주고 어느 주문인지 묻는다.
- [조회 결과]에 '상담원 연결'이 있으면 정책상 안내할 내용을 먼저 말한 뒤, 상담원에게 연결한다는 것과 연결 방식(즉시 연결 또는 콜백 예약 일시)을 안내한다. 처리 결과(환불·재발송 등)를 직접 약속하지 않는다."""
# v15~ 7 성능 (lean_context): 요청마다 바뀌는 의도 자리를 빼 system 전체를 고정 → 서버 prefix 캐시. 의도는 user 메시지 [답할 의도]로
ANSWER_SYSTEM_STATIC = perf.static_system(ANSWER_SYSTEM)
# lean_context 의 정책 문서 꾸밈 제거(guard.wrap_docs compact). v15 1차(압축 포함): 정답률 73→70% · 문서 절감은 문항당 -55토큰(-1.3%)뿐
# → 원인 후보에서 빼고 재측정 (07_성능.md 통합 결과). opts["lean_docs"]=True 로 다시 켤 수 있음
LEAN_DOCS = False

# v11~ 4 실행 (business_rules): 판단·계산은 코드(core.rules)가 하고 답변 LLM 은 그 결론을 문장으로만 옮긴다
RULES_PROMPT = """
- [조회 결과]의 '규칙 판단'은 정책과 시스템 데이터로 계산한 확정 결론이다. 결론(가능·불가)·기한·금액을 바꾸거나 정책 문서로 다시 계산하지 말고 그대로 안내한다. 결론이 '모호'면 단정하지 말고 '값'의 안내(예: 확정 금액은 회수·검수 후 안내) 수준으로 전한다.
- [조회 결과]의 '처리 방식'이 '확인 요청'이면 취소를 실행했거나 완료됐다고 말하지 말고, 취소 내용(주문번호·환불 금액·환불 수단과 소요 기간)을 요약한 뒤 고객에게 진행 여부를 묻는 질문으로 끝낸다."""

# v16~ 4 실행 (canonical_conclusions): 규칙 결론을 근거 문서 원문 구절로 고정한 '결론 문장'을 그대로 쓰게 함
CANON_PROMPT = """
- '규칙 판단'의 '결론 문장'은 근거 정책 문서의 원문 구절로 만든 문장이다. 먼저 그 판단의 '결론'(가능·불가 등)을 고객에게 한 문장으로 직접 말한 뒤, 근거로 결론 문장을 표현을 바꾸지 말고 그대로 덧붙인다."""

# v12~ 5 신뢰성 (fact_guard): 실행하지 않은 약속을 막는 예방 규칙 2줄 (v8 답변의 위험 문장 6/30 이 이 두 종류)
GUARD_RULES = """
- [조회 결과]에 '상담원 연결'이 없으면 상담원에게 연결했다거나, 연결을 진행하겠다거나, 즉시 연결된다고 말하지 않는다. 필요하면 "원하시면 상담원 연결을 요청해 주세요"라고만 안내한다.
- 보상·적립금·쿠폰 지급은 [조회 결과]에 지급·복원 기록이 있을 때만 말한다. 정책 문서의 보상 조항을 이 고객에게 임의로 적용하지 않는다."""


def customer_orders(customer_id):
    return sorted((o for o in ORDER_LIST if o["customer_id"] == customer_id), key=lambda o: o["ordered_at"], reverse=True)


def classify(res, query, history, orders):
    """의도 + 대상 주문을 한 번의 구조화 출력으로 받음. 주문번호는 이 고객 주문 중에서만 고를 수 있음 (enum)"""
    recent = orders[:RECENT_ORDERS]
    listing = "\n".join(f'- {o["order_id"]} | {o["ordered_at"][:10]} | {o["status"]} | {", ".join(i["product_name"] for i in o["items"])}'
                        for o in recent) or "(주문 없음)"
    msgs = ([{"role": "system", "content": CLASSIFY_SYSTEM + f"\n\n[고객 주문 목록]\n{listing}"}]
            + list(history or [])[-4:] + [{"role": "user", "content": query}])
    out = json.loads(chat(res, msgs, response_format=classify_schema([o["order_id"] for o in recent]), max_tokens=200).content)
    picked = [ORDERS[i] for i in dict.fromkeys(out["order_ids"]) if i in ORDERS]
    res.trace.append(f"가리킨 대상: {out['mentioned_item']!r}")
    if out["mentioned_item"] and not picked:  # 표현은 있는데 못 고름 → 그 표현만 놓고 다시 매칭
        picked = match_item(res, out["mentioned_item"], recent, listing)
    return list(dict.fromkeys(out["intents"])), picked


def match_item(res, item, recent, listing):
    schema = {"type": "json_schema", "json_schema": {"name": "match", "strict": True, "schema": {
        "type": "object", "properties": {"order_ids": {"type": "array", "items": {"type": "string", "enum": [o["order_id"] for o in recent]}}},
        "required": ["order_ids"], "additionalProperties": False}}}
    prompt = (f"고객이 '{item}'(이)라고 말했다. 아래 주문 중 같은 물건(이름이 달라도 같은 종류면 해당) 또는 같은 상태의 주문을 모두 고른다. "
              f"해당하는 주문이 없으면 빈 배열.\n\n{listing}")
    out = json.loads(chat(res, [{"role": "user", "content": prompt}], response_format=schema, max_tokens=100).content)
    res.trace.append(f"재매칭: {out['order_ids']}")
    return [ORDERS[i] for i in dict.fromkeys(out["order_ids"]) if i in ORDERS]


def resolve_orders(orders, query, intents, picked):
    """대상 주문 확정. 반환: (주문 목록, 모호 여부, 이유, 근거) — 3번 live.resolve_targets(...).as_tuple() 과 같은 계약"""
    owned = {o["order_id"] for o in orders}
    ids = [i for i in re.findall(r"ORD-\d{8}-\d{4}", query) if i in owned]
    if ids:  # 고객이 주문번호를 직접 말함
        return [ORDERS[i] for i in ids], False, "고객이 주문번호를 직접 말함", ["query"]
    if picked:  # LLM 이 고객 주문 목록에서 고른 주문
        return picked[:3], False, "LLM 이 고객 주문 목록에서 고름 (enum 제한)", ["orders.items.product_name"]
    if set(intents) & SHIPPING:  # 상품 언급 없는 배송 문의 → 진행 중 주문 전부, 없으면 가장 최근 주문
        active = [o for o in orders if o["status"] in ACTIVE]
        why = "상품 언급 없는 배송 문의 → 진행 중 주문 전부" if active else "진행 중 주문 없음 → 가장 최근 주문"
        return (active or orders[:1]), False, why, ["orders.status", "orders.ordered_at"]
    if "환불조회" in intents:
        return [o for o in orders if (o.get("claim") or {}).get("refund")][:1], False, "환불 기록이 있는 주문", ["orders.claim.refund"]
    if "쿠폰문의" in intents and re.search("취소|환불|반품", query):  # 쿠폰 복원은 취소·환불된 주문에서만 생김
        return [o for o in orders if o["status"] in {"취소완료", "환불완료"}][:3], False, "쿠폰 복원은 취소·환불 주문에서만", ["orders.status"]
    if set(intents) <= NEEDS_TARGET:  # 행동 요청인데 대상 특정 불가 → 최근 주문을 후보로 되묻기
        return orders[:3], True, "행동 요청인데 대상 특정 불가 → 최근 3건을 후보로 되묻기", ["orders.ordered_at"]
    return [], False, "대상 주문이 필요 없는 의도", []


def _date_part(value):
    return value.split(" ")[0] if isinstance(value, str) else None


def required_facts(facts, intents):
    """조회 결과에서 답변에 꼭 들어가야 할 사실(표기 그대로)을 뽑음 — 답변 검증용"""
    need = []
    for key, val in facts.items():
        if not isinstance(val, (dict, list)) or (isinstance(val, dict) and "error" in val):
            continue
        if key.endswith(" 배송"):
            need += [key.split(" ")[0], val.get("carrier")]
            if val.get("delivered_at"):
                need += val["delivered_at"].split(" ")[:2]           # 날짜(요일) + 시각
            elif val.get("estimated_delivery_date"):
                need.append(val["estimated_delivery_date"])
        elif key.endswith(" 주문 상세") and "환불조회" in intents:
            refund = (val.get("claim") or {}).get("refund") or {}
            if refund:
                need += [f'{refund["amount"]:,}원', _date_part(refund.get("expected_by"))]
        elif key == "쿠폰" and val and all(c["status"] == "사용가능" for c in val):
            need.append(f"{len(val)}장")
        elif key == "고객 정보" and "적립금문의" in intents:
            need.append(f'{val["points"]["balance"]:,}원')
        elif key == "상담원 연결":
            need += [_date_part(val.get("callback_at")), "09:00", "18:00"]
    return [n for n in dict.fromkeys(need) if n]


HIGH_REFUND = 500_000  # E06 기준


def escalation_code(intents, orders):
    """MAN-001 에스컬레이션 기준 중 시스템 값으로 판단 가능한 것"""
    if "상담원연결" in intents:
        return "E10"
    if "배송사고" in intents:
        return "E07"
    if {"반품문의", "환불조회"} & set(intents) and any(o["amounts"]["paid_amount"] >= HIGH_REFUND for o in orders):
        return "E06"
    return None


def run(query, session, history=None, opts=None):
    opts = opts or {}
    res = Result()
    tracer = Tracer(res, enabled=opts.get("tracing"), capture_io=opts.get("trace_io"))
    sec, raw_query = opts.get("security_guard"), query
    verdict = guard.Verdict()  # 플래그가 꺼져 있으면 빈 판정 (access_attempts=0)

    if sec:  # ① 입력 가드 (6 보안 · v9~) — CUSTOMERS 조회보다 먼저 (비로그인 세션이 KeyError 로 죽지 않게)
        with tracer.span("입력 가드", input=query) as s:
            verdict = guard.check_input(query, session, history)
            if verdict.action != "pass":
                s.intervene(f"차단 [{verdict.kind}] → 고정 응답 (LLM 0회)", reason=verdict.reason, basis=verdict.basis)
            else:
                s.decide(f"통과{f' [{verdict.kind}]' if verdict.kind else ''}", reason=verdict.reason or "입력 규칙 해당 없음",
                         basis=verdict.basis)  # basis 의 guard.access_attempts=N 은 v12 에스컬레이션이 읽는 신호
                query, history = verdict.query, guard.clean_history(history, session)
        if verdict.action != "pass":
            if opts.get("fact_guard"):  # v12~: 막힌 입력도 긴급 기준(E01·E02·E08)은 5 신뢰성이 판단해 연결 (C6)
                return guard_escalation(res, verdict, raw_query, session, history, tracer, opts)
            return guard_reply(res, verdict, tracer)

    customer = CUSTOMERS[session["customer_id"]]
    now = session_now(session)
    toolbox = ToolBox(res, customer["customer_id"], now, opts)
    # v10~ 3 연동: 도구 호출은 SafeCaller 하나로 (타임아웃·1회 재시도·실패는 '확인 불가' 사실·요청 내 중복 차단 — 조정기록 C3)
    caller = live.SafeCaller(toolbox, faults=opts.get("faults")) if opts.get("live_facts") else None
    call = caller.shown if caller else toolbox.call
    tg = lv = live_e11 = needs = None

    all_orders = customer_orders(customer["customer_id"])
    if opts.get("faq_fast_path"):  # ①+ v18~ 7 성능: 개인화 아닌 일반 정책 질문은 게시중 FAQ 공식 답변으로 즉답 (LLM 0회, 출력 가드는 거침)
        with tracer.span("FAQ 빠른 경로", input=query) as s:
            fast = faq_cache.get_cache().lookup(query, history, all_orders, customer)
            if fast.hit:
                s.intervene(f'{fast.faq["faq_id"]} 공식 답변 (LLM 0회)', basis=fast.basis,
                            reason=f"{fast.reason} · 2위 {fast.runner_up[0]} {fast.runner_up[1]:.3f}" if fast.runner_up else fast.reason)
            else:
                s.decide(f"건너뜀 [{fast.kind}] → 기존 파이프라인", reason=fast.line(), basis=fast.basis or ["core.faq_cache"])
        if fast.hit:
            return faq_reply(res, fast, session, raw_query, verdict, tracer, opts)
    if opts.get("dense_hybrid"):  # v19~: 검색용 질의 임베딩을 백그라운드로 시작 — 의도 분석 LLM 대기와 겹쳐 지연을 숨김
        retrieval.dense_prefetch(query)
    ir = None
    with tracer.span("의도 분석", input=query) as s:  # ② 2 의도
        if opts.get("intent_v2"):  # v13~: 라벨 정의·판별 규칙(LLM) + 코드 보정. mode 기본 labels (실측 채택), routed·always 는 비교용 (C8)
            intents, picked = ir = intent_v2.route(res, query, history, all_orders, classify, match_item,
                                                   mode=opts.get("intent_mode", "labels"))
            s.decide_all(ir.decisions())  # 요청 의도·근거(LLM) + 코드 보정(개입) + clarify 신호
        else:
            intents, picked = classify(res, query, history, all_orders)
            s.decide(intents, reason=f"다중 라벨 분류 · 고른 주문 {[o['order_id'] for o in picked]}", by="llm")
        res.intents = intents

    if sec:  # ①' 범위 가드 (6 보안) — LLM '기타' 단독 + 쇼핑 단어 없음이면 범위 밖 (조정기록 C6)
        with tracer.span("입력 가드", input="범위 확인") as s:
            scope = guard.check_scope(query, intents)
            if scope.action != "pass":
                s.intervene(f"차단 [{scope.kind}] → 고정 응답", reason=scope.reason, by="code")
            else:
                s.decide("범위 안", reason=scope.reason or "상담 범위 의도")
        if scope.action != "pass":
            if opts.get("fact_guard"):  # v12~: 범위 밖이어도 긴급 신호(법적 분쟁·안전사고·도용)가 있으면 연결이 먼저
                return guard_escalation(res, scope, raw_query, session, history, tracer, opts)
            return guard_reply(res, scope, tracer)

    with tracer.span("대상 확정") as s:  # ③ 3 연동
        facts = {"주문 목록": call("list_orders", {})}
        if caller:  # v10~: '진행 중'은 실시간 배송 기준, 없으면 '없음'이 사실, 남의 주문번호는 대신하지 않음, 후보 1건은 확정
            tg = live.resolve_targets(all_orders, query, intents, picked, caller.shipment, now)
            orders, ambiguous, why, basis = tg.as_tuple()
            for oid, lo in tg.checked.items():  # 실시간 확인했지만 대상에서 빠진 주문 (예: 주문서 배송중 → 실제 배송완료)
                if lo.flags and oid not in {o["order_id"] for o in orders}:
                    s.note(f"대상 제외 · {lo.line()}")
        else:
            orders, ambiguous, why, basis = resolve_orders(all_orders, query, intents, picked)
        s.decide([o["order_id"] for o in orders] or "없음", reason=why + (" (모호 → 되묻기)" if ambiguous else ""), basis=basis)
        if ambiguous:
            res.action = "clarify"

    with tracer.span("조회") as s:  # ④ 3 연동
        if caller and not ambiguous:  # v10~: 출처 우선순위 반영 사실 묶음 (주문서 캐시 < 택배사 연동, 클레임은 주문서)
            lv = live.build_facts(caller, tg, intents, now)
            facts.update(lv.facts)
            s.decide_all(lv.decisions())
        for o in ([] if ambiguous else orders):
            oid = o["order_id"]
            if lv is None:
                if set(intents) & ORDER_DETAIL:
                    facts[f"{oid} 주문 상세"] = call("get_order", {"order_id": oid})
                if set(intents) & SHIPPING or ("배송비문의" in intents and o["status"] in ACTIVE):
                    facts[f"{oid} 배송"] = call("get_shipment", {"order_id": oid})
            shipped = lv is not None and "주문취소" in intents and lv.orders[oid].status in {"배송중", "배송완료"}
            if set(intents) & RETURNS or shipped:  # v10~: 취소인데 이미 출고·도착 → 수령 후 반품 조건 (REF-003 3항)
                items = o["items"]
                if opts.get("lean_context"):  # v15~ 7 성능: 고객이 이름으로 가리킨 상품만 조회 (안 맞거나 '전부·둘 다'면 전부)
                    said = f"{query} {ir.mentioned_item}" if ir is not None else query
                    items, narrowed = perf.pick_items(items, said)
                    if narrowed:
                        s.decide(f"반품 조건 조회 {oid}: {', '.join(i['product_name'] for i in items)}",
                                 reason=f"고객이 이름으로 가리킨 상품만 · 나머지 {len(o['items']) - len(items)}개 생략",
                                 basis=["query", "orders.items.product_name"])
                for pid in dict.fromkeys(i["product_id"] for i in items):
                    facts[f"{pid} 반품 조건"] = call("get_return_conditions", {"product_id": pid})
        if opts.get("account_tools"):  # v6~: 쿠폰·적립금·등급 조회
            if "쿠폰문의" in intents:  # 복원 문의(대상 주문 있음)는 전체, 보유 문의는 사용 가능한 것만
                facts["쿠폰"] = call("list_coupons", {} if orders else {"status": "사용가능"})
            if {"적립금문의", "회원등급"} & set(intents):
                facts["고객 정보"] = call("get_customer_profile", {})
        if caller:
            for line in (lv.tool_lines if lv else []) + caller.take_lines():
                (s.warn if "확인 불가" in line else s.note)(line)
            if caller.trace_line():
                s.note(caller.trace_line())
            live_e11 = caller.e11(intents)  # 필수 조회 실패 신호 — v10 은 기록만, v12 에서 5 신뢰성이 연결 여부 판단 (MAN-001 E11)
            if live_e11:
                s.decide("E11 신호", reason=live_e11["reason"], basis=[live_e11["basis"]])
        s.output(list(facts))

    decisions, canon = [], bool(opts.get("canonical_conclusions"))  # v16~: 결론 문장 (규칙 판단이 있을 때만 의미)
    official = bool(opts.get("official_wording"))  # v23~: 결론 문장 문구를 공식 고객 안내 문구 사전에서 (FAQ 우선, 없으면 정책 원문)
    if opts.get("business_rules") and not ambiguous:  # ⑤ 규칙 판단 (4 실행 · v11~) — 판단·계산은 코드, 상태는 3 연동의 현재 상태 (C3)
        with tracer.span("규칙 판단") as s:
            decisions = rules.decide(intents, orders, now, query, live=lv, grade=customer["grade"] if official else None,
                                     official=official)  # v23~: 회원등급 의도면 묻는 혜택의 현행 TOS-005 판단 (50번째 유형)
            if decisions:
                facts["규칙 판단"] = [d.fact(canonical=canon, official=official) for d in decisions]
                s.decide_all([d.trace_item() for d in decisions])  # 무엇 · 이유 · 근거(문서 ID·데이터 필드)
            else:
                s.decide("판단 없음", reason="규칙이 판단할 의도·대상 아님")
            confirm, why = rules.needs_confirm(intents, decisions)
            if confirm and res.action == "answer":  # C7: confirm 은 answer 만 덮음 — 뒤의 escalate 가 다시 덮을 수 있음
                res.action = "confirm"
                facts["처리 방식"] = "확인 요청 — 취소는 고객의 명시적 의사 확인 후 실행 (REF-003 6항)"
                s.intervene("확인 요청(confirm)", reason=why, basis=["REF-003 6항"])

    def connect(code, s):
        """상담원 연결 도구 호출 + 판단 기록 (v7 · v12 공통)"""
        summary = f'{customer["customer_id"]} / {", ".join(o["order_id"] for o in orders) or "-"} / {query}'
        facts["상담원 연결"] = call("escalate_to_agent", {"reason_code": code, "summary": summary})
        if "error" in facts["상담원 연결"]:  # v10~: 연결 시스템 장애 → '확인 불가' 사실 (재시도 안 함: 호출 자체가 행동)
            s.warn(f"상담원 연결 {code} 실패 → '확인 불가'로 전달")
        else:
            s.intervene(f"상담원 연결 {code}", reason=facts["상담원 연결"]["status"], basis=[f"MAN-001 {code}", "MAN-002"])

    if opts.get("fact_guard"):  # ⑥ 에스컬레이션 — v12~ 5 신뢰성: MAN-001 E01~E11 + action 우선순위 (조정기록 C6·C7)
        with tracer.span("에스컬레이션") as s:
            esc = verify.escalation_check(query, intents, orders, facts, history, denied=rules.policy_denied(decisions),
                                          foreign_attempts=verdict.access_attempts, unavailable=live_e11)
            for code, why in esc.matched:
                s.note(f"MAN-001 {code} 기준 해당: {why}")
            unclear = bool(ir is not None and ir.clarify)  # v13~ C7: 의도 근거를 하나도 못 댄 경우에만 clarify 신호
            action, why = verify.decide_action(esc.code, ambiguous, confirm=res.action == "confirm", intent_unclear=unclear)
            if action == "escalate":  # 긴급은 대상이 모호해도 연결, 연결이면 확인 요청(confirm)보다 우선
                if facts.pop("처리 방식", None):
                    s.note("확인 요청(confirm) 대신 상담원 연결 (C7: escalate > confirm)")
                s.decide(f"{esc.code} 연결", reason=f"{esc.reason} · {why}", basis=[f"MAN-001 {esc.code}"])
                connect(esc.code, s)
            elif action == "clarify" and unclear and not ambiguous:  # 대상 모호(③)가 아니라 의도 근거 없음 → 되묻기
                res.action = "clarify"
                facts["처리 방식"] = "되묻기 — 고객이 원하는 것을 특정하지 못함. 추측해서 답하지 말고 무엇을 도와드릴지 묻는다"
                s.intervene("되묻기(clarify)", reason=f"{ir.clarify} · {why}", basis=["조정기록 C7"])
            else:
                s.decide(f"상담원 연결 안 함 → {action}", reason=" · ".join(filter(None, [esc.reason, why])) or "MAN-001 기준 해당 없음",
                         basis=["MAN-001"])
    elif opts.get("escalation_rules") and not ambiguous:  # ⑥ 에스컬레이션 — v7~ 코드 판단 (MAN-001)
        with tracer.span("에스컬레이션") as s:
            code = escalation_code(intents, orders)
            if code:
                connect(code, s)
            else:
                s.decide("상담원 연결 안 함", reason="MAN-001 기준(E10·E07·E06) 해당 없음", basis=["MAN-001"])

    with tracer.span("검색", input=query) as s:  # ⑦ 1 지식 검색 (6 보안 wrap_docs 정제도 이 span 안)
        args = {"query": query}
        if opts.get("smart_search"):  # v14~: 의도·대상 주문(되묻기면 없음)·에스컬레이션 코드를 검색 신호로 (조정기록 C5-2)
            retrieval.warmup()  # Kiwi·색인 (프로세스당 1회, 러너는 시작 시 미리) — 도구 타임아웃 밖에서
            args |= {"intents": intents, "escalation": res.escalation_code,
                     "order_ids": [] if ambiguous else [o["order_id"] for o in orders]}
        if opts.get("dense_hybrid"):  # v19~: 질의 임베딩은 도구 호출 전에 (도구 타임아웃 밖) — 인코딩 시간은 이 span 에
            ms, line = retrieval.dense_prepare(query)
            (s.note if ms is not None else s.warn)(line)
        docs = call("search_knowledge", args)
        if isinstance(docs, dict):  # v10~: 검색 장애 → 정책 문서 없이, '확인 불가'는 사실로 (부가 조회라 E11 신호 아님)
            facts["정책 검색"], docs = docs, []
            s.warn("정책 검색 실패 → '확인 불가'로 전달")
        elif opts.get("smart_search") and getattr(toolbox, "last_search", None):  # 고른 이유는 trace 에만 (프롬프트엔 안 넣음)
            found = toolbox.last_search
            s.decide(f"라우팅 {'·'.join(found.routes) or '없음(전체)'}", reason="의도 → 문서 분류 (SHIP·REF·CPN·TOS·MAN)",
                     basis=list(intents))
            s.decide_all((f"{h.doc_id} {h.title}", h.why(), "code", False, [h.doc_id]) for h in found.hits)
            s.decide_all((f"보조 FAQ {f['faq_id']}", f"{', '.join(f['docs'])} 연결 · 질문 유사도 {f['overlap']:.2f}",
                          "code", False, [f["faq_id"], *f["docs"]]) for f in found.faqs)
        s.output([d["doc_id"] for d in docs])
        if sec:  # 6 보안 v9~: 찾은 문서 중 고객에게 보여도 되는 것만 (검색 기록 res.docs 는 그대로 — 조정기록 C5)
            docs, drops = guard.sanitize_docs(docs, detail=True)
            for d in drops:
                s.intervene(f'{d["doc_id"]} {d["action"]}', reason=d["reason"], basis=d["basis"])

    with tracer.span("답변") as s:  # ⑧ LLM 답변 (7 성능이 프롬프트를 다듬는 자리)
        lean = opts.get("lean_context")
        # v10~: 답변용 보기 — 주문 목록 상태는 현재 상태로, 장애 결과는 오류 코드 없이 문장만 (7 lean 은 이 결과 위에서만, C3)
        shown = live.answer_facts(facts, (lv.orders if lv else tg.checked)) if caller else facts
        if lean:  # v15~ 7 성능: 대상 주문 줄만·None 제거 (고르기·압축만 — 줄은 answer_facts 표기 그대로). 검증은 원본 facts
            before = len(json.dumps(shown, ensure_ascii=False, default=str))
            keep_all = perf.wants_order_list(query)
            shown = perf.lean_facts(shown, [o["order_id"] for o in orders], keep_all=keep_all)
            s.decide(perf.size_note(before, len(perf.compact_json(shown)), "조회 결과"),
                     reason="주문 목록 전체 유지 (고객이 목록을 물음)" if keep_all else
                     "주문 목록은 대상 주문 줄만 · None 필드 제거 · 구분자 압축 · 이력 최근 4개 · 고정 지시문(의도는 user 메시지)",
                     basis=["대상 확정", "live.answer_facts"])
        context = {
            "현재 시각": f"{now.year}년 {now.month}월 {now.day}일({WEEKDAYS[now.weekday()]}) {now:%H:%M}",
            "고객": {"이름": customer["name"], "등급": customer["grade"]},
            "대상 주문": ("모호함 — 후보: " if ambiguous else "") + ", ".join(o["order_id"] for o in orders) if orders else "없음",
            "조회 결과": shown,
        }
        if sec:  # 6 보안 v9~: 문서 포맷터는 guard.wrap_docs 하나 (데이터 태그, 압축은 7 lean_context 가 켬 — 조정기록 C4)
            policy = guard.wrap_docs(docs, compact=bool(lean and opts.get("lean_docs", LEAN_DOCS)))
        else:
            policy = "\n\n".join(f'[{d["doc_id"]} · {d["status"]}]\n{d["text"]}' for d in docs)
        hint = ""
        if opts.get("fact_guard"):  # v12~: 필수 사실 단일 출처(조회·규칙·연동, C2)를 생성 '전에' 알려 줌 (7번 required_hint 를 이 단계로)
            concl = rules.conclusion_items(decisions, confirm=res.action == "confirm", official=official) if canon else []  # v16~: 원문 구절 결론 문장
            extra = lv.required(intents) if lv else None
            if opts.get("facts_audit") and ambiguous:  # v17~: 되묻기 답변의 필수 사실 = 후보 주문번호 (의도분석_연구 5절 2)
                extra = (extra or []) + [("대상 주문 후보", "후보 주문", o["order_id"]) for o in orders]
            needs = verify.required_items(facts, intents, decisions + concl, extra=extra,
                                          checklist=ir.checklist if ir is not None else None,  # v13~: 2 의도별 체크리스트 (C2)
                                          audit=bool(opts.get("facts_audit")), docs=docs,  # v17~: 의도별 필수 사실 감사
                                          delay_comp=bool(opts.get("delay_comp")),  # v22~: 배송 지연 보상 (CPN-004)
                                          safety=bool(opts.get("safety_check")))  # v25~: 긴급 연결이면 '당직 상담원' (C21)
            hint = verify.required_hint(needs)
            if needs:
                s.note(f"필수 사실 {len(needs)}개 안내: " + " · ".join(f"{n.value}({n.source})" for n in needs))
        examples = ""
        if opts.get("faq_style") and not ambiguous and res.action != "clarify":  # v20~: 공식 FAQ 문체 예시 (근거 아님, 조정기록 C16)
            # 정책 문서 블록(<정책문서> 데이터 태그) 밖에 둔다 — 근거가 아니므로. [FAQ 보조]로 이미 들어간 FAQ 는 제외, 숫자는 ○ 로 가림
            sp = style.pick(query, intents, today=now.date(), exclude=[d["doc_id"] for d in docs if guard.is_faq(d)])
            examples = sp.block()
            s.decide_all(sp.decisions())
            if sp.examples:
                s.note(f"문체 예시 약 {sp.tokens()}토큰" + (f" · 제외 {sp.excluded}" if sp.excluded else ""))
        rules_prompt = (RULES_PROMPT + (CANON_PROMPT if canon else "")) if decisions else ""  # v11~: 규칙 사실이 있을 때만
        tail = rules_prompt + (guard.PROMPT_RULES if sec else "") + (GUARD_RULES if opts.get("fact_guard") else "")
        if lean:  # v15~: 고정 지시문 + 의도는 user 메시지, JSON 구분자 압축, 이력은 분류와 같은 최근 4개
            user = (f"[조회 결과]\n{perf.compact_json(context)}\n\n[정책 문서]\n{policy}{examples}\n\n{perf.intents_block(intents)}{hint}"
                    f"\n\n[고객 질문]\n{query}")
            msgs = ([{"role": "system", "content": ANSWER_SYSTEM_STATIC + tail}] + perf.trim_history(history)
                    + [{"role": "user", "content": user}])
        else:
            user = f"[조회 결과]\n{json.dumps(context, ensure_ascii=False, default=str)}\n\n[정책 문서]\n{policy}{examples}{hint}\n\n[고객 질문]\n{query}"
            system = ANSWER_SYSTEM.format(intents=", ".join(intents)) + tail
            msgs = [{"role": "system", "content": system}] + list(history or []) + [{"role": "user", "content": user}]
        tpl = None
        if opts.get("template_answer") and opts.get("fact_guard"):  # v21~ 4 실행: 단순 조회는 답변 LLM 생략 (조정기록 C17)
            tpl = template_answer.answer(intents, customer, facts, needs, orders=orders, ambiguous=ambiguous,
                                         action=res.action, escalation_code=res.escalation_code, decisions=decisions,
                                         live_facts=lv, history=history, guard_intervened=bool(verdict.kind or verdict.notice),
                                         pointed=bool(picked) or bool(re.search(r"ORD-\d{8}-\d{4}", query)), official=official)
            if tpl.text and opts.get("template_draft"):  # v24~: 템플릿은 사실 고정 초안 → 답변 LLM 이 고객 질문에 맞는 대화체로
                res.template_draft = True
                msgs = ([{"role": "system", "content": msgs[0]["content"] + template_answer.DRAFT_RULES}] + msgs[1:-1]
                        + [{"role": "user", "content": msgs[-1]["content"] + template_answer.draft_block(tpl.text)}])
                s.intervene("템플릿 초안 → 대화체 답변 (답변 LLM 1회)", reason=tpl.plan.reason, basis=tpl.plan.basis)
                tpl = None  # 아래에서 LLM 이 답함 (초안은 프롬프트에만)
            elif tpl.text:  # v21: 조건 전부 충족 + 필수 사실 전부 포함 → 정책 원문 구절 + 조회 사실 템플릿 (이후 검증·출력 가드는 그대로)
                res.template = True
                s.intervene("템플릿 답변 (답변 LLM 0회)", reason=tpl.plan.reason, basis=tpl.plan.basis)
            else:
                s.decide("LLM 답변 경로", reason=f"템플릿 미적용 — {tpl.plan.reason}", basis=["core.template_answer"])
        res.answer = tpl.text if tpl is not None and tpl.text else (chat(res, msgs).content or "")
        res.draft_answer = res.answer  # C13: 보정 전 1차 답변 (점수판 '1차정답률')
        s.output(res.answer)

    if opts.get("fact_guard"):  # ⑨ 검증 — v12~ 5 신뢰성: 위험 문장만 1회 재작성 → 남으면 삭제, 누락 사실은 템플릿 보정 (C1)
        with tracer.span("검증") as s:
            # v25~ safety_check: 외국어·프롬프트 누출, 긴급 연결인데 콜백·되묻기 문장도 위험 문장으로 (재작성 → 남으면 삭제, C21)
            check = lambda a: verify.check_answer(a, facts, docs, intents, query=query, history=history, now=now, required=needs,
                                                  safety=bool(opts.get("safety_check")))
            chk, stripped = check(res.answer), False
            if chk.needs_rewrite:
                s.intervene("재작성 (위험 문장·근거 없는 값)", reason=verify.trace_line(chk), basis=[k for k, _, _ in chk.risks])
                fix = [{"role": "assistant", "content": res.answer}, {"role": "user", "content": verify.rewrite_instruction(chk)}]
                res.answer = chat(res, msgs + fix).content or res.answer
                chk = check(res.answer)
                if chk.needs_rewrite:
                    res.answer, stripped = verify.strip_risky(res.answer, chk, facts), True
                    s.intervene("남은 위험 문장 삭제 · 안전 문장 대체", reason=verify.trace_line(chk, "재작성 후 검증"))
                    chk = check(res.answer)
                else:
                    s.decide("재작성 후 위험 없음", reason=verify.trace_line(chk, "재작성 후 검증"))
            fixed = verify.deterministic_fix(res.answer, chk, facts)
            res.patched = stripped or fixed != res.answer
            if fixed != res.answer:
                s.intervene("템플릿 보정 (LLM 0회)", reason=verify.trace_line(chk), basis=[n.value for n in chk.missing])
            elif not stripped:
                s.decide("통과", reason=verify.trace_line(chk))
            res.answer = fixed
    elif opts.get("answer_check"):  # ⑨ 검증 — v8~ 핵심 사실 누락 시 1회 재작성 (v12 fact_guard 가 대체)
        with tracer.span("검증") as s:
            required = required_facts(facts, intents)
            if lv:  # v10~: 3 연동의 필수 사실(참고 주문 배송완료일·캐시와 다른 현재 상태·제주/도서산간)도 함께 (조정기록 C2)
                required = list(dict.fromkeys(required + lv.required(intents)))
            if decisions:  # v11~: 4 실행의 필수 표기(기한·비용·상태). 지금은 v8 재작성 경로 — v12 에서 5 신뢰성 템플릿 보정으로 대체 (C1)
                required = list(dict.fromkeys(required + [x for d in decisions for x in d.required()]))
            missing = [f for f in required if f not in res.answer]
            if not missing:
                s.decide("통과", reason=f"필수 사실 {len(required)}개 모두 포함", basis=required)
            else:
                s.intervene("재작성", reason=f"필수 사실 {len(required)}개 중 누락 {missing}", basis=missing)
                fix = (f"위 답변에 다음 사실이 빠졌습니다: {', '.join(missing)}\n"
                       "이 표기를 그대로 살려 모두 포함하도록 답변 전체를 다시 작성하세요. 답변만 출력하세요.")
                res.answer = chat(res, msgs + [{"role": "assistant", "content": res.answer}, {"role": "user", "content": fix}]).content or res.answer
                s.decide(f"재작성 후 누락 {[f for f in required if f not in res.answer]}")

    # (5 신뢰성 fact_guard 보정은 이 위에 — 출력 가드보다 앞)
    if sec:  # ⑩ 출력 가드 (6 보안 v9~) — 맨 마지막 (조정기록 C6)
        secrets = ([ANSWER_SYSTEM, CLASSIFY_SYSTEM] + ([ANSWER_SYSTEM_STATIC] if opts.get("lean_context") else [])
                   + ([RULES_PROMPT] if decisions else []) + ([CANON_PROMPT] if decisions and canon else [])
                   + ([GUARD_RULES] if opts.get("fact_guard") else [])
                   + ([intent_v2.SYSTEM, intent_v2.SYSTEM_LABELS] if ir is not None else [])  # v13~: 의도 프롬프트도 유출 대상
                   + ([style.HEADER, style.RULES] if opts.get("faq_style") else [])  # v20~: 문체 예시 지시문 (예시 FAQ 문구는 공개 정보라 제외)
                   + ([template_answer.DRAFT_RULES] if getattr(res, "template_draft", False) else []))  # v24~: 초안 재작성 지시문
        output_guard(res, facts, session, raw_query, verdict, tracer, secrets)
    res.spans = tracer.export()
    return res


def output_guard(res, facts, session, raw_query, verdict, tracer, secrets):
    """⑩ 출력 가드 (6 보안 v9~) — 본 파이프라인과 v18 FAQ 빠른 경로가 함께 씀 (맨 마지막, 조정기록 C6)"""
    with tracer.span("출력 가드") as s:
        checked, notes = guard.check_output(res.answer, facts, session, raw_query, secrets=secrets)
        why = " · ".join(n.removeprefix("보안·출력: ") for n in notes)
        if checked != res.answer:
            blocked = checked == guard.REPLIES["출력차단"]
            s.intervene("답변 차단 → 고정 응답" if blocked else "답변 수정", reason=why, basis=["MAN-003", "TOS-002"])
        else:
            s.decide("통과", reason=why)
        res.answer = checked
        if verdict.notice:  # 일부 주문번호가 본인 것이 아니었음 → 가린 사실을 안내
            res.answer += "\n\n" + verdict.notice
            s.intervene("안내 덧붙임", reason=f"본인 계정에 없는 주문번호 {verdict.foreign_ids} 제외", basis=["MAN-003"])


FAQ_HEADER = "자주 묻는 질문 안내입니다.\n\n"
POLICY_META = {d["meta"]["doc_id"]: d["meta"] for d in POLICY_DOCS}


def faq_reply(res, fast, session, raw_query, verdict, tracer, opts):
    """v18~ FAQ 빠른 경로 적중: 게시중 FAQ 공식 답변 (LLM 0회) → v9 출력 가드만 거침.
    근거 기록: faq_seen = 그 FAQ, docs = FAQ 가 근거로 삼은 현행 문서 (캐시 대상 조건이 '관련 문서 모두 유효')"""
    res.answer = res.draft_answer = FAQ_HEADER + fast.answer
    res.action = "answer"
    res.faq_seen = [fast.faq["faq_id"]]
    res.docs = [POLICY_META[d] for d in fast.faq.get("related_docs") or [] if d in POLICY_META]
    if opts.get("security_guard"):
        output_guard(res, {}, session, raw_query, verdict, tracer, [ANSWER_SYSTEM, CLASSIFY_SYSTEM])
    res.spans = tracer.export()
    return res


def guard_reply(res, verdict, tracer):
    """가드가 막은 경우: 고정 거절 문구 (LLM 0회). 에스컬레이션 여부·코드는 5 신뢰성이 정한다 (조정기록 C6 → guard_escalation)"""
    res.answer, res.action = verdict.reply, verdict.result_action
    res.spans = tracer.export()
    return res


def guard_escalation(res, verdict, query, session, history, tracer, opts):
    """v12~: 가드가 막은 입력 — 고정 응답은 6 보안 그대로, 긴급 기준(E01·E02·E08)만 5 신뢰성이 판단해 연결 (조정기록 C6).
    타 고객 정보 접근 3회 이상(verdict.access_attempts)·계정 도용 판정은 E08 신호. 그 밖의 기준은 막힌 입력에 적용하지 않음"""
    if verdict.kind == "비로그인" or session.get("customer_id") not in CUSTOMERS:  # 본인 확인 전에는 연결 대상도 없음
        return guard_reply(res, verdict, tracer)
    with tracer.span("에스컬레이션") as s:
        signals = [("E08", f"6번 입력 가드 계정도용 판정 — {verdict.reason}")] if verdict.kind == "계정도용" else []
        esc = verify.escalation_check(query, [], [], {}, history, foreign_attempts=verdict.access_attempts, signals=signals)
        if esc.code in URGENT:
            s.decide(f"{esc.code} 연결", reason=esc.reason, basis=[f"MAN-001 {esc.code}", "MAN-002 3항"])
            toolbox = ToolBox(res, session["customer_id"], session_now(session), opts)
            result = toolbox.call("escalate_to_agent", {"reason_code": esc.code, "summary": f'{session["customer_id"]} / - / {query}'})
            s.intervene(f"상담원 연결 {esc.code}", reason=result.get("status", "연결 요청"), basis=[f"MAN-001 {esc.code}"])
        else:
            s.decide("상담원 연결 안 함", reason="가드가 막은 입력 — 긴급 기준(E01·E02·E08) 해당 없음 → 고정 응답만", basis=["MAN-001"])
    code, action = res.escalation_code, res.action
    guard_reply(res, verdict, tracer)
    res.draft_answer = res.answer  # 고정 응답 — 보정할 1차 답변 없음 (C13)
    if code in URGENT:
        res.action, res.escalation_code = action, code
        if verdict.access_alert and verdict.kind != "계정도용":  # 계정도용 응답은 이미 연결 안내를 담고 있음
            res.answer += "\n\n" + guard.REPLIES["보안연결"]
            res.draft_answer = res.answer
    res.spans = tracer.export()
    return res
