"""비즈니스 규칙 — 정책 문서와 시스템 데이터로 취소·반품·교환·배송비·쿠폰 복원을 결정론적으로 판단

LLM 이 정책 문서를 읽고 '판단·계산'하던 일을 이 모듈이 맡는다.
- 판단마다 Decision(결론·이유·근거 문서 ID·데이터 필드·계산 값)을 돌려준다.
  → 답변 LLM 에는 '확정 사실'(fact())로, trace 에는 한 줄(line())로 남긴다.
- 정책이 모호하거나 데이터가 없으면 단정하지 않고 결론 '모호'를 돌려준다. 금액이면 '확정 금액은 회수·검수 후 안내'로 넘긴다 (에스컬레이션 아님).
- 상태를 바꾸는 실행(취소·환불 처리)은 하지 않는다. 취소처럼 실행 전 고객 의사 확인이 필요한 경우만 needs_confirm 으로 알려준다.
  action 최종 결정은 workflow (메인 C7: 긴급 escalate > clarify > 그 외 escalate > confirm > answer).
- 답변에 꼭 들어갈 값은 Decision.required() 로 내보내기만 한다. 합치기·누락 보정(템플릿 덧붙이기)은 5번 core/verify.py (메인 C1·C2).

규칙 값은 코드 상수로 두고, policy_drift() 가 승인 문서 본문과 어긋나지 않는지 검사한다 (정책 개정 시 테스트가 실패).
입력 데이터는 원본(ISO 날짜)을 쓴다. 3번 core/live.py 가 있으면 주문 상태는 live.effective(order), 배송은 live.shipments 가 우선 (메인 C3).
도구 결과(한국어 날짜로 바뀐 값)는 계산에 쓰지 않는다.
"""
import datetime as dt
import re
from dataclasses import dataclass, field

from core.data import COUPONS, POLICY_DOCS, PRODUCTS, RETURNS, SHIPMENTS
from core.search import is_active
from core.tools import korean_date

# ------------------------------------------------------------------ 정책 상수 (근거 문서)
CHANGE_DAYS = 7             # REF-001 1항  단순변심 반품: 수령일로부터 7일 이내
DEFECT_DAYS = 30            # REF-001 3항 · REF-005 1항  하자·오배송: 수령일로부터 30일 이내
ROUND_TRIP_FEE = 6_000      # REF-001 2항  단순변심 왕복 배송비 (= 상품별 조건의 기본 반품비)
ONE_WAY_FEE = 3_000         # REF-001 2항  반품 배송비(편도) = 면제됐던 초기 배송비
EXCHANGE_DAYS = 7           # REF-006 2항
EXCHANGE_FEE = 6_000        # REF-006 2항
EXCHANGE_LIMIT = 1          # REF-006 3항  주문당 1회
BASE_SHIPPING_FEE = 3_000   # SHIP-001 1항
FREE_SHIPPING_MIN = 30_000  # SHIP-001 2항  쿠폰·적립금 차감 후 실결제 상품금액, 주문 단위
DAWN_FEE, DAWN_FREE_MIN = 3_500, 40_000   # SHIP-006 4항
DAWN_CANCEL_HOURS, DAWN_CANCEL_CUTOFF = 1, 23  # SHIP-006 5항  결제 후 1시간 / 밤 11시 중 빠른 시점
REGION_FEE = {"제주": 3_000, "도서산간": 5_000}  # SHIP-005 1·2항 (무료배송이어도 별도)
REGION_EXTRA_DAYS = "1~2 영업일"                  # SHIP-005 4항
REFUND_PERIOD = {  # REF-004 2항 (환불 승인 시점 기준)
    "신용카드": "3~5 영업일", "체크카드": "3~5 영업일",
    "계좌이체": "1~2 영업일", "무통장입금": "1~2 영업일",
    "A페이": "1~3 영업일", "카카오페이": "1~3 영업일", "네이버페이": "1~3 영업일",
    "적립금": "즉시",
}
ADDRESS_CHANGEABLE = {"결제완료", "상품준비중"}   # SHIP-008 1항

DEFECT_WORDS = ("하자", "불량", "파손", "오배송")  # 클레임 사유 → 하자 계열 (REF-005)
DONE_LINE = {"취소완료", "환불완료"}
CLAIM_LINE = {"반품회수중", "검수중", "교환요청"}
SHIPPED = {"배송중", "배송완료", "구매확정"}
CLAIM_STATUS = {"반품요청", "부분반품요청", "교환요청"}

POSSIBLE, CONDITIONAL, IMPOSSIBLE, AMBIGUOUS, INFO = "가능", "조건부 가능", "불가", "모호", "안내"
PENDING_AMOUNT = "회수·검수 후 안내"  # 정책에 계산 규칙이 없는 금액의 고객 안내
_DOC_ID = re.compile(r"[A-Z]{2,5}-\d")


@dataclass
class Decision:
    topic: str          # 취소 / 반품 / 교환 / 반품 환불액 / 배송비 / 쿠폰 복원 / 배송지 변경 / 환불 진행 / 반품 정책
    target: str         # 'ORD-... P016 에어라이트 러닝화' 같은 대상 표기
    verdict: str        # 가능 / 조건부 가능 / 불가 / 모호 / 안내
    reason: str         # 왜 (사람이 읽는 한 문장)
    refs: list          # 근거 문서 ID + 데이터 필드
    values: dict = field(default_factory=dict)  # 고객 안내용 표기 그대로 ('12월 1일(화)', '6,000원')
    keys: list = field(default_factory=list)    # 답변에 반드시 들어가야 할 값 이름 (답변 검증·trace 용)
    raw: dict = field(default_factory=dict)     # 다른 모듈이 쓸 원시 값 (금액 int, 날짜 등)
    canon: tuple = ()                           # 결론 문장 템플릿 키 (CANON · v16 canonical_conclusions)

    def __post_init__(self):
        self.refs = list(dict.fromkeys(r for r in self.refs if r))

    def fact(self, canonical=False, official=False):
        """답변 LLM 에 넘길 확정 사실. canonical=True(v16)면 근거 문서 원문 구절로 고정한 '결론 문장'도 넣음.
        official=True(v23)면 결론 문장을 공식 고객 안내 문구 사전(core.official_wording — FAQ 우선, 없으면 정책 원문)에서"""
        d = {"판단": self.topic, "대상": self.target, "결론": self.verdict, "이유": self.reason, "근거": self.refs}
        if self.values:
            d["값"] = self.values
        if canonical and self.canon:
            d["결론 문장"] = [s for _, s, _ in self.conclusions(official)]
        return d

    def conclusions(self, official=False):
        """결론 문장 → [(템플릿 키, 문장, 허용 표기)] (v16). 문장 = 근거 문서 원문 구절 + 이 판단의 값.
        official=True(v23): 같은 조립 규칙에 구절만 공식 문구 사전에서 (official_wording 이 rules 를 불러서 여기서 늦게 import)"""
        if official:
            from core import official_wording
            return official_wording.conclusions(self)
        return [conclusion(k, self.verdict, self.values) for k in self.canon if k in CANON]

    def line(self):
        """trace 한 줄"""
        vals = " · ".join(f"{k} {self.values[k]}" for k in self.keys if k in self.values)
        return f"{self.head} — {self.reason} ({' · '.join(self.refs)})" + (f" · {vals}" if vals else "")

    @property
    def head(self):
        return f"{self.topic} {self.verdict}: {self.target}"

    def required(self):
        """답변에 그대로 나와야 할 표기 — keys 순서로 values 를 고른 목록 (메인 C2).
        5번 verify.required_items(facts, intents, decisions) 가 keys 와 짝지어 Need(키·이름·표기, source='규칙')로 만들고,
        누락이면 verify.patch_missing 이 템플릿 문장으로 덧붙인다 (C1, LLM 0회). 이 모듈은 내보내기만 한다"""
        return [self.values[k] for k in self.keys if k in self.values]

    def trace_item(self):
        """core.trace Span.decide_all 형식 (무엇, 이유, 누가, 개입 여부, 근거)"""
        vals = " · ".join(f"{k} {self.values[k]}" for k in self.keys if k in self.values)
        return (f"{self.topic} {self.verdict}: {self.target}" + (f" · {vals}" if vals else ""), self.reason, "code", False, self.refs)


def policy_denied(decisions):
    """정책상 불가 판정이 있는가 — 5번 escalation_check(denied=...) 의 E05(예외 처리 요구) 판단 입력"""
    return any(d.verdict == IMPOSSIBLE for d in decisions)


def denied_reasons(decisions):
    """정책상 불가 사유 (E05 trace·상담 요약용) → ['반품 불가: … — 이유 (근거)']"""
    out = []
    for d in decisions:
        if d.verdict == IMPOSSIBLE:
            docs = " · ".join(r for r in d.refs if _DOC_ID.match(r))
            out.append(f"{d.head} — {d.reason} ({docs})")
    return out


