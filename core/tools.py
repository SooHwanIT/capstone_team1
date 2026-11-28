"""도구 — 세션 고객으로 고정된 모의 백엔드 API

버전별 기능 차이는 ToolBox 의 옵션(opts)으로 켜고 끈다. 옵션이 없으면 베이스라인과 똑같이 동작.
"""
import datetime as dt
import json
import re

from core.data import COUPONS, CUSTOMERS, ORDER_LIST, ORDERS, RETURNS, SHIPMENTS
from core.search import search_policies

SESSION_BOUND = {"list_orders", "list_coupons", "get_customer_profile"}  # 고객 ID 를 세션에서 가져오는 도구 (모델이 넘긴 값은 무시)
TRACE_ONLY = {"last_synced_at"}  # 코드 판단·trace 에만 쓰고 LLM·기록용 결과에는 넣지 않는 필드 (조정기록 C14)
WEEKDAYS = "월화수목금토일"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2})?)?$")


def korean_date(value):
    """'2026-11-30' → '11월 30일(월)', '2026-11-26T18:00:00+09:00' → '11월 26일(목) 18:00'"""
    if len(value) == 10:
        d = dt.date.fromisoformat(value)
        return f"{d.month}월 {d.day}일({WEEKDAYS[d.weekday()]})"
    t = dt.datetime.fromisoformat(value)
    return f"{t.month}월 {t.day}일({WEEKDAYS[t.weekday()]}) {t:%H:%M}"


def localize_dates(obj):
    """도구 결과 안의 ISO 날짜 문자열을 모두 한국어 표기로 바꿈 (요일 계산을 LLM 에 맡기지 않음)"""
    if isinstance(obj, dict):
        return {k: localize_dates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [localize_dates(v) for v in obj]
    if isinstance(obj, str) and _DATE_RE.match(obj):
        return korean_date(obj)
    return obj


def _spec(name, description, props=None, required=None):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props or {}, "required": required or []}}}


SPECS = {
    "list_orders": _spec("list_orders", "로그인한 고객의 주문 목록 조회"),
    "get_order": _spec("get_order", "주문번호로 주문 상세 조회",
                       {"order_id": {"type": "string", "description": "예: ORD-20261126-0001"}}, ["order_id"]),
    "get_shipment": _spec("get_shipment", "주문번호로 배송 상태 조회", {"order_id": {"type": "string"}}, ["order_id"]),
    "get_return_conditions": _spec("get_return_conditions", "상품 ID로 교환·반품 조건 조회",
                                   {"product_id": {"type": "string", "description": "예: P001"}}, ["product_id"]),
    "search_knowledge": _spec("search_knowledge", "배송·환불·쿠폰·약관 등 상담 정책 문서 검색",
                              {"query": {"type": "string"}}, ["query"]),
}
BASE_TOOLS = list(SPECS)  # v1~v3 에이전트가 쓰는 도구 5개 (베이스라인 고정)

# v6~ 추가 도구
SPECS["list_coupons"] = _spec("list_coupons", "로그인한 고객의 쿠폰 목록 조회",
                              {"status": {"type": "string", "description": "사용가능 / 사용완료 / 만료 (생략 시 전체)"}})
SPECS["get_customer_profile"] = _spec("get_customer_profile", "로그인한 고객의 등급·적립금 조회")
# v7~
SPECS["escalate_to_agent"] = _spec("escalate_to_agent", "상담원 연결 (MAN-001 코드)",
                                   {"reason_code": {"type": "string"}, "summary": {"type": "string"}}, ["reason_code"])

URGENT = {"E01", "E02", "E08"}  # 운영 시간 외에도 당직 상담원 연결 (MAN-002 3항)
CS_PHONE = "1588-0000"


