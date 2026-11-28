"""의도 분석 v2 (플래그 intent_v2) — 기존 classify() 자리에 그대로 끼우는 구조화 의도 분석

    intents, picked = ir = route(res, query, history, orders, classify, match_item, mode=opts.get("intent_mode", "labels"))
    mode: labels(기본 — 라벨 정의·판별 규칙 + 코드 규칙, 비용 ≈ 기존) / routed(라우터 + 근거·요청/맥락) / always(라우터 끔)
    v13 공개셋 실측(C8): labels 정답 73%·의도 100%·지연 6.2s, routed 73%·90%·7.6s → labels 채택 (02_의도분석.md 통합 결과)
    verify.required_items(..., checklist=ir.checklist) → 필수 사실 단일 출처에 합침 (C2) · ir.clarify → action 'clarify' 신호, 근거 0개일 때만 (C7)

LLM 이 맡는 것 (호출 1회, 기존 classify 와 같은 횟수)
  - 의도 후보 + 의도마다 근거 문구 인용(evidence) + 요청/맥락 표시(kind) + 가리킨 상품·주문
코드가 맡는 것 (결정론 · 판단마다 trace 한 줄)
  - 근거 검증: 인용한 문구가 고객 발화에 실제로 있는가 → 확신도. 하나도 못 대면 '기타' + clarify 신호
  - 고정밀 표현 보정: 명시적 취소 요청은 강제 포함, '취소는 안 할게요' 같은 부정은 제외
  - 선후 관계 규칙: 끝난 취소·반품·교환의 '결과'(환불·쿠폰·적립금)를 물으면 앞 단계는 맥락
  - 불만(배송지연·배송사고)은 맥락으로 빼지 않음 (INTENTS 정의: 문의·불만)
  - 환불 요청 ↔ 환불 조회 구분: 환불조회 = 이미 진행 중이거나 끝난 환불 (INTENTS 정의)
  - 의도별 답변 체크리스트(커버리지 검증용)
라우터(needs_structured): 단순 조회 문장은 기존 classify 그대로 → 지연 절약. 측정·기각한 대안은 docs/improvement/02_의도분석.md
"""
import json
import re
from dataclasses import dataclass, field

from core import verify  # 필수 사실 표기·날짜 분리(split_when) 규칙은 verify 하나 (C2)
from core.llm import chat

# 라벨 이름은 systems/workflow.py INTENTS 와 같다 (다운스트림 분기가 이름으로 동작). 정의만 판별 기준을 더 분명히 함
INTENTS = {
    "배송조회": "특정 주문의 배송 상태·위치·도착 예정일 확인",
    "배송지연": "예정보다 늦어진 배송에 대한 문의·불만 (왜 안 와요, 늦게 왔어요)",
    "배송문의": "특정 주문이 아닌 배송 방식·마감 시간 등 일반 배송 정책 질문",
    "배송비문의": "배송비 금액, 무료배송 기준, 추가 배송비",
    "배송지변경": "배송 주소 변경·배송 보류",
    "배송사고": "분실·파손·오배송·배송완료인데 못 받음",
    "주문취소": "받기 전 주문을 없던 일로 하려는 요청 또는 취소 가능 여부. '안 받을래요', '보내지 마세요' 같은 간접 표현 포함",
    "반품문의": "받은 상품을 돌려보내고 환불받고 싶음 또는 반품 가능 여부. '환불받고 싶어요', '돈 돌려주세요'도 여기",
    "교환문의": "다른 사이즈·색상 등으로 교환 요청 또는 교환 진행 상황",
    "환불조회": "이미 접수·진행 중이거나 끝난 환불의 금액·입금 시점·차감 사유 확인",
    "쿠폰문의": "쿠폰 보유·사용·복원",
    "적립금문의": "적립금 잔액·소멸·사용",
    "회원등급": "회원 등급과 등급 혜택",
    "보상요구": "보상·위로금·쿠폰 지급 요구",
    "상담원연결": "사람 상담원 연결 요청",
    "기타": "쇼핑몰 상담 범위 밖의 질문",
}
REQUEST, CONTEXT = "요청", "맥락"