# ------------------------------------------------------------------ 결론 문장 (v16 canonical_conclusions)
# 판단의 결론을 근거 문서 원문 구절로 고정한 문장. 키 → (원문 구절들, 핵심 표기들, 결론별 템플릿)
# - 구절·핵심 표기 = (문서 ID, approved 문서 본문(** · ` 제거)의 부분 문자열) — tests 가 원문 포함 여부를 검사한다
# - 템플릿: <p1>·<p2> = 구절, <이름> = 판단 값(Decision.values). 값이 비면 구절만으로 문장을 만든다
# - 핵심 표기: 답변이 이 원문 표기를 그대로 쓰면 결론을 말한 것으로 본다 (verify Need.alts)
# 같은 규칙으로 모든 판단 유형(취소·반품·교환·배송비·쿠폰 복원·배송지 변경·환불 진행·반품 정책)에 적용한다.
# 원문 구절이 없는 판단(이미 취소된 주문·진행 중 클레임·모호)은 결론 문장을 만들지 않는다.
CANON_EXCEPTIONS = {"확인 요청"}  # action(confirm) 자체를 표현하는 질문 — 질문 부분은 원문 근거가 없음 (REF-003 6항 표현만 따름)
_ANY = "*"
_REF018 = ("REF-018", "카테고리 정책보다 상품별 조건이 우선합니다")
CANON = {
    # 취소 (REF-003 · SHIP-006)
    "취소·출고후": ((("REF-003", "상태에서는 취소할 수 없으며, 상품 수령 후 반품 절차"),), (("REF-003", "취소할 수 없"),),
                {_ANY: "<주문 상태> <p1>를 따라야 합니다."}),
    "취소·주문제작": ((("REF-003", "주문제작 상품은 제작 착수 후 취소할 수 없습니다"),), (("REF-003", "제작 착수 후 취소할 수 없"),),
                {_ANY: "<p1> (현재 <주문 상태>)."}),
    "취소·새벽": ((("SHIP-006", "새벽배송 주문은 결제 후 1시간 이내 또는 밤 11시 이전 중 빠른 시점까지만 취소할 수 있습니다"),),
               (("SHIP-006", "까지만 취소할 수 있습니다"),), {_ANY: "<p1> (취소 기한 <취소 기한>)."}),
    "취소·결제완료": ((("REF-003", "즉시 취소되며 전액 환불됩니다"),), (("REF-003", "즉시 취소되며 전액 환불"),),
                {_ANY: "주문 상태가 결제완료라 <p1> (환불 예정 금액 <환불 예정 금액>)."}),
    "취소·상품준비중": ((("REF-003", "취소 요청이 접수되며, 판매자 확인 후(최대 1 영업일) 취소됩니다. 이미 출고된 경우 취소가 거절될 수 있습니다"),),
                 (("REF-003", "판매자 확인 후"),), {_ANY: "주문 상태가 상품준비중이라 <p1>."}),
    "확인 요청": ((("REF-003", "명시적 의사 확인 후 실행"),), ((None, "까요?"),),
              {_ANY: "주문 취소는 고객님의 <p1>합니다. <대상> 주문 취소를 실행할까요?"}),
    # 반품 — 단순변심 불가 (상품 데이터 → REF-010·015·016)
    "반품·신선": ((("REF-010", "신선식품(채소·과일·정육·수산·유제품 등)은 단순변심 반품이 불가합니다"),),
               (("REF-010", "단순변심 반품이 불가"),), {_ANY: "<p1>."}),
    "반품·냉동": ((("REF-010", "냉동식품은 단순변심 반품 불가합니다"),), (("REF-010", "단순변심 반품 불가"),), {_ANY: "<p1>."}),
    "반품·임박": ((("REF-010", "유통기한 임박 상품(할인 표시)은 단순변심 반품 불가합니다"),), (("REF-010", "단순변심 반품 불가"),),
               {_ANY: "<p1>."}),
    "반품·FinalSale": ((("REF-016", "Final Sale 로 표시된 상품은 단순변심 반품·교환이 불가합니다"),),
                     (("REF-016", "단순변심 반품·교환이 불가"),), {_ANY: "<p1>."}),
    "반품·주문제작": ((("REF-015", "주문제작 상품은 단순변심 취소·반품이 불가합니다"),), (("REF-015", "단순변심 취소·반품이 불가"),),
                {_ANY: "<p1>."}),
    # 반품 — 설치·개봉 (카테고리 → REF-009·011·012·013·014)
    "반품·설치가전": ((("REF-011", "설치배송 가전은 설치 완료 후 단순변심 반품 불가"),), (("REF-011", "설치 완료 후 단순변심 반품 불가"),),
                {_ANY: "<p1>합니다."}),
    "반품·조립가구": ((("REF-012", "조립·설치 완료 후 단순변심 반품 불가합니다"),), (("REF-012", "설치 완료 후 단순변심 반품 불가"),),
                {_ANY: "<p1>."}),
    "반품·개봉가전": ((("REF-011", "제품 포장(박스 실링) 개봉 시 단순변심 반품 불가합니다"),), (("REF-011", "개봉 시 단순변심 반품 불가"),),
                {_ANY: "<p1>."}),
    "반품·개봉뷰티": ((("REF-009", "포장(실링·비닐) 개봉 또는 사용 시 단순변심 반품 불가합니다"),), (("REF-009", "단순변심 반품 불가"),),
                {_ANY: "<p1>."}),
    "반품·개봉도서": ((("REF-013", "비닐 포장된 도서·음반은 개봉 시 반품 불가합니다"),), (("REF-013", "개봉 시 반품 불가"),),
                {_ANY: "<p1>."}),
    "반품·개봉위생": ((("REF-014", "포장 개봉 시 단순변심 반품 불가합니다"),), (("REF-014", "개봉 시 단순변심 반품 불가"),),
                {_ANY: "<p1>."}),
    # 반품 — 기한 (REF-001 1·3항 · REF-018 · REF-010 2항)
    "반품·기한": ((("REF-001", "단순변심 반품은 상품 수령일로부터 7일 이내 신청할 수 있습니다"),), (("REF-001", "7일 이내"),),
               {POSSIBLE: "<p1> (수령일 <수령일> · 반품 기한 <반품 기한>).",
                IMPOSSIBLE: "<p1> (수령일 <수령일> · 반품 기한 <반품 기한> 경과).", CONDITIONAL: "<p1> (아직 수령 전)."}),
    "반품·상품별": ((_REF018,), (("REF-018", "상품별 조건"),),
                {POSSIBLE: "<p1>: <상품별 조건(REF-018)> (반품 기한 <반품 기한>).",
                 IMPOSSIBLE: "<p1>: <상품별 조건(REF-018)> (반품 기한 <반품 기한> 경과).",
                 CONDITIONAL: "<p1>: <상품별 조건(REF-018)> (아직 수령 전)."}),
    "반품·하자": ((("REF-001", "상품 하자·오배송은 수령일로부터 30일 이내 신청할 수 있으며, 배송비는 회사가 부담합니다"),),
               (("REF-001", "30일 이내"),),
               {POSSIBLE: "<p1> (하자 접수 기한 <하자 접수 기한>).", IMPOSSIBLE: "<p1> (하자 접수 기한 <하자 접수 기한> 경과).",
                CONDITIONAL: "<p1>."}),
    "반품·신선하자": ((("REF-010", "신선식품 품질 이상은 수령 후 24시간 이내 사진과 함께 접수해야 합니다"),), (("REF-010", "24시간 이내"),),
                {POSSIBLE: "<p1> (접수 기한 <하자 접수 기한>).", IMPOSSIBLE: "<p1> (접수 기한 <하자 접수 기한> 경과).",
                 CONDITIONAL: "<p1>."}),
    "반품·정책": ((("REF-001", "단순변심 반품은 상품 수령일로부터 7일 이내 신청할 수 있습니다"),
                ("REF-001", "단순변심 반품 시 왕복 배송비 6,000원(초기 배송비 3,000원 + 반품 배송비 3,000원)은 고객 부담입니다")),
               (("REF-001", "6,000원"),), {_ANY: "<p1>. <p2>."}),
    # 교환 (REF-006 · REF-016 · REF-018 · REF-005)
    "교환·1회": ((("REF-006", "교환은 주문당 1회로 제한됩니다"),), (("REF-006", "주문당 1회"),),
              {_ANY: "<p1> (이미 접수된 교환: <기존 교환 상태>)."}),
    "교환·FinalSale": ((("REF-016", "Final Sale 로 표시된 상품은 단순변심 반품·교환이 불가합니다"),),
                     (("REF-016", "단순변심 반품·교환이 불가"),), {_ANY: "<p1>."}),
    "교환·옵션만": ((("REF-006", "교환은 동일 상품의 옵션(사이즈·색상) 변경만 가능합니다"),), (("REF-006", "옵션(사이즈·색상) 변경만"),),
               {_ANY: "<p1>."}),
    "교환·다른상품": ((("REF-006", "다른 상품으로의 교환은 반품 후 재주문해야 합니다"),), (("REF-006", "반품 후 재주문"),), {_ANY: "<p1>."}),
    "교환·품절": ((("REF-006", "교환하려는 옵션이 품절인 경우 반품·환불로 처리됩니다"),), (("REF-006", "반품·환불로 처리"),), {_ANY: "<p1>."}),
    "교환·기한": ((("REF-006", "단순변심 교환은 수령 후 7일 이내, 왕복 배송비 6,000원 고객 부담입니다"),), (("REF-006", "7일 이내"),),
               {POSSIBLE: "<p1> (교환 기한 <교환 기한>).", IMPOSSIBLE: "<p1> (교환 기한 <교환 기한> 경과).",
                CONDITIONAL: "<p1> (아직 수령 전)."}),
    "교환·상품별": ((_REF018,), (("REF-018", "상품별 조건"),),
                {POSSIBLE: "<p1>: <상품별 조건(REF-018)> (교환 기한 <교환 기한>).",
                 IMPOSSIBLE: "<p1>: <상품별 조건(REF-018)> (교환 기한 <교환 기한> 경과).",
                 CONDITIONAL: "<p1>: <상품별 조건(REF-018)> (아직 수령 전)."}),
    "교환·하자": ((("REF-005", "수령일로부터 30일 이내 반품·교환 신청이 가능합니다"),), (("REF-005", "30일 이내"),),
               {POSSIBLE: "상품 하자·오배송은 <p1> (교환 기한 <교환 기한>).",
                IMPOSSIBLE: "상품 하자·오배송은 <p1> (교환 기한 <교환 기한> 경과).", CONDITIONAL: "상품 하자·오배송은 <p1>."}),
    # 배송비 (SHIP-001 · SHIP-005 · SHIP-006 · SHIP-007)
    "배송비·기준": ((("SHIP-001", "기본 배송비는 3,000원입니다"), ("SHIP-001", "30,000원 이상 주문 시 무료배송입니다")),
                (("SHIP-001", "30,000원 이상"),), {_ANY: "<p1>. 결제금액(쿠폰·적립금 차감 후) <p2>."}),
    "배송비·기본": ((("SHIP-001", "기본 배송비는 3,000원입니다"), ("SHIP-001", "30,000원 이상 주문 시 무료배송입니다")),
                (("SHIP-001", "3,000원"),), {_ANY: "<p1> (결제 상품금액 <결제 상품금액> · <p2>)."}),
    "배송비·무료": ((("SHIP-001", "30,000원 이상 주문 시 무료배송입니다"),), (("SHIP-001", "무료배송"),),
                {_ANY: "결제 상품금액 <결제 상품금액> — <p1>."}),
    "배송비·지역": ((("SHIP-005", "추가 배송비는 무료배송 조건을 충족해도 별도 부과됩니다"),
                 ("SHIP-005", "배송 소요 기간이 1~2 영업일 추가될 수 있습니다")), (("SHIP-005", "별도 부과"),),
                {_ANY: "<배송 지역> 지역 추가 배송비 <지역 추가 배송비>: <p1>. <배송 지역> 지역은 <p2>."}),
    "배송비·새벽": ((("SHIP-006", "새벽배송 배송비: 40,000원 이상 무료, 미만 시 3,500원"),), (("SHIP-006", "40,000원 이상 무료"),),
                {_ANY: "<p1> (이 주문 <기본 배송비>)."}),
    "배송비·설치": ((("SHIP-007", "설치배송 상품은 배송비가 상품가에 포함되어 있습니다"),), (("SHIP-007", "상품가에 포함"),),
                {_ANY: "<p1>."}),
    # 배송지 변경 (SHIP-008 · TOS-002)
    "배송지·가능": ((("SHIP-008", "배송지 변경은 주문 상태가 결제완료 또는 상품준비중 일 때만 가능합니다"),
                 ("TOS-002", "개인정보(연락처·주소·비밀번호) 변경은 본인 인증 후 마이페이지에서만 가능하며, 상담 채널에서 대리 변경하지 않습니다")),
                (("TOS-002", "마이페이지"),), {_ANY: "<p1> (현재 <주문 상태>). <p2>."}),
    "배송지·배송중": ((("SHIP-008", "배송중 상태부터는 배송지 변경이 불가하며, 택배사에 직접 요청해야 합니다"),),
                (("SHIP-008", "택배사에 직접 요청"),), {_ANY: "<p1>."}),
    # 쿠폰 복원 (REF-017 · CPN-010)
    "쿠폰·복원": ((("CPN-010", "전체 취소·반품 시 사용 쿠폰은 유효기간 내인 경우에만 복원됩니다"),
                ("CPN-010", "복원된 쿠폰의 유효기간은 연장되지 않습니다")), (("CPN-010", "복원"),),
               {_ANY: "<p1> (<쿠폰> · 유효기간 <유효기간>). <p2>."}),
    "쿠폰·만료": ((("REF-017", "전체 취소·반품 시 사용한 쿠폰은 유효기간이 남아 있으면 복원되고, 유효기간이 지났으면 복원되지 않습니다"),),
               (("REF-017", "복원되지 않"),), {_ANY: "<p1> (<쿠폰> · 유효기간 <유효기간> · 쿠폰 상태 <쿠폰 상태>)."}),
    "쿠폰·부분": ((("REF-017", "부분 취소·반품 시 쿠폰은 복원되지 않으며, 쿠폰 할인액은 상품 금액 비율로 안분하여 환불금액에서 차감합니다"),),
               (("REF-017", "복원되지 않"),), {_ANY: "<p1> (<쿠폰>)."}),
    "쿠폰·무료배송": ((("CPN-010", "무료배송 쿠폰은 전체 취소 시에만 복원됩니다"),), (("CPN-010", "전체 취소 시에만 복원"),),
                {_ANY: "<p1> (<쿠폰>)."}),
    # 환불 진행 (REF-004 · REF-017)
    "환불·검수": ((("REF-004", "환불은 반품 상품 입고 및 검수 완료 후 진행됩니다"),), (("REF-004", "검수 완료 후"),),
               {_ANY: "<p1> (환불 예정 금액 <환불 금액>)."}),
    "환불·카드": ((("REF-004", "신용/체크카드: 3~5 영업일"),), (("REF-004", "3~5 영업일"),),
               {_ANY: "환불 승인 후 소요 기간은 <p1> (환불 예정일 <환불 예정일>)."}),
    "환불·계좌": ((("REF-004", "계좌이체/무통장입금: 1~2 영업일"),), (("REF-004", "1~2 영업일"),),
               {_ANY: "환불 승인 후 소요 기간은 <p1> (환불 예정일 <환불 예정일>)."}),
    "환불·간편": ((("REF-004", "간편결제(A페이, 카카오페이, 네이버페이): 1~3 영업일"),), (("REF-004", "1~3 영업일"),),
               {_ANY: "환불 승인 후 소요 기간은 <p1> (환불 예정일 <환불 예정일>)."}),
    "환불·적립금": ((("REF-004", "적립금: 즉시"),), (("REF-004", "즉시"),), {_ANY: "환불 승인 후 소요 기간은 <p1>."}),
    "환불·휴대폰": ((("REF-004", "휴대폰 결제: 결제 당월 취소 시 즉시, 익월 이후는 계좌 환불 (1~2 영업일)"),), (("REF-004", "계좌 환불"),),
                {_ANY: "환불 소요 기간은 <p1>."}),
    "환불·안분": ((("REF-017", "쿠폰 할인액은 상품 금액 비율로 안분하여 환불금액에서 차감합니다"),), (("REF-017", "안분"),), {_ANY: "<p1>."}),
}
REFUND_CANON = {"신용카드": "환불·카드", "체크카드": "환불·카드", "계좌이체": "환불·계좌", "무통장입금": "환불·계좌",
                "A페이": "환불·간편", "카카오페이": "환불·간편", "네이버페이": "환불·간편", "적립금": "환불·적립금", "휴대폰결제": "환불·휴대폰"}