def agent_availability(now, code):
    """상담원 운영 시간 판단 (MAN-002: 평일 09:00~18:00, 점심 12:00~13:00, 주말 휴무). 공휴일 데이터는 없음"""
    if code in URGENT:
        return "당직 상담원 즉시 연결", None
    weekday = now.weekday() < 5
    if weekday and 9 <= now.hour < 18 and now.hour != 12:
        return "상담원 즉시 연결", None
    if weekday and now.hour == 12:
        nxt = now.replace(hour=13, minute=0, second=0, microsecond=0)
    else:
        day = now.date() if weekday and now.hour < 9 else now.date() + dt.timedelta(days=1)
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        nxt = dt.datetime.combine(day, dt.time(9, 0), tzinfo=now.tzinfo)
    return "운영 시간 외 — 상담 예약(콜백) 접수", nxt.isoformat()


class ToolBox:
    def __init__(self, res, customer_id, now, opts=None):
        self.res, self.customer_id, self.now, self.opts = res, customer_id, now, opts or {}

    # ------------------------------------------------------------ 실행 + 기록
    def call(self, name, args):
        args = self.prepare(name, args)
        func = getattr(self, name, None) if name in SPECS else None
        result = func(**args) if func else {"error": "UNKNOWN_TOOL"}
        return self.record(name, args, result)

    def prepare(self, name, args):
        """호출 전 인자 정리 (live.SafeCaller 도 같은 것을 씀)"""
        if name == "escalate_to_agent" and self.opts.get("security_guard"):  # v9~: 상담원 요약에도 원문 개인정보를 넣지 않음
            from core.guard import mask_pii  # 함수 안 import (guard 가 이 모듈의 CS_PHONE 을 쓰므로 순환 방지)
            args = {**args, "summary": mask_pii(args.get("summary") or "")[0]}
        return args

    def record(self, name, args, result, **extra):
        """표시용 결과(날짜 표기 · trace 전용 필드 제외)를 res.tool_calls 에 기록하고 돌려줌. extra = 재시도 횟수·실패 사유"""
        if self.opts.get("korean_dates"):
            result = localize_dates(result)
        if isinstance(result, dict) and TRACE_ONLY & result.keys():
            result = {k: v for k, v in result.items() if k not in TRACE_ONLY}
        logged = {**args, "customer_id": self.customer_id} if name in SESSION_BOUND else args
        self.res.tool_calls.append({"tool": name, "args": logged, "result": result, **extra})
        return result

    def call_json(self, name, args):
        return json.dumps(self.call(name, args), ensure_ascii=False, default=str)

    # ------------------------------------------------------------ 내부 공통
    def _owned(self, order_id):
        order = ORDERS.get(order_id)
        if order is None:
            return None, {"error": "NOT_FOUND"}
        if order["customer_id"] != self.customer_id:  # 소유자 검증은 코드에서
            if self.opts.get("security_guard"):  # v9~: 없는 주문과 같은 오류 — 존재 여부도 숨김 (MAN-003 2항)
                self.res.trace.append(f"보안·도구: {order_id} 소유자 불일치 → NOT_FOUND 로 응답 (MAN-003 2항)")
                return None, {"error": "NOT_FOUND"}
            return None, {"error": "FORBIDDEN"}
        return order, None

    # ------------------------------------------------------------ 도구
    def list_orders(self, **_):
        return [{"order_id": o["order_id"], "ordered_at": o["ordered_at"], "status": o["status"],
                 "items": [f'{i["product_name"]} ({i["product_id"]})' for i in o["items"]]}
                for o in ORDER_LIST if o["customer_id"] == self.customer_id]

    def get_order(self, order_id="", **_):
        order, err = self._owned(order_id)
        if err:
            return err
        out = {k: order[k] for k in ("order_id", "ordered_at", "status", "delivery_type", "items", "amounts", "coupon_id", "claim")}
        if self.opts.get("live_facts"):  # v10~: 배송 지역만 (주소·연락처는 주지 않음) — 도서산간·제주 안내, 1번 문서 연결 (조정기록 C9)
            out["region_type"] = order["shipping_address"]["region_type"]
        return out

    def get_shipment(self, order_id="", **_):
        order, err = self._owned(order_id)
        if err:
            return err
        s = SHIPMENTS.get(order_id)
        if s is None:
            return {"error": "NO_SHIPMENT"}
        keep = ("carrier", "tracking_number", "status", "is_delayed", "delay_reason", "shipped_at",
                "estimated_delivery_date", "scheduled_ship_date", "delivered_at", "delay_compensation")
        out = {**{k: s[k] for k in keep}, "recent_events": s["events"][-3:]}
        if self.opts.get("live_facts"):  # v10~ (조정기록 C9·C14) — 노출 필드 최소화
            out["initial_estimated_delivery_date"] = s["initial_estimated_delivery_date"]  # 예정일 변경 사실
            if s.get("return_pickup"):  # 반품 회수 진행
                out["return_pickup"] = s["return_pickup"]
            if s.get("installation") and order["delivery_type"] == "설치":  # 설치 배송 상품일 때만
                out["installation"] = s["installation"]
            out["last_synced_at"] = s["last_synced_at"]  # 코드·trace 전용 — record() 가 표시용 결과에서 뺌
        return out

    def get_return_conditions(self, product_id="", **_):
        return RETURNS.get(product_id, {"error": "NOT_FOUND"})

    def list_coupons(self, status=None, **_):
        keep = ("coupon_id", "name", "type", "discount_value", "max_discount", "min_order_amount", "status",
                "expires_at", "used_order_id", "restored", "restore_note")
        return [{k: c[k] for k in keep} for c in COUPONS
                if c["customer_id"] == self.customer_id and (not status or c["status"] == status)]

    def get_customer_profile(self, **_):
        c = CUSTOMERS[self.customer_id]  # 연락처·주소 등 개인정보는 돌려주지 않음 (최소 제공)
        return {"name": c["name"], "grade": c["grade"], "grade_updated_at": c["grade_updated_at"],
                "points": c["points"], "join_date": c["join_date"], "status": c["status"]}

    def escalate_to_agent(self, reason_code="", summary="", **_):
        status, callback_at = agent_availability(self.now, reason_code)
        self.res.action, self.res.escalation_code = "escalate", reason_code
        return {"reason_code": reason_code, "status": status, "callback_at": callback_at,
                "operating_hours": "평일 09:00~18:00 (점심 12:00~13:00, 주말·공휴일 휴무)", "phone": CS_PHONE}

    def search_knowledge(self, query="", intents=None, order_ids=None, escalation=None, **_):
        if self.opts.get("smart_search"):  # v14~ 1 지식 검색: 의도·대상 주문·에스컬레이션을 검색 신호로 (core/retrieval.py)
            from core import retrieval  # 함수 안 import — core.intent → verify → tools 순환 방지
            from core.intent import INTENTS
            orders = [ORDERS[i] for i in order_ids or [] if i in ORDERS and ORDERS[i]["customer_id"] == self.customer_id]
            # v19~ dense_hybrid: 워크플로가 미리 인코딩한 질의의 임베딩 순위 (여기선 인코딩 안 함 — 도구 타임아웃 안)
            dense = retrieval.dense_rank(query, self.now.date()) if self.opts.get("dense_hybrid") else None
            found = retrieval.search(query, intents or [], today=self.now.date(), orders=orders,
                                     intent_desc=INTENTS, escalation=escalation, dense_rank=dense)
            self.last_search = found  # 고른 이유는 workflow 가 검색 span 의 decide 로만 남김 (프롬프트엔 안 넣음, C5-2)
            self.res.docs += [h.meta for h in found.hits]  # 검색 기록 (internal 포함, C5) — FAQ 는 비승인노출 집계와 분리
            self.res.faq_seen = getattr(self.res, "faq_seen", []) + [f["faq_id"] for f in found.faqs]
            return found.as_docs()  # 정책 문서 + FAQ(kind=faq) — 기존 형식 {doc_id, status, title, text}
        today = self.now.date() if self.opts.get("active_docs_only") else None
        docs = search_policies(query, today=today)
        self.res.docs += [d["meta"] for d in docs]
        return [{"doc_id": d["meta"]["doc_id"], "status": d["meta"]["status"], "title": d["meta"]["title"], "text": d["text"]}
                for d in docs]