_LABELS = "\n".join(f"- {k}: {v}" for k, v in INTENTS.items())
_RULES_COMMON = """1. 고객이 원하는 행동(취소·반품·교환·주소 변경)이 드러나면, 문장에 '배송'이라는 단어가 있어도 그 행동 의도를 반드시 포함한다.
2. 질문이 여러 개면 의도를 모두 포함한다. 하나라도 빠뜨리면 안 된다."""
_RULE_REFUND = ("아직 시작하지 않은 환불을 원하면 받은 상품은 반품문의, 받기 전 주문은 주문취소다. "
                "환불조회는 이미 접수·진행 중이거나 끝난 환불의 금액·시점·사유를 물을 때만 고른다.")
_CONTEXT_DEF = ("고객이 지금 답이나 처리를 원하면 '요청', 이미 끝난 일을 배경으로 언급만 했으면 '맥락'이다 "
                "(예: '교환받은 옷을 이번엔 반품할래요' → 교환문의=맥락, 반품문의=요청). '~하면 ~되나요?' 같은 가정 질문은 '요청'이다.")
_TARGET = """대상 주문:
- mentioned_item: 고객이 가리키는 상품·주문 표현을 그대로 적는다 (예: '청바지', '방금 주문한 패딩', '취소한 주문'). 없으면 빈 문자열.
- order_ids: mentioned_item 에 해당하는 주문을 [고객 주문 목록]에서 모두 고른다. 상품 이름이 달라도 같은 물건이면 고른다. 상태를 말했으면 상태로 고른다 (예: 취소한 주문 = 취소완료 주문).
- mentioned_item 이 비어 있으면 order_ids 도 빈 배열로 둔다."""

# 의도마다 {근거, 의도, 종류}. 근거를 먼저 인용하게 해야 요청/맥락 판단이 맞음 (근거 없이 배열만 받으면 기존 수준 — 제안서 4절)
SYSTEM = (f"너는 이커머스 고객 문의의 의도를 분류한다. 해당하는 의도를 모두 고르고, 의도마다 근거와 종류를 적는다.\n\n의도 목록:\n{_LABELS}\n\n"
          f"규칙:\n{_RULES_COMMON}\n3. evidence: 그 의도를 고른 근거가 되는 고객 문구를 고치지 말고 짧게 그대로 인용한다.\n"
          f"4. kind: {_CONTEXT_DEF}\n5. {_RULE_REFUND}\n\n{_TARGET}")
# 대안 경로 mode="labels": 기존 classify 와 같은 출력 형식(라벨 배열) + 같은 라벨 정의·판별 규칙. 비용 ≈ 기존, 근거·요청/맥락 없음
SYSTEM_LABELS = (f"너는 이커머스 고객 문의의 의도를 분류한다. 해당하는 의도를 모두 고른다.\n\n의도 목록:\n{_LABELS}\n\n"
                 f"규칙:\n{_RULES_COMMON}\n3. 이미 끝난 일을 배경으로 언급만 한 것은 그 의도로 넣지 않는다 "
                 f"(예: '교환받은 옷을 이번엔 반품할래요' → 반품문의만). '~하면 ~되나요?' 같은 가정 질문은 넣는다.\n"
                 f"4. {_RULE_REFUND}\n\n{_TARGET}")
MODES = ("labels", "routed", "always")  # 라벨 정의 규칙만(기본, v13 실측 채택) / 라우터 + 구조화 / 라우터 끔(항상 구조화) — C8

# 라우터: 구조화 분석이 필요한 문장만 analyze 로 (나머지는 기존 classify). 놓쳐도 현재 동작과 같아 회귀 없음
ROUTE = [
    ("행동·환불 표현", re.compile(r"환불|취소|반품|교환|안\s*받|보내지|돌려|없던|철회|바꾸")),
    ("불만·보상 표현", re.compile(r"늦|보상|지연|안\s*(와|왔|오)")),
    ("질문 여러 개", re.compile(r"그리고|랑\s|이랑|하고\s|[?？].+[?？]")),
]