OPENED_CANON = {"디지털": "반품·개봉가전", "가전": "반품·개봉가전", "뷰티": "반품·개봉뷰티", "도서": "반품·개봉도서", "언더웨어": "반품·개봉위생"}
_SLOT = re.compile(r"<([^<>]+)>")


def conclusion(key, verdict, values, extra=None):
    """템플릿 → (키, 결론 문장, 허용 표기). 템플릿에 필요한 값이 없으면 원문 구절만으로 문장을 만든다"""
    phrases, cores, templates = CANON[key]
    tpl = templates.get(verdict) or templates.get(_ANY) or "<p1>."
    slots = {**(values or {}), **(extra or {}), **{f"p{i + 1}": text for i, (_, text) in enumerate(phrases)}}
    if any(not slots.get(name) for name in _SLOT.findall(tpl)):
        tpl = " ".join(f"<p{i + 1}>." for i in range(len(phrases)))
    sentence = _SLOT.sub(lambda m: str(slots[m.group(1)]), tpl)
    return key, sentence, (sentence, *[text for _, text in cores])


def conclusion_items(decisions, confirm=False, official=False):
    """v16: 결론 문장 → 5번 verify.required_items 입력 (출처 키, '결론', 문장, 허용 표기).
    confirm 이면 확인 질문 1개를 더함 — 질문 부분은 정책 원문 근거가 없는 유일한 예외 (CANON_EXCEPTIONS).
    official=True(v23): 공식 고객 안내 문구 사전의 결론 문장 (확인 질문은 v16 그대로 — C18)"""
    if official:
        from core import official_wording
        return official_wording.conclusion_items(decisions, confirm)
    out, seen = [], set()
    for d in decisions:
        for _, sentence, alts in d.conclusions():
            if sentence not in seen:
                seen.add(sentence)
                out.append((f"{d.topic} 판단 ({d.target})", "결론", sentence, alts))
    targets = [d.target for d in decisions if d.topic == "취소" and d.verdict in {POSSIBLE, CONDITIONAL}]
    if confirm and targets:
        _, sentence, alts = conclusion("확인 요청", POSSIBLE, {}, {"대상": ", ".join(targets)})
        out.append(("처리 방식", "확인 질문", sentence, alts))
    return out


def _canon(d, *keys):
    """판단에 결론 문장 템플릿 키를 붙임 (원문 구절이 없는 판단은 키 없음)"""
    d.canon = tuple(k for k in keys if k)
    return d


# ------------------------------------------------------------------ 공통
def won(n):
    return f"{n:,}원"