RECENT_ORDERS = 10   # 분류 프롬프트에 보여줄 최근 주문 수 (기존과 같음)
HISTORY_TURNS = 4    # 대화 이력 반영 턴 수 (기존과 같음)
ASSISTANT_CLIP = 150  # 이전 상담원 답변은 앞부분만 (의도 판단엔 '무엇을 물었나'면 충분 · 토큰 절약)
PRE_DELIVERY = {"결제완료", "상품준비중", "배송중"}  # 아직 받기 전 (환불 요청 → 주문취소 쪽)

# ---------------------------------------------------------------- 결정론 보조 (고정밀 표현만)
# 명시적 취소 요청·취소 가능 문의. '취소한/취소돼서' 같은 완료형은 일부러 넣지 않음
CANCEL_ASK = re.compile(r"취소\s*(해\s*(주|줘|달|줄|요)|하고\s*싶|할게|할래|하려|하겠|할\s*수|하면|가능|부탁|요청|신청|돼요|되나|될까|될\s*수|되죠|시켜)"
                        r"|안\s*받(을[래게]|고\s*싶)|보내지\s*(마|말)|발송\s*(하지\s*마|멈|중지)|배송\s*(멈춰|중지|막아)|없던\s*(걸로|일로)|주문\s*철회")
CANCEL_NEG = re.compile(r"취소\s*(는|은)?\s*(안\s*(하|할|해)|않|말고|하지\s*(마|말|않))|취소\s*없이")  # '취소 안 돼요?'는 가능 여부 질문이라 제외
ASK = {  # 그 행동을 지금 원하거나 가능 여부를 묻는 표현
    "주문취소": CANCEL_ASK,
    "반품문의": re.compile(r"반품\s*(하고\s*싶|할게|할래|하려|해\s*(주|줘|달)|하면|가능|돼요|되나|될까|될\s*수|신청할|접수할)"),
    "교환문의": re.compile(r"교환\s*(하고\s*싶|할게|할래|하려|해\s*(주|줘|달)|하면|가능|돼요|되나|될까|될\s*수|신청할|접수할)"),
}
DONE = {  # 이미 끝난 행동 (완료형)
    "주문취소": re.compile(r"취소\s*(한|했|된|됐|되었|완료|처리된|해서|돼서|되어서|하고\s*나서)"),
    "반품문의": re.compile(r"반품\s*(한|했|된|됐|되었|완료|해서|돼서|하고\s*나서|보낸|보냈|접수\s*(한|했|된)|신청\s*(한|했))"),
    "교환문의": re.compile(r"교환\s*(받은|받았|한|했|된|됐|되었|완료|해서|돼서)"),
}
# 앞 단계(키)가 끝났고 그 결과(값)를 묻는다면 앞 단계는 맥락 — 예: 취소 → 환불·쿠폰·적립금 복원
SUCCESSORS = {
    "주문취소": {"환불조회", "쿠폰문의", "적립금문의", "배송비문의"},
    "반품문의": {"환불조회", "쿠폰문의", "적립금문의", "배송비문의"},
    "교환문의": {"반품문의", "환불조회", "배송비문의"},
}
COMPLAINT = {  # 불만 의도와 그 표현 (맥락으로 빼지 않음)
    "배송지연": re.compile(r"늦|지연|안\s*(와|왔|오)"),
    "배송사고": re.compile(r"파손|분실|깨|못\s*받|없어|오배송|잘못\s*(왔|온)"),
}
REFUND_ASK = re.compile(r"환불\s*(해\s*(주|줘|달|요)|하고\s*싶|받고\s*싶|받을[래게]|받을\s*수|원해|요청|신청|부탁|해야|되나|돼요|될까|가능)|돈\s*(돌려|환불)")
REFUND_STATUS = re.compile(r"(환불|돈)[^.?!\n]{0,12}(언제|얼마|금액|입금|들어|왜|적어|적은|차감|됐|되었|완료|처리|진행|상태|내역|끝나|끝난|끝났)")

# ---------------------------------------------------------------- 답변 체크리스트 (의도 → 답변에 들어가야 할 항목)
# 5번 verify.required_items(..., checklist=) 입력 형식 {의도: [(항목, 경로 또는 None)]} (조정기록 C2 — 필수 사실 단일 출처 = verify)
# - 경로: 'shipment.*'·'order.*'·'return.*'·'profile.*' → verify 가 조회 결과에서 값을 풀어 표기로 바꿈. 'a|b' = 둘 중 하나면 충족
# - None: 설명형(정책 문서·절차) 또는 다른 출처가 값을 냄 — 판단(가능 여부·기한·비용)은 4번 규칙, 쿠폰·상담원 연결은 verify 자체 규칙
# - 'return.*' 원자료는 4번 판단이 있으면 verify 가 판단 값으로 대신함 (REF-018 · 하자 반품이면 반품비 0원 등)
COVERAGE = {
    "배송조회": [("배송 상태", "shipment.status"), ("택배사", "shipment.carrier"),
              ("도착 예정일 또는 도착 일시", "shipment.estimated_delivery_date|delivered_at")],
    "배송지연": [("배송 상태", "shipment.status"), ("도착 예정일 또는 도착 일시", "shipment.estimated_delivery_date|delivered_at"),
              ("지연 보상", "shipment.delay_compensation"), ("지연 사유", None)],
    "배송문의": [("배송 방식·마감 기준", None)],
    "배송비문의": [("이 주문의 배송비·추가 배송비", "order.amounts.shipping_fee|extra_shipping_fee"), ("무료배송 기준", None)],
    "배송지변경": [("변경 가능 여부(배송 상태 기준)", "order.status|shipment.status"), ("변경 방법", None)],
    "배송사고": [("접수·조사 절차", None), ("상담원 연결 방식", None)],
    "주문취소": [("현재 주문 상태", "order.status|shipment.status"), ("취소 가능 여부와 다음 절차", None)],
    "반품문의": [("반품 가능 여부", None), ("반품 기한", "return.simple_change_window_days|defect_window_days"),
              ("반품 배송비", "return.return_shipping_fee")],
    "교환문의": [("교환 가능 여부 또는 진행 상태", None), ("교환 배송비", "return.exchange_shipping_fee")],
    "환불조회": [("환불 금액", "order.claim.refund.amount"), ("환불 예정일", "order.claim.refund.expected_by"), ("차감 사유", None)],
    "쿠폰문의": [("쿠폰 이름·장수", None), ("만료일 또는 복원 여부", None)],
    "적립금문의": [("적립금 잔액", "profile.points.balance"), ("소멸 예정", "profile.points.expiring_soon")],
    "회원등급": [("현재 등급", "profile.grade"), ("등급 혜택", None)],
    "보상요구": [("지연 보상", "shipment.delay_compensation"), ("보상 기준", None)],
    "상담원연결": [("연결 방식(즉시 또는 콜백 일시)", None), ("운영 시간", None)],
    "기타": [("상담 가능 범위 안내", None)],
}


@dataclass
class Intent:
    name: str
    kind: str = REQUEST     # 요청 / 맥락
    evidence: str = ""      # 근거 고객 문구
    grounded: bool | None = False  # 근거 문구가 고객 발화에 실제로 있음 (None = 근거 없음, 기존 classify 결과)
    source: str = "llm"     # llm / keyword

    def label(self):
        return f"{self.name}({self.evidence!r})" if self.evidence else self.name