def kdate(value):
    """date/datetime → '12월 1일(화)' / '11월 29일(일) 05:54' (core.tools.korean_date 재사용)"""
    if isinstance(value, dt.datetime):
        return korean_date(value.replace(microsecond=0).isoformat())
    return korean_date(value.isoformat())


def _at(s):
    return dt.datetime.fromisoformat(s) if s else None


def _target(order, line=None):
    return f'{order["order_id"]} {line["product_id"]} {line["product_name"]}' if line else order["order_id"]


def reason_type(text):
    """클레임 사유·고객 표현 → '하자' 또는 '단순변심' (REF-005 은 하자·오배송·파손, 나머지는 고객 사유)"""
    return "하자" if any(w in (text or "") for w in DEFECT_WORDS) else "단순변심"


def status_ref(order):
    """주문 상태의 출처 — live.effective() 가 실시간 상태로 바꿨으면 그 출처(shipments.status 등), 아니면 주문서"""
    return order.get("status_source") or "orders.status"


def received_at(order, shipment=None):
    """수령 시각과 출처. 실시간 배송 데이터(shipments.delivered_at) 우선, 없으면 주문 상태 이력의 배송완료. 미수령이면 (None, None)"""
    if shipment and shipment.get("delivered_at"):
        return _at(shipment["delivered_at"]), "shipments.delivered_at"
    for h in order.get("status_history", []):
        if h["status"] == "배송완료":
            return _at(h["at"]), "orders.status_history"
    return None, None


def installed(shipment):
    """설치배송 완료 여부 — 배송 이벤트에 '설치완료'가 있으면 설치 완료 (SHIP-007)"""
    return any(e.get("status") == "설치완료" for e in (shipment or {}).get("events", []))


def deadline(received, days):
    """수령 기준 기한. 1일 조건은 '수령 후 24시간'(REF-010 2항)이라 시각까지, 그 외는 수령일 + N일"""
    if days == 1:
        return received + dt.timedelta(hours=24)
    return received.date() + dt.timedelta(days=days)


def _passed(now, limit):
    return now > limit if isinstance(limit, dt.datetime) else now.date() > limit


def refund_period(method, paid_at=None, now=None):
    """결제수단별 환불 소요 기간 (REF-004 2항). 모르는 수단이면 None"""
    if method == "휴대폰결제":
        if paid_at and now:
            same_month = (paid_at.year, paid_at.month) == (now.year, now.month)
            return "즉시 (결제 당월 취소)" if same_month else "계좌 환불 1~2 영업일 (익월 이후)"
        return None
    return REFUND_PERIOD.get(method)


# ------------------------------------------------------------------ 취소 (REF-003 · REF-015 · SHIP-006)
def can_cancel(order, now, products=PRODUCTS):
    status, target = order["status"], _target(order)
    refs = ["REF-003", status_ref(order)]
    if status in {"취소완료", "환불완료"}:
        return Decision("취소", target, IMPOSSIBLE, f"이미 {status}된 주문", refs, {"주문 상태": status})
    if status in SHIPPED | CLAIM_STATUS:
        return _canon(Decision("취소", target, IMPOSSIBLE, f"{status} 상태는 취소할 수 없고, 수령 후 반품 절차를 따름 (REF-003 3항)",
                               refs + ["REF-001"], {"주문 상태": status, "대안": "수령 후 반품 신청"}, ["주문 상태"]), "취소·출고후")
    if status not in {"결제완료", "상품준비중"}:
        return Decision("취소", target, AMBIGUOUS, f"정책에 없는 주문 상태({status})", refs, {"주문 상태": status})
    custom = [i for i in order["items"] if products.get(i["product_id"], {}).get("is_custom_made")]
    if custom and status != "결제완료":  # REF-015 2항: 제작 착수 전(결제완료)에 한해 취소
        verdict = IMPOSSIBLE if len(custom) == len(order["items"]) else AMBIGUOUS
        why = ("주문제작 상품은 제작 착수(상품준비중) 후 취소 불가 (REF-015 2항 · REF-003 5항)" if verdict == IMPOSSIBLE
               else "주문제작 상품과 일반 상품이 섞인 상품준비중 주문 — 부분 취소 규칙이 정책에 없음, 판매자 확인 후 안내")
        return _canon(Decision("취소", target, verdict, why, refs + ["REF-015", "products.is_custom_made"],
                               {"주문 상태": status, "주문제작 상품": ", ".join(i["product_name"] for i in custom)}, ["주문 상태"]),
                      "취소·주문제작" if verdict == IMPOSSIBLE else None)
    if order["delivery_type"] != "새벽":
        return _cancel_ok(order, now, refs)
    dawn = _dawn_cancel(order, now, refs)
    if dawn.verdict != POSSIBLE:
        return dawn
    ok = _cancel_ok(order, now, dawn.refs)
    ok.values["취소 기한"] = dawn.values["취소 기한"]
    ok.keys.append("취소 기한")
    return ok


def _dawn_cancel(order, now, refs):
    """새벽배송: 결제 후 1시간 이내 또는 밤 11시 이전 중 빠른 시점까지 (SHIP-006 5항)"""
    paid = _at(order["payment"]["paid_at"])
    cutoff = paid.replace(hour=DAWN_CANCEL_CUTOFF, minute=0, second=0, microsecond=0)
    refs = refs + ["SHIP-006", "orders.payment.paid_at"]
    if paid >= cutoff:
        return Decision("취소", _target(order), AMBIGUOUS, "밤 11시 이후 결제된 새벽배송 주문의 취소 기한은 정책에 없음", refs)
    limit = min(paid + dt.timedelta(hours=DAWN_CANCEL_HOURS), cutoff)
    if now > limit:
        return _canon(Decision("취소", _target(order), IMPOSSIBLE, "새벽배송 취소 기한(결제 후 1시간 또는 밤 11시 중 빠른 시점) 경과",
                               refs, {"취소 기한": kdate(limit)}, ["취소 기한"]), "취소·새벽")
    return Decision("취소", _target(order), POSSIBLE, "새벽배송 취소 기한 이내", refs, {"취소 기한": kdate(limit)}, ["취소 기한"])


def _cancel_ok(order, now, refs):
    status, a = order["status"], order["amounts"]
    method = order["payment"]["method"]
    period = refund_period(method, _at(order["payment"]["paid_at"]), now)
    values = {"주문 상태": status, "환불 예정 금액": won(a["paid_amount"]), "환불 수단": method}
    if period:
        values.update({"환불 소요": period, "환불 소요 기준": "환불 승인 후 (REF-004 2항)"})
    if a["points_used"]:
        values["적립금 반환"] = won(a["points_used"])
    values["실행 전 확인"] = "고객 본인의 명시적 의사 확인 후 실행 (REF-003 6항)"
    values["품절 보상(CPN-006)"] = "해당 없음 — 고객 요청 취소는 보상 대상 아님 (CPN-006 3항)"
    refs = refs + ["REF-004", "orders.amounts.paid_amount", "orders.payment.method"]
    if status == "결제완료":
        return _canon(Decision("취소", _target(order), POSSIBLE, "결제완료 상태라 즉시 취소·전액 환불 (REF-003 1항 · REF-004 3항)",
                               refs, values, ["주문 상태", "환불 예정 금액"], {"refund": a["paid_amount"]}), "취소·결제완료")
    return _canon(Decision("취소", _target(order), CONDITIONAL,
                           "상품준비중 — 취소 요청 접수 후 판매자 확인(최대 1 영업일), 이미 출고됐으면 거절될 수 있음 (REF-003 2항)",
                           refs, values, ["주문 상태"], {"refund": a["paid_amount"]}), "취소·상품준비중")


# ------------------------------------------------------------------ 반품 (REF-001 · REF-005 · REF-007~016 · REF-018)
def _cond_refs(cond):
    return list(dict.fromkeys(cond.get("policy_refs", []) + ["REF-018"])) + [f'product_return_conditions[{cond["product_id"]}]']


def _special(cond):
    """상품별 조건이 카테고리 기본값과 다를 때 그 설명 (REF-018 상품별 조건 우선)"""
    return cond.get("special_note") or ""


def _line_claimed(order, line):
    st = line.get("line_status")
    if st in DONE_LINE:
        return Decision("반품", _target(order, line), IMPOSSIBLE, f"이미 {st}된 상품", ["orders.items.line_status"])
    if st in CLAIM_LINE:
        return Decision("반품", _target(order, line), AMBIGUOUS, f"이미 클레임 진행 중({st}) — 진행 상황 안내 대상",
                        ["orders.items.line_status", "orders.claim"], {"진행 상태": st})
    return None


def can_return(order, line, now, reason="단순변심", shipment=None, cond=None, opened=None):
    """한 상품의 반품 가능 여부·기한·배송비. opened=True 는 고객이 개봉·사용했다고 밝힌 경우 (모르면 None)"""
    shipment = SHIPMENTS.get(order["order_id"]) if shipment is None else shipment
    cond = cond or RETURNS.get(line["product_id"])
    target = _target(order, line)
    if cond is None:
        return Decision("반품", target, AMBIGUOUS, "상품별 반품 조건이 시스템에 없음 — 조회 없이 안내 금지 (REF-018 3항)", ["REF-018"])
    claimed = _line_claimed(order, line)
    if claimed:
        return claimed
    received, src = received_at(order, shipment)
    if reason == "하자":
        return _defect_return(order, line, cond, received, src, now)
    return _change_return(order, line, cond, received, src, now, shipment, opened)