@dataclass
class IntentResult:
    intents: list[str]                 # 요청 의도 — 기존 classify 의 intents 자리 (조회·답변 대상)
    picked: list[dict]                 # LLM 이 고른 대상 주문 — 기존 classify 의 picked 자리
    context: list[str] = field(default_factory=list)      # 맥락으로만 언급된 의도 (대상 주문 찾기에만 참고)
    items: list[Intent] = field(default_factory=list)     # 요청 + 맥락 전체 상세
    mentioned_item: str = ""
    confidence: str = "high"           # high / low (요청 의도 중 근거 확인 안 된 것이 있으면 low)
    clarify: str | None = None         # 의도 근거를 하나도 못 댄 경우에만 설정 → action 'clarify' 신호 (C7)
    checklist: dict = field(default_factory=dict)         # 요청 의도 → [(항목, 경로 또는 None)] = verify checklist= 입력 (C2)
    notes: list[str] = field(default_factory=list)        # 코드가 고친 것과 이유
    raw: dict = field(default_factory=dict)               # LLM 원출력 (재현·분석용)

    def __iter__(self):  # intents, picked = analyze(...) 로 기존 classify 와 같은 자리에 끼우기 위함
        yield self.intents
        yield self.picked

    def trace_line(self):
        req = [i.label() for i in self.items if i.kind == REQUEST]
        ctx = [i.label() for i in self.items if i.kind == CONTEXT]
        line = f"의도v2 요청 {req}"
        line += f" · 맥락 {ctx}" if ctx else ""
        line += f" · 확신도 {self.confidence}" + (f" · 되묻기: {self.clarify}" if self.clarify else "")
        return line + (f" · 코드 보정: {'; '.join(self.notes)}" if self.notes else "")

    def required_items(self, facts):
        """이 체크리스트가 5번 verify 필수 사실에 '더한' 것 → [verify.Need] (다른 출처와 겹치는 표기는 verify 가 한 번만 셈).
        값 풀기·표기 규칙은 verify 하나 (C2) — workflow 는 verify.required_items(..., checklist=ir.checklist) 로 합침"""
        return [n for n in verify.required_items(facts, self.intents, checklist=self.checklist) if n.source == "체크리스트"]

    def decisions(self):
        """운영 영역 트레이스(span.decide / span.intervene)에 넘길 판단 목록: (무엇, 이유, 누가, 개입 여부)"""
        evid = ", ".join(f"{i.name}←{i.evidence!r}" for i in self.items if i.kind == REQUEST and i.evidence)
        why = f"요청 의도 (근거 {evid})" if evid else f"요청 의도 ({self.confidence})"
        why += (f" · 맥락 {self.context}" if self.context else "") + f" · 고른 주문 {[o['order_id'] for o in self.picked]}"
        out = [(self.intents, why, "llm", False)]
        out += [(note.split(":")[0], note.split(":", 1)[-1].strip(), "code", True) for note in self.notes]
        if self.clarify:
            out.append(("clarify", self.clarify, "code", True))
        return out


# ---------------------------------------------------------------- LLM 호출 (1회)
def needs_structured(query, history=None):
    """구조화 분석(근거·요청/맥락)이 필요한 문장인가 → (여부, 이유). 단순 조회는 기존 classify 로 (지연 절약)"""
    if history:
        return True, "이전 대화가 있음 (생략·지시어 해석 필요)"
    for why, pattern in ROUTE:
        m = pattern.search(query)
        if m:
            return True, f"{why} '{m.group(0).strip()}'"
    return False, "단순 조회 문장"


def route(res, query, history, orders, classify, rematch=None, mode="labels"):
    """workflow 연결용 한 줄. mode (C8 — opts["intent_mode"] 로 켬):
    - routed: 필요한 문장만 analyze, 나머지는 기존 classify(res, query, history, orders) 결과를 감쌈
    - always: 라우터 끔 — 모든 문장 analyze
    - labels: 라벨 정의·판별 규칙만 (기존과 같은 출력 형식 + 코드 규칙). 근거·요청/맥락·clarify 없음"""
    if mode not in MODES:
        raise ValueError(f"intent_mode 는 {MODES} 중 하나: {mode!r}")
    if mode == "labels":
        return analyze(res, query, history, orders, rematch, labels=True)
    use, why = (True, "라우터 꺼짐") if mode == "always" else needs_structured(query, history)
    if use:
        return analyze(res, query, history, orders, rematch)
    ir = from_classify(*classify(res, query, history, orders), why=why)
    res.trace.append(ir.trace_line())
    return ir


def from_classify(intents, picked, why=""):
    """라우터가 단순 문장으로 본 경우 기존 classify 결과를 같은 형식으로 감쌈 (근거 없음 → 확신도 '기존 분류')"""
    items = [Intent(n, REQUEST, "", None) for n in dict.fromkeys(intents)]
    return IntentResult(intents=[i.name for i in items], picked=list(picked), items=items, confidence="기존 분류",
                        checklist=checklist([i.name for i in items]), notes=[f"기존 분류 사용: {why}"] if why else [])


def labels_schema(order_ids):
    """mode='labels' — 기존 classify_schema 와 같은 구조 (라벨 배열)"""
    return {"type": "json_schema", "json_schema": {"name": "intents_labels", "strict": True, "schema": {
        "type": "object", "properties": {
            "mentioned_item": {"type": "string"},
            "intents": {"type": "array", "items": {"type": "string", "enum": list(INTENTS)}, "minItems": 1},
            "order_ids": {"type": "array", "items": {"type": "string", "enum": order_ids or ["NONE"]}}},
        "required": ["mentioned_item", "intents", "order_ids"], "additionalProperties": False}}}


def schema(order_ids):
    item = {"type": "object", "properties": {
        "evidence": {"type": "string"},  # 근거를 먼저 쓰게 해서 라벨이 문구에 묶이도록 함
        "intent": {"type": "string", "enum": list(INTENTS)},
        "kind": {"type": "string", "enum": [REQUEST, CONTEXT]}},
        "required": ["evidence", "intent", "kind"], "additionalProperties": False}
    return {"type": "json_schema", "json_schema": {"name": "intents_v2", "strict": True, "schema": {
        "type": "object", "properties": {
            "mentioned_item": {"type": "string"},
            "intents": {"type": "array", "items": item, "minItems": 1},
            "order_ids": {"type": "array", "items": {"type": "string", "enum": order_ids or ["NONE"]}}},
        "required": ["mentioned_item", "intents", "order_ids"], "additionalProperties": False}}}


def history_messages(history):
    """대화 이력 최근 턴. 고객 발화는 그대로, 상담원 답변은 앞부분만 (role/content 또는 role/text 형식 모두 받음)"""
    out = []
    for m in list(history or [])[-HISTORY_TURNS:]:
        text = m.get("content") or m.get("text") or ""
        if m.get("role") in ("assistant", "bot", "agent"):
            out.append({"role": "assistant", "content": text[:ASSISTANT_CLIP]})
        else:
            out.append({"role": "user", "content": text})
    return out


def order_listing(orders):
    return "\n".join(f'- {o["order_id"]} | {o["ordered_at"][:10]} | {o["status"]} | {", ".join(i["product_name"] for i in o["items"])}'
                     for o in orders) or "(주문 없음)"


def analyze(res, query, history, orders, rematch=None, labels=False):
    """의도 + 대상 주문 분석 (LLM 1회). orders 는 이 고객의 주문(최신순). rematch(res, item, recent, listing) 는 기존 match_item
    labels=True 면 라벨 배열만 받는 대안 경로 (출력 토큰 ≈ 기존 classify)"""
    recent = orders[:RECENT_ORDERS]
    listing = order_listing(recent)
    ids = [o["order_id"] for o in recent]
    msgs = ([{"role": "system", "content": (SYSTEM_LABELS if labels else SYSTEM) + f"\n\n[고객 주문 목록]\n{listing}"}]
            + history_messages(history) + [{"role": "user", "content": query}])
    fmt, limit = (labels_schema(ids), 200) if labels else (schema(ids), 300)
    out = json.loads(chat(res, msgs, response_format=fmt, max_tokens=limit).content)
    by_id = {o["order_id"]: o for o in recent}
    picked = [by_id[i] for i in dict.fromkeys(out["order_ids"]) if i in by_id]
    if out["mentioned_item"] and not picked and rematch:  # 기존과 같은 재매칭 경로
        picked = rematch(res, out["mentioned_item"], recent, listing)
    ir = interpret(out, query, user_texts(query, history), picked)
    res.trace.append(f"가리킨 대상: {out['mentioned_item']!r}")
    res.trace.append(ir.trace_line())
    return ir