def _defect_return(order, line, cond, received, src, now):
    days = cond["defect_window_days"]
    key = "반품·신선하자" if days == 1 else "반품·하자" if days == DEFECT_DAYS else None
    period = "24시간" if days == 1 else f"{days}일"
    refs = list(dict.fromkeys(["REF-005"] + _cond_refs(cond)))
    values = {"하자 접수 기간": f"수령 후 {period} 이내", "반품 배송비": "0원 (회사 부담, REF-005 2항)",
              "필요 자료": "하자 부위 사진 (REF-005 3항)", "하자 판정": "검수팀·상담원 확인 사항 (REF-005 4·5항)"}
    if received is None:
        return _canon(Decision("반품", _target(order, line), CONDITIONAL, f"수령 전 — 수령 후 {period} 이내 하자 접수 가능", refs, values), key)
    limit = deadline(received, days)
    values = {"수령일": kdate(received if days == 1 else received.date()), "하자 접수 기한": kdate(limit), **values}
    refs.append(src)
    if _passed(now, limit):
        return _canon(Decision("반품", _target(order, line), IMPOSSIBLE, f"하자 접수 기한(수령 후 {period}) 경과", refs, values,
                               ["하자 접수 기한"]), key)
    return _canon(Decision("반품", _target(order, line), POSSIBLE, f"하자·오배송은 수령 후 {period} 이내 회사 부담으로 반품 가능",
                           refs, values, ["하자 접수 기한"]), key)


def _defect_values(cond, received):
    """단순변심이 안 될 때 함께 알려줄 하자 접수 경로"""
    days = cond["defect_window_days"]
    period = "24시간" if days == 1 else f"{days}일"
    values = {"하자 접수 기간": f"수령 후 {period} 이내 (사진 첨부, 회사 부담)"}
    if received is not None:
        values["하자 접수 기한"] = kdate(deadline(received, days))
    return values


def _not_returnable_canon(product):
    """상품 데이터 → 단순변심 반품 불가의 근거 구절 키 (REF-015·016·010). 해당 없으면 None"""
    if product.get("is_custom_made"):
        return "반품·주문제작"
    if product.get("is_final_sale"):
        return "반품·FinalSale"
    if product.get("food_storage") == "냉동":
        return "반품·냉동"
    if product.get("is_near_expiry"):
        return "반품·임박"
    return "반품·신선" if product.get("category") == "신선식품" else None


def _window_canon(days, special, prefix="반품"):
    """기한 판단의 근거 구절 키: 상품별 조건(REF-018) 우선, 기본 기한이면 REF-001(반품)/REF-006(교환)"""
    if special:
        return f"{prefix}·상품별"
    return f"{prefix}·기한" if days == (CHANGE_DAYS if prefix == "반품" else EXCHANGE_DAYS) else None


def _change_blocks(cond, received, now, shipment, opened, values, refs, product=None):
    """단순변심 반품을 막는 사유를 모두 모음 → [(결론 문장 키, 사유)] (순서와 무관하게 전부 보여주기 위해)"""
    cases, days = cond.get("non_returnable_cases", []), cond["simple_change_window_days"]
    if not cond["simple_change_returnable"]:
        return [(_not_returnable_canon(product or {}), "상품별 조건상 단순변심 반품 불가: " + ", ".join(cases or ["단순변심"]))]
    blocks = []
    if installed(shipment) and any("설치 완료" in c for c in cases):
        blocks.append(("반품·조립가구" if cond.get("category") == "가구" else "반품·설치가전",
                       "설치 완료된 상품은 단순변심 반품 불가 (REF-011 4항 · REF-012 1항)"))
        refs.append("shipments.events=설치완료")
    hit = [c for c in cases if "개봉" in c or "사용" in c]
    if opened and hit:
        blocks.append((OPENED_CANON.get(cond.get("category")), "개봉·사용한 상품은 단순변심 반품 불가: " + ", ".join(hit)))
    if received is not None:
        limit = deadline(received, days)
        values["반품 기한"] = kdate(limit)
        if _passed(now, limit):
            blocks.append((_window_canon(days, _special(cond)), f"단순변심 반품 기한(수령 후 {days}일) 경과"))
    return blocks


def _change_return(order, line, cond, received, src, now, shipment, opened):
    target, refs = _target(order, line), _cond_refs(cond)
    cases, days, special = cond.get("non_returnable_cases", []), cond["simple_change_window_days"], _special(cond)
    values = {}
    if received is not None:
        values["수령일"] = kdate(received.date())
        refs.append(src)
    blocks = _change_blocks(cond, received, now, shipment, opened, values, refs, PRODUCTS.get(line["product_id"], {}))
    if special:
        values["상품별 조건(REF-018)"] = special
    if blocks:
        values.update(_defect_values(cond, received))
        first = next((k for k, _ in blocks if k), None)  # 결론 문장은 첫 사유의 근거 구절 하나
        return _canon(Decision("반품", target, IMPOSSIBLE, " / ".join(b for _, b in blocks), refs, values,
                               ["반품 기한", "하자 접수 기한"]), first)
    fee = return_fee(order, [line], "단순변심")
    values.update({"반품 가능 기간": f"수령 후 {days}일 이내", "반품 배송비": fee.values.get("반품 배송비", PENDING_AMOUNT)})
    if len(order["items"]) > 1:  # 여러 상품 주문: 위 금액은 이 상품만 반품할 때 (SHIP-001 4항 포함)
        whole = return_fee(order, order["items"], "단순변심")
        values["배송비 기준"] = f"이 상품만 반품 시 · 주문 전체 반품 시 {whole.values.get('반품 배송비', PENDING_AMOUNT)}"
    if cases:
        values["반품 불가 조건"] = ", ".join(cases)
    why_extra = f" — 상품별 조건 우선: {special}" if special else ""
    key = _window_canon(days, special)
    if received is None:
        return _canon(Decision("반품", target, CONDITIONAL, f"아직 수령 전 — 수령 후 {days}일 이내 단순변심 반품 가능{why_extra}",
                               refs, values, ["반품 배송비"]), key)
    return _canon(Decision("반품", target, POSSIBLE, f"수령 후 {days}일 이내 단순변심 반품 가능{why_extra}", refs, values,
                           ["반품 기한", "반품 배송비"]), key)


# ------------------------------------------------------------------ 반품 배송비 · 환불액 (REF-001 2항 · REF-017 · SHIP-001 4항)
def _remaining_paid(order, returned_amount, coupon_share):
    """부분 반품 후 남은 결제금액 범위 (적립금 배분 규칙이 없어 최소·최대로 계산)"""
    a = order["amounts"]
    high = (a["subtotal"] - returned_amount) - (a["coupon_discount"] - coupon_share)
    return high - a["points_used"], high


def _coupon_share(order, returned_amount, coupons=COUPONS):
    """쿠폰 할인 안분 차감액 (REF-017 2항: 상품 금액 비율, 원 미만 버림). 남은 금액이 최소 주문금액 미만이면 전액 (3항)"""
    a = order["amounts"]
    if not a["coupon_discount"]:
        return 0, None
    share = a["coupon_discount"] * returned_amount // a["subtotal"]
    coupon = next((c for c in coupons if c["coupon_id"] == order.get("coupon_id")), None)
    if coupon and a["subtotal"] - returned_amount < (coupon.get("min_order_amount") or 0):
        return a["coupon_discount"], "남은 상품금액이 쿠폰 최소 주문금액 미만 → 할인액 전액 차감 (REF-017 3항)"
    return share, None


def _undecided(topic, target, why, refs, values=None, raw=None):
    """정책에 계산 규칙이 없는 금액 → 결론 '모호'. 상담원 연결이 아니라 '확정 금액은 회수·검수 후 안내'로 넘긴다 (메인 조정 결정)"""
    values = {**(values or {}), "확정 금액": PENDING_AMOUNT}
    return Decision(topic, target, AMBIGUOUS, why, refs, values, ["확정 금액"], raw or {})


def return_fee(order, lines, reason="단순변심", conds=RETURNS):
    """반품 배송비. Decision.raw = {'fee': int, 'items': [(항목, 금액, 근거)]}"""
    target = order["order_id"] + " " + ", ".join(l["product_id"] for l in lines)
    if reason == "하자":
        return Decision("반품 배송비", target, INFO, "하자·오배송은 배송비 회사 부담", ["REF-005"],
                        {"반품 배송비": "0원"}, ["반품 배송비"], {"fee": 0, "items": []})
    fees = {conds.get(l["product_id"], {}).get("return_shipping_fee", ROUND_TRIP_FEE) for l in lines}
    special = fees - {ROUND_TRIP_FEE}
    if special:
        return _special_fee(order, lines, fees, target)
    a = order["amounts"]
    full = len(lines) == len(order["items"])
    items = [("반품배송비(편도)", ONE_WAY_FEE, "REF-001")]
    refs = ["REF-001", "orders.amounts.shipping_fee"]
    if full and a["shipping_fee"] == 0:
        items.append(("초기배송비(무료배송 면제분)", ONE_WAY_FEE, "REF-001"))
    elif not full and a["shipping_fee"] == 0:
        returned = sum(l["line_amount"] for l in lines)
        share, _ = _coupon_share(order, returned)
        low, high = _remaining_paid(order, returned, share)
        if high < FREE_SHIPPING_MIN:
            items.append(("초기배송비(무료배송 면제분)", ONE_WAY_FEE, "SHIP-001 4항"))
        elif low < FREE_SHIPPING_MIN:
            return _undecided("반품 배송비", target, "적립금 배분에 따라 남은 결제금액이 무료배송 기준 경계에 걸림",
                              refs + ["SHIP-001"], {"반품배송비(편도)": won(ONE_WAY_FEE)}, raw={"fee": None, "items": items})
        refs.append("SHIP-001")
    fee = sum(x[1] for x in items)
    detail = " + ".join(f"{n} {won(v)}" for n, v, _ in items)
    return Decision("반품 배송비", target, INFO, f"단순변심 반품 배송비 {detail}", refs,
                    {"반품 배송비": won(fee)}, ["반품 배송비"], {"fee": fee, "items": items})