def user_texts(query, history):
    return [query] + [m.get("content") or m.get("text") or "" for m in list(history or [])[-HISTORY_TURNS:]
                      if m.get("role") not in ("assistant", "bot", "agent")]


# ---------------------------------------------------------------- 코드 판단 (LLM 없이 재현 가능)
def _norm(text):
    return re.sub(r"[\s.,!?~·'\"()]", "", text or "")


def _bigrams(text):
    return {text[i:i + 2] for i in range(len(text) - 1)}


def grounded(evidence, texts):
    """인용 문구가 고객 발화에 있는가 — 그대로 있거나, 글자 2개 묶음의 70% 이상이 겹치면 인정 (사소한 조사 변형 허용)"""
    ev = _norm(evidence)
    joined = [_norm(t) for t in texts]
    if ev and ev in joined:  # 발화 전체를 인용 ('네', '그거요' 같은 짧은 답 포함)
        return True
    if len(ev) < 2:
        return False
    if any(ev in t for t in joined):
        return True
    grams = _bigrams(ev)
    return any(len(grams & _bigrams(t)) / len(grams) >= 0.7 for t in joined)


def interpret(out, query, texts, picked=(), use_rules=True, use_kind=True):
    """LLM 원출력 → IntentResult. use_rules/use_kind 는 ablation(규칙·요청/맥락 효과 측정)용 스위치"""
    items, notes = {}, []
    for it in out["intents"]:
        it = {"intent": it} if isinstance(it, str) else it  # labels 형식(라벨 배열)
        name, kind = it["intent"], (it.get("kind", REQUEST) if use_kind else REQUEST)
        if name in items and items[name].kind == REQUEST:  # 같은 의도가 두 번이면 '요청' 쪽을 남김
            continue
        ev = it.get("evidence")
        items[name] = Intent(name, kind, ev or "", None if ev is None else grounded(ev, texts))
    clarify = None
    if use_rules:
        _complaint_rule(items, query, notes)
        _cancel_rules(items, query, notes)
        _chain_rule(items, query, notes)
        _refund_rule(items, query, picked, notes)
    _restore_request(items, query, notes, smart=use_rules)
    req = [i for i in items.values() if i.kind == REQUEST]
    ungrounded = [i.name for i in req if i.grounded is False and i.source == "llm"]
    if use_rules and ungrounded and len(ungrounded) == len(req):  # 근거를 하나도 못 댄 라벨은 채택 안 함 → 기타 + clarify (C7)
        clarify = f"의도 근거 문구가 고객 발화에서 확인되지 않음: {ungrounded}"
        for i in req:
            del items[i.name]
        items["기타"] = Intent("기타", REQUEST, "", False, "keyword")
        notes.append(f"{ungrounded} 보류→기타: 근거 문구 없음")
        req = [items["기타"]]
    return IntentResult(
        intents=[i.name for i in req], picked=list(picked),
        context=[i.name for i in items.values() if i.kind == CONTEXT], items=list(items.values()),
        mentioned_item=out.get("mentioned_item", ""), clarify=clarify,
        confidence="low" if ungrounded else ("high" if all(i.grounded for i in req) else "근거 미수집"),
        checklist=checklist([i.name for i in req]), notes=notes, raw=out)


def _complaint_rule(items, query, notes):
    """불만(지연·사고)은 맥락이 아니다 — 늦게 온 일을 '이유'로 말해도 사과·지연 사유·보상 기준을 답해야 함
    (INTENTS 정의: 배송지연 = 늦어진 배송에 대한 문의·불만 '늦게 왔어요'). 이번 발화에 불만 표현이 있을 때만 되돌림"""
    for name in COMPLAINT:
        cur = items.get(name)
        if cur is None or cur.kind != CONTEXT or not COMPLAINT[name].search(cur.evidence or query):
            continue
        if cur.evidence and not grounded(cur.evidence, [query]):  # 이전 턴에서 이미 다룬 불만은 맥락 그대로
            continue
        cur.kind = REQUEST
        notes.append(f"{name} 맥락→요청: 이번 발화의 불만 표현 '{cur.evidence}'")


def _restore_request(items, query, notes, smart=True):
    """요청이 하나도 안 남으면 복원 (빈 결과 방지). 완료형으로 언급된 앞 단계(취소·반품·교환)는 맥락으로 둠"""
    if any(i.kind == REQUEST for i in items.values()):
        return
    keep_ctx = (lambda i: i.name in DONE and DONE[i.name].search(query)) if smart else (lambda i: True)
    back = [i for i in items.values() if not keep_ctx(i)] or list(items.values())[:1]
    for i in back:
        i.kind = REQUEST
    notes.append(f"{[i.name for i in back]} 요청으로 복원: 요청 의도가 하나도 남지 않음")


def _cancel_rules(items, query, notes):
    """명시적 취소 요청은 강제 포함, 부정 표현만 있으면 제외 (고정밀 표현만 사용)"""
    ask, neg = CANCEL_ASK.search(query), CANCEL_NEG.search(query)
    cur = items.get("주문취소")
    if ask and not neg:
        if cur is None:
            items["주문취소"] = Intent("주문취소", REQUEST, ask.group(0), True, "keyword")
            notes.append(f"주문취소 추가: 명시적 취소 표현 '{ask.group(0)}'")
        elif cur.kind == CONTEXT:
            cur.kind = REQUEST
            notes.append(f"주문취소 맥락→요청: 명시적 취소 표현 '{ask.group(0)}'")
    elif neg and not ask and cur is not None and cur.kind == REQUEST and len(items) > 1:
        del items["주문취소"]
        notes.append(f"주문취소 제외: 부정 표현 '{neg.group(0)}'")


def _chain_rule(items, query, notes):
    """끝난 행동(완료형)의 결과를 묻는 질문 → 앞 행동은 맥락. 예: '취소한 주문 쿠폰 돌려받나요' → 주문취소=맥락"""
    requested = {n for n, i in items.items() if i.kind == REQUEST}
    for pred, after in SUCCESSORS.items():
        if pred not in requested or not (after & requested):
            continue
        done, ask = DONE[pred].search(query), ASK[pred].search(query)
        if done and not ask:
            items[pred].kind = CONTEXT
            notes.append(f"{pred}→맥락: 완료형 '{done.group(0)}' + 결과 의도 {sorted(after & requested)}")


def _refund_rule(items, query, picked, notes):
    """'환불받고 싶어요'(아직 시작 안 한 환불)는 환불조회가 아님 — 환불조회 = 이미 진행 중이거나 끝난 환불 (INTENTS 정의)"""
    cur = items.get("환불조회")
    ask = REFUND_ASK.search(query)
    if cur is None or cur.kind != REQUEST or not ask or REFUND_STATUS.search(query):
        return
    if any((o.get("claim") or {}).get("refund") for o in picked):  # 대상 주문에 이미 환불 건이 있으면 조회일 수 있음
        return
    del items["환불조회"]
    reason = f"환불조회 제외: '{ask.group(0)}' 는 아직 시작 안 한 환불 요청 (진행·완료 표현 없음)"
    if not {"반품문의", "주문취소"} & {n for n, i in items.items() if i.kind == REQUEST}:
        before = picked and all(o["status"] in PRE_DELIVERY for o in picked)
        name = "주문취소" if before else "반품문의"
        items[name] = Intent(name, REQUEST, ask.group(0), True, "keyword")
        reason += f" → {name}" + (" (대상 주문이 받기 전 상태)" if before else "")
    notes.append(reason)


def checklist(intents):
    """요청 의도별 답변 필수 항목 {의도: [(항목, 경로 또는 None)]} — 5번 verify.required_items(..., checklist=) 입력 그대로 (C2)"""
    return {name: COVERAGE.get(name, []) for name in intents}