def _special_fee(order, lines, fees, target):
    """상품별 반품비 (가구·설치가전·프로모션 무료반품, REF-001 2항 · REF-018)"""
    if len(fees) > 1 or len({l["product_id"] for l in lines}) > 1:
        return _undecided("반품 배송비", target, "상품별 반품비가 서로 다른 상품을 함께 반품 — 합산 규칙이 정책에 없음",
                          ["REF-001", "REF-018", "product_return_conditions.return_shipping_fee"], raw={"fee": None, "items": []})
    fee = fees.pop()
    name = "상품별 무료 반품" if fee == 0 else "상품별 반품비"
    return Decision("반품 배송비", target, INFO, f"{name} {won(fee)} 적용 (상품별 조건 우선)",
                    ["REF-001", "REF-018", "product_return_conditions.return_shipping_fee"],
                    {"반품 배송비": won(fee)}, ["반품 배송비"], {"fee": fee, "items": [(name, fee, "REF-018")]})


def refund_estimate(order, line_ids, reason="단순변심"):
    """반품 환불 예정액 = 환불 대상 금액 - 쿠폰 안분 차감 - 반품 배송비. 적립금은 적립금으로 반환 (REF-017 4항)"""
    lines = [l for l in order["items"] if l["line_id"] in set(line_ids)]
    a, target = order["amounts"], order["order_id"] + " " + ", ".join(l["product_id"] for l in lines)
    full = len(lines) == len(order["items"])
    fee = return_fee(order, lines, reason)
    refs = ["REF-001", "REF-017", "orders.amounts"]
    if fee.raw.get("fee") is None:
        return _undecided("반품 환불액", target, fee.reason, refs + fee.refs)
    deductions = [(n, v, ref) for n, v, ref in fee.raw["items"] if v]
    note = None
    if full:
        base, points = a["paid_amount"], a["points_used"]
        if reason != "하자" and a["extra_shipping_fee"]:
            return _undecided("반품 환불액", target, "단순변심 반품 시 제주·도서산간 추가 배송비 환불 여부가 정책에 없음", refs + ["SHIP-005"])
    else:
        returned = sum(l["line_amount"] for l in lines)
        share, note = _coupon_share(order, returned)
        if a["points_used"]:
            return _undecided("반품 환불액", target, "부분 반품 시 사용 적립금 배분 규칙이 정책에 없음 (REF-017 4항은 반환 수단만 정함)", refs)
        base, points = returned, 0
        if share:
            deductions.append(("쿠폰할인 안분 차감", share, "REF-017"))
    amount = base - sum(v for _, v, _ in deductions)
    values = {"환불 예정 금액": won(amount)}
    values.update({n: won(v) for n, v, _ in deductions})
    if points:
        values["적립금 반환"] = won(points)
    why = ("전체 반품" if full else "부분 반품") + (f" ({note})" if note else "")
    why += (" — 차감: " + ", ".join(f"{n} {won(v)} ({ref})" for n, v, ref in deductions)) if deductions else " — 차감 없음"
    return Decision("반품 환불액", target, INFO, why, refs, values, ["환불 예정 금액"],
                    {"refund": amount, "points": points, "deductions": deductions})


# ------------------------------------------------------------------ 교환 (REF-006 · REF-016 · REF-018)
def can_exchange(order, line, now, reason="단순변심", shipment=None, cond=None, target_option=None, products=PRODUCTS):
    """교환 가능 여부·기한·비용·횟수. target_option 예: {'색상': '블랙'} (모르면 None)"""
    shipment = SHIPMENTS.get(order["order_id"]) if shipment is None else shipment
    cond = cond or RETURNS.get(line["product_id"])
    target = _target(order, line)
    claim = order.get("claim") or {}
    if claim.get("type") == "교환":  # REF-006 3항
        values = {"기존 교환 상태": claim.get("status"), "남은 교환 횟수": "0회 (주문당 1회)"}
        if claim.get("exchange_to_option"):
            values["기존 교환 옵션"] = ", ".join(f"{k} {v}" for k, v in claim["exchange_to_option"].items())
        if claim.get("exchange_fee") is not None:
            values["교환 배송비"] = won(claim["exchange_fee"])
        return _canon(Decision("추가 교환", target, IMPOSSIBLE, f"이미 교환이 접수된 주문 — 교환은 주문당 {EXCHANGE_LIMIT}회 (REF-006 3항)",
                               ["REF-006", "orders.claim"], values, ["기존 교환 상태", "교환 배송비"]), "교환·1회")
    if cond is None:
        return Decision("교환", target, AMBIGUOUS, "상품별 교환 조건이 시스템에 없음 (REF-018 3항)", ["REF-018"])
    refs = list(dict.fromkeys(["REF-006"] + _cond_refs(cond)))
    product = products.get(line["product_id"], {})
    if not cond["exchange_allowed"]:
        cases = [c for c in cond.get("non_returnable_cases", []) if "교환" in c] or ["상품별 조건상 교환 불가"]
        return _canon(Decision("교환", target, IMPOSSIBLE, ", ".join(cases), refs, {"대안": "반품 후 재주문 (반품 가능 여부 별도)"}),
                      "교환·FinalSale" if product.get("is_final_sale") else "교환·옵션만")
    bad = _option_problem(product, target_option)
    if bad:
        return _canon(Decision("교환", target, IMPOSSIBLE, bad, refs + ["products.options"],
                               {"교환 가능 범위": "동일 상품의 옵션(사이즈·색상) 변경"}), "교환·다른상품")
    if product.get("status") == "품절":
        return _canon(Decision("교환", target, IMPOSSIBLE, "교환하려는 상품이 품절 — 반품·환불로 처리 (REF-006 4항)",
                               refs + ["products.status"]), "교환·품절")
    return _exchange_window(order, line, cond, reason, shipment, now, refs)


def _option_problem(product, target_option):
    """REF-006 1항: 동일 상품 옵션 변경만. 상품에 없는 옵션이면 사유 반환"""
    if not target_option:
        return None
    options = {o["name"]: o["values"] for o in product.get("options", [])}
    for name, value in target_option.items():
        if name not in options or str(value) not in options[name]:
            return f"이 상품에 없는 옵션({name} {value}) — 다른 상품으로의 교환은 반품 후 재주문 (REF-006 1항)"
    return None


def _exchange_window(order, line, cond, reason, shipment, now, refs):
    defect = reason == "하자"
    days = cond["defect_window_days"] if defect else cond["simple_change_window_days"]
    if not days:
        return Decision("교환", _target(order, line), AMBIGUOUS, "교환은 허용되나 기간 정보가 없음", refs)
    fee = 0 if defect else cond.get("exchange_shipping_fee", EXCHANGE_FEE)
    if defect:
        key = "교환·하자" if days == DEFECT_DAYS else None
    else:  # 기본 교환 문구(REF-006 2항)는 7일·6,000원일 때만, 상품별 조건이면 REF-018
        key = _window_canon(days, _special(cond), "교환") if (_special(cond) or fee == EXCHANGE_FEE) else None
    values = {"교환 가능 기간": f"수령 후 {days}일 이내", "교환 배송비": won(fee),
              "교환 가능 범위": "동일 상품의 옵션(사이즈·색상) 변경, 가격이 다른 옵션 불가 (REF-006 1·5항)",
              "교환 횟수": f"주문당 {EXCHANGE_LIMIT}회 (REF-006 3항)"}
    if _special(cond):
        values["상품별 조건(REF-018)"] = _special(cond)
    received, src = received_at(order, shipment)
    if received is None:
        return _canon(Decision("교환", _target(order, line), CONDITIONAL, f"아직 수령 전 — 수령 후 {days}일 이내 교환 가능", refs, values,
                               ["교환 배송비"]), key)
    limit = deadline(received, days)
    values = {"수령일": kdate(received.date()), "교환 기한": kdate(limit), **values}
    if _passed(now, limit):
        return _canon(Decision("교환", _target(order, line), IMPOSSIBLE, f"교환 기한(수령 후 {days}일) 경과", refs + [src], values,
                               ["교환 기한"]), key)
    return _canon(Decision("교환", _target(order, line), POSSIBLE, f"수령 후 {days}일 이내 교환 가능", refs + [src], values,
                           ["교환 기한", "교환 배송비"]), key)


# ------------------------------------------------------------------ 배송비 (SHIP-001 · SHIP-005 · SHIP-006 · SHIP-007)
def shipping_fee(goods_paid, delivery_type="일반", region="일반"):
    """(기본 배송비, 지역 추가 배송비). goods_paid = 상품금액 - 쿠폰 - 적립금 (SHIP-001 2항)"""
    if delivery_type == "설치":
        base = 0  # SHIP-007 3항 상품가에 포함
    elif delivery_type == "새벽":
        base = 0 if goods_paid >= DAWN_FREE_MIN else DAWN_FEE
    else:
        base = 0 if goods_paid >= FREE_SHIPPING_MIN else BASE_SHIPPING_FEE
    return base, REGION_FEE.get(region, 0)


def shipping_decision(order=None):
    """주문이 있으면 그 주문의 배송비 계산·설명, 없으면 일반 기준 안내"""
    if order is None:
        values = {"기본 배송비": won(BASE_SHIPPING_FEE), "무료배송 기준 금액": won(FREE_SHIPPING_MIN),
                  "무료배송 기준": f"결제금액(쿠폰·적립금 차감 후) {won(FREE_SHIPPING_MIN)} 이상, 주문 1건 단위",
                  "제주 추가 배송비": won(REGION_FEE["제주"]), "도서산간 추가 배송비": won(REGION_FEE["도서산간"]),
                  "새벽배송": f"{won(DAWN_FREE_MIN)} 이상 무료, 미만 {won(DAWN_FEE)}", "설치배송": "배송비 상품가 포함"}
        return _canon(Decision("배송비", "일반 기준", INFO, "현행 배송비 기준", ["SHIP-001", "SHIP-005", "SHIP-006", "SHIP-007"],
                               values, ["기본 배송비", "무료배송 기준 금액"]), "배송비·기준")
    a, region = order["amounts"], order["shipping_address"]["region_type"]
    goods = a["subtotal"] - a["coupon_discount"] - a["points_used"]
    base, extra = shipping_fee(goods, order["delivery_type"], region)
    by_type = {"새벽": ["SHIP-006"], "설치": ["SHIP-007"]}.get(order["delivery_type"], [])
    refs = ["SHIP-001"] + by_type + (["SHIP-005"] if extra else []) + ["orders.amounts", "orders.shipping_address.region_type"]
    values = {"결제 상품금액": won(goods), "기본 배송비": won(base), "지역 추가 배송비": won(extra), "배송 지역": region}
    if extra:
        values["지역 추가 소요"] = f"{REGION_EXTRA_DAYS} 추가될 수 있음 (SHIP-005 4항)"
        values["추가 배송비 사유"] = f"{region} 지역은 무료배송이어도 {won(extra)} 별도 (SHIP-005 3항)"
    if (base, extra) != (a["shipping_fee"], a["extra_shipping_fee"]):
        return Decision("배송비", order["order_id"], AMBIGUOUS, "기록된 배송비와 규칙 계산이 다름 — 데이터 확인 필요", refs, values)
    why = f'{order["delivery_type"]}배송 · {region} 지역 · 결제 상품금액 {won(goods)} 기준'
    key = ("배송비·지역" if extra else {"설치": "배송비·설치", "새벽": "배송비·새벽"}.get(order["delivery_type"])
           or ("배송비·무료" if base == 0 else "배송비·기본"))
    return _canon(Decision("배송비", order["order_id"], INFO, why, refs, values,
                           ["기본 배송비", "지역 추가 배송비"] if extra else ["기본 배송비"]), key)


# ------------------------------------------------------------------ 배송지 변경 (SHIP-008 · TOS-002)
def can_change_address(order):
    status, refs = order["status"], ["SHIP-008", status_ref(order)]
    how = "본인 인증 후 마이페이지에서 직접 변경 (상담 채널 대리 변경 불가, TOS-002 5항)"
    if status in ADDRESS_CHANGEABLE:
        return _canon(Decision("배송지 변경", order["order_id"], POSSIBLE, f"{status} 상태(출고 전)라 배송지 변경 가능 (SHIP-008 1항)",
                               refs + ["TOS-002"], {"주문 상태": status, "변경 방법": how,
                                                    "유의": "제주·도서산간으로 변경 시 추가 배송비 (SHIP-008 3항)"}, ["주문 상태"]),
                      "배송지·가능")
    if status == "배송중":
        return _canon(Decision("배송지 변경", order["order_id"], IMPOSSIBLE,
                               "배송중부터는 변경 불가 — 택배사에 직접 요청(택배사 정책상 불가할 수 있음) (SHIP-008 2항)",
                               refs, {"주문 상태": status}, ["주문 상태"]), "배송지·배송중")
    return Decision("배송지 변경", order["order_id"], IMPOSSIBLE, f"{status} 상태 — 변경 대상 아님", refs, {"주문 상태": status})


# ------------------------------------------------------------------ 쿠폰 복원 (REF-017 · CPN-010)
def coupon_restore(order, coupon, full, at, claim_type="취소"):
    """취소·반품 시 쿠폰 복원 여부. at = 취소·반품 시점"""
    name, refs = coupon["name"], ["REF-017", "CPN-010", "coupons.expires_at"]
    expires = _at(coupon["expires_at"])
    values = {"쿠폰": name, "유효기간": kdate(expires.date()), "쿠폰 상태": coupon.get("status")}
    if not full:
        return _canon(Decision("쿠폰 복원", order["order_id"], IMPOSSIBLE, "부분 취소·반품은 쿠폰 미복원 (REF-017 2항 · CPN-010 3항)",
                               refs, values, ["쿠폰"]), "쿠폰·부분")
    if coupon["type"] == "배송비" and claim_type != "취소":
        return _canon(Decision("쿠폰 복원", order["order_id"], IMPOSSIBLE, "무료배송 쿠폰은 전체 취소 시에만 복원 (CPN-010 4항)",
                               refs, values, ["쿠폰"]), "쿠폰·무료배송")
    if at > expires:
        return _canon(Decision("쿠폰 복원", order["order_id"], IMPOSSIBLE, "취소 시점에 유효기간이 지나 미복원 (REF-017 1항 · CPN-010 1항)",
                               refs, values, ["쿠폰", "유효기간"]), "쿠폰·만료")
    return _canon(Decision("쿠폰 복원", order["order_id"], POSSIBLE, "전체 취소·반품 + 유효기간 내 → 복원, 유효기간 연장 없음 (CPN-010 2항)",
                           refs, values, ["쿠폰", "유효기간"]), "쿠폰·복원")


# ------------------------------------------------------------------ 환불 진행 (REF-004)
def refund_status(order, now):
    """진행 중·완료된 환불의 소요 기간 근거 (금액·예정일은 주문 데이터 그대로)"""
    claim = order.get("claim") or {}
    refund = claim.get("refund")
    if not refund:
        return None
    period = refund_period(refund.get("method"), _at(order["payment"]["paid_at"]), now)
    values = {"환불 금액": won(refund["amount"]), "환불 수단": refund.get("method")}
    cuts = {f'차감 · {x["type"]} ({x.get("policy")})': won(x["amount"]) for x in refund.get("deductions", [])}
    values.update(cuts)  # 환불액이 상품 금액보다 적은 이유 = 차감 내역 → 답변에 꼭 (부분 반품 쿠폰 안분 등)
    if period:
        values.update({"환불 소요": period, "환불 소요 기준": "환불 승인 후 (REF-004 2항)"})
    refs = ["REF-004", "orders.claim.refund"]
    if claim.get("type") in {"반품", "부분반품"} and claim.get("target_lines"):  # 기록된 환불액을 규칙으로 재계산해 대조
        check = refund_estimate(order, claim["target_lines"], reason_type(claim.get("reason")))
        same = check.raw.get("refund") == refund["amount"]
        values["규칙 재계산"] = "일치" if same else f"판단 불가 또는 불일치 ({check.reason}) — 시스템에 기록된 금액 기준"
        refs += ["REF-001", "REF-017"]
    share = "환불·안분" if any("쿠폰" in x["type"] for x in refund.get("deductions", [])) else None
    if not refund.get("approved_at"):
        values["진행"] = "반품 상품 입고·검수 완료 후 환불 승인 (검수 1~2 영업일, REF-004 1항)"
        return _canon(Decision("환불 진행", order["order_id"], CONDITIONAL, f"{claim.get('status')} — 검수 완료 후 환불 승인", refs, values,
                               ["환불 금액", *cuts]), "환불·검수", share)
    values["환불 승인일"] = kdate(_at(refund["approved_at"]).date())
    if refund.get("expected_by"):
        values["환불 예정일"] = kdate(dt.date.fromisoformat(refund["expected_by"]))
    return _canon(Decision("환불 진행", order["order_id"], INFO, "환불 승인 완료 — 결제수단별 소요 기간 적용", refs, values,
                           ["환불 금액", *cuts, "환불 소요", "환불 예정일"]), REFUND_CANON.get(refund.get("method")), share)


# ------------------------------------------------------------------ 일반 반품 정책 (대상 주문 없음)
def return_policy():
    values = {"단순변심 반품": f"수령 후 {CHANGE_DAYS}일 이내", "왕복 배송비": won(ROUND_TRIP_FEE),
              "반품 배송비": f"왕복 {won(ROUND_TRIP_FEE)} (무료배송 주문 전체 반품), 배송비를 낸 주문은 {won(ONE_WAY_FEE)}",
              "하자·오배송": f"수령 후 {DEFECT_DAYS}일 이내, 배송비 회사 부담",
              "회원 등급별 반품비 면제": "없음 (현행 등급 혜택 TOS-005 에 없음 · 골드 면제는 폐기된 TOS-006·REF-002)",
              "상품별 조건": "상품별 조건이 있으면 카테고리 정책보다 우선 (REF-018)"}
    return _canon(Decision("반품 정책", "일반 기준", INFO, "현행 반품 기준", ["REF-001", "REF-005", "REF-018", "TOS-005"],
                           values, ["왕복 배송비"]), "반품·정책")


# ------------------------------------------------------------------ 확인(confirm) 규칙
def needs_confirm(intents, decisions):
    """상태를 바꾸는 실행 직전에는 고객의 명시적 의사를 확인한다 (REF-003 6항).
    조건: 의도에 주문취소가 있고, 취소 판단이 '가능' 또는 '조건부 가능'인 주문이 하나라도 있을 때.
    불가면 answer(불가 사유 안내), 모호면 confirm 하지 않음. 이 함수는 confirm 신호만 내고,
    최종 action 은 workflow 가 메인 C7 순서(긴급 escalate > clarify > 그 외 escalate > confirm > answer)로 정한다. 반환: (confirm 여부, 이유)"""
    if "주문취소" not in set(intents):
        return False, ""
    ok = [d for d in decisions if d.topic == "취소" and d.verdict in {POSSIBLE, CONDITIONAL}]
    if not ok:
        return False, ""
    return True, f"취소 실행 전 고객 확인 필요 (REF-003 6항): {', '.join(d.target for d in ok)}"


# ------------------------------------------------------------------ workflow 연결용
def decide(intents, orders, now, query=None, shipments=None, reason=None, live=None, grade=None, official=False):
    """의도와 확정된 대상 주문으로 필요한 판단만 실행. 반환: Decision 목록 (판단할 게 없으면 빈 목록)
    official=True(v23)이고 회원등급 의도면: 질문이 묻는 등급 혜택이 현행 TOS-005 의 자기 등급(grade) 행에 있는지 판단
    (50번째 결론 유형 '등급 혜택 없음' — core.official_wording.grade_benefit)
    reason 을 안 주면: 배송사고 의도 또는 질문에 하자 표현(하자·불량·파손·오배송)이 있으면 '하자', 아니면 '단순변심'
    live: 3번 core.live.LiveFacts (메인 C3). 주문 상태는 live.effective(order)(실시간 기준), 배송은 live.shipments 우선.
          실시간 확인에 실패한 주문은 배송 원본으로 우회하지 않고 주문서 이력만으로 판단한다."""
    intents = set(intents)
    shipments, blocked = dict(shipments or {}), set()
    if live is not None:
        orders = [live.effective(o) for o in orders]
        shipments.update(live.shipments)
        blocked = {oid for oid, lo in live.orders.items() if lo.unavailable}
    reason = reason or ("하자" if "배송사고" in intents else reason_type(query))
    out = []
    for o in orders:
        made = _decide_order(intents, o, now, _shipment_for(o["order_id"], shipments, blocked), reason)
        if o["order_id"] in blocked:  # 단정하지 않게 판단마다 출처 한계를 붙임
            for d in made:
                d.reason += " (실시간 배송 확인 불가 — 주문서 기준 판단)"
        out += made
    if not orders:
        if "배송비문의" in intents:
            out.append(shipping_decision(None))
        if intents & {"반품문의", "교환문의"}:
            out.append(return_policy())
    if official and grade and "회원등급" in intents:  # v23~: 등급 혜택 판단 (특정 등급을 코드에 두지 않음)
        from core import official_wording
        out += [official_wording.grade_benefit(grade, b) for b in official_wording.asked_benefits(query)]
    return out


def _shipment_for(order_id, shipments, blocked):
    """수령일·설치 여부의 출처: 실시간 확인 실패 → 없음(주문서 이력) · 넘겨받은 배송 → 그것 · 조회 안 한 주문 → 배송 원본"""
    if order_id in blocked:
        return {}
    if order_id in shipments:
        return shipments[order_id] or {}
    return SHIPMENTS.get(order_id) or {}


def _decide_order(intents, order, now, shipment, reason):
    out = []
    lines = order["items"]
    if "주문취소" in intents:
        cancel = can_cancel(order, now)
        out.append(cancel)
        if cancel.verdict == IMPOSSIBLE and order["status"] in SHIPPED and "반품문의" not in intents:
            out += [can_return(order, l, now, reason, shipment) for l in lines]  # 취소 불가 → 수령 후 반품 조건 (REF-003 3항)
    if "반품문의" in intents:
        out += [can_return(order, l, now, reason, shipment) for l in lines]
    if "교환문의" in intents:
        out += [can_exchange(order, l, now, reason, shipment) for l in lines]
    if "배송지변경" in intents:
        out.append(can_change_address(order))
    if "배송비문의" in intents:
        out.append(shipping_decision(order))
    if "환불조회" in intents:
        status = refund_status(order, now)
        if status:
            out.append(status)
    if "쿠폰문의" in intents:
        out += _coupon_decisions(order)
    return out


def _coupon_decisions(order):
    """취소·반품된 주문에 쓴 쿠폰의 복원 판단 (시점 = 클레임 접수 시각)"""
    claim = order.get("claim") or {}
    coupon = next((c for c in COUPONS if c["coupon_id"] == order.get("coupon_id")), None)
    if not coupon or claim.get("type") not in {"취소", "반품", "부분반품"}:
        return []
    full = claim["type"] != "부분반품"
    return [coupon_restore(order, coupon, full, _at(claim["requested_at"]), claim["type"])]


# ------------------------------------------------------------------ 정책 상수 ↔ 문서 일치 검사
# (문서 ID, 줄에 들어 있어야 할 키워드, 같은 줄에 있어야 할 표기)
DRIFT_CHECKS = [
    ("REF-001", "단순변심 반품은", f"{CHANGE_DAYS}일 이내"),
    ("REF-001", "왕복 배송비", won(ROUND_TRIP_FEE)),
    ("REF-001", "부분 반품: 반품 배송비", won(ONE_WAY_FEE)),
    ("REF-001", "하자·오배송은", f"{DEFECT_DAYS}일 이내"),
    ("REF-001", "상품별 개별 조건", "상품별 조건이 우선"),
    ("REF-003", "즉시 취소", "`결제완료`"),
    ("REF-003", "판매자 확인", "`상품준비중`"),
    ("REF-003", "취소할 수 없으며", "`배송중`"),
    ("REF-003", "명시적 의사 확인", "주문 취소"),
    ("REF-004", "신용/체크카드", REFUND_PERIOD["신용카드"]),
    ("REF-004", "계좌이체/무통장입금", REFUND_PERIOD["계좌이체"]),
    ("REF-004", "간편결제", REFUND_PERIOD["카카오페이"]),
    ("REF-005", "배송비는 전액", "회사 부담"),
    ("REF-006", "단순변심 교환", f"{EXCHANGE_DAYS}일 이내"),
    ("REF-006", "단순변심 교환", won(EXCHANGE_FEE)),
    ("REF-006", "주문당", f"{EXCHANGE_LIMIT}회"),
    ("REF-010", "품질 이상", "24시간"),
    ("REF-011", "설치배송 가전", "설치 완료 후 단순변심 반품 불가"),
    ("REF-015", "제작 착수 전", "결제완료"),
    ("REF-017", "부분 취소·반품", "안분"),
    ("REF-017", "최소 주문금액 미만", "전액"),
    ("REF-018", "카테고리 정책보다", "상품별 조건이 우선"),
    ("SHIP-001", "기본 배송비", won(BASE_SHIPPING_FEE)),
    ("SHIP-001", "무료배송입니다", f"{won(FREE_SHIPPING_MIN)} 이상"),
    ("SHIP-001", "부분 취소·반품", f"{won(FREE_SHIPPING_MIN)} 미만"),
    ("SHIP-005", "제주 지역", won(REGION_FEE["제주"])),
    ("SHIP-005", "도서산간 지역: 추가", won(REGION_FEE["도서산간"])),
    ("SHIP-005", "배송 소요 기간", REGION_EXTRA_DAYS),
    ("SHIP-006", "새벽배송 배송비", f"{won(DAWN_FREE_MIN)} 이상 무료"),
    ("SHIP-006", "새벽배송 배송비", won(DAWN_FEE)),
    ("SHIP-006", "취소할 수 있습니다", f"{DAWN_CANCEL_HOURS}시간"),
    ("SHIP-007", "상품가에 포함", "설치배송"),
    ("SHIP-008", "배송지 변경은", "`결제완료` 또는 `상품준비중`"),
    ("CPN-006", "고객 요청에 의한 취소", "보상 대상이 아닙니다"),
    ("CPN-010", "무료배송 쿠폰", "전체 취소 시에만"),
    ("CPN-010", "복원된 쿠폰", "연장되지 않습니다"),
    ("TOS-002", "마이페이지", "주소"),
]


def policy_drift(today=None, docs=POLICY_DOCS):
    """규칙 상수가 기대는 문서가 현재 유효(approved + 기간 내)하고, 본문에 같은 값이 있는지 검사. 반환: 문제 목록 (비면 정상)"""
    today = today or dt.date.today()
    by_id = {d["meta"]["doc_id"]: d for d in docs}
    problems = []
    for doc_id, keyword, expected in DRIFT_CHECKS:
        doc = by_id.get(doc_id)
        if doc is None or not is_active(doc["meta"], today):
            problems.append(f"{doc_id}: 문서 없음 또는 유효하지 않음")
            continue
        lines = [l for l in re.sub(r"\*\*", "", doc["text"]).splitlines() if keyword in l]
        if not any(expected in l for l in lines):
            problems.append(f"{doc_id}: '{keyword}' 줄에 '{expected}' 없음")
    return problems
