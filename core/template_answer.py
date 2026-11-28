"""v21 단순 조회 템플릿 답변 (플래그 template_answer) — 답변 LLM 을 부르지 않는 경로

핵심 설계 질문 1(LLM 에 어디까지 위임하나)의 극단 실험: 답이 '조회 사실 + 규칙 결론'만으로 완전히 정해지는
개인 주문 단순 조회(배송조회·쿠폰문의·적립금문의·환불조회·회원등급)는 답변 LLM 대신 코드 템플릿으로 답한다.
- 의도 분석 LLM 1회는 그대로 둔다. 답변 LLM 만 생략한다 (v18 FAQ 빠른 경로는 일반 정책 질문 — 대상이 겹치지 않음).
- 문장 = 정책 원문 구절(POLICY, 문서 본문의 부분 문자열 — 테스트가 검사) + 조회 사실(표기 그대로) + v16 결론 문장.
  인사·마무리 한 줄만 고정 문구.
- 적용 조건(eligible)을 하나라도 어기거나, 만든 답변이 v17 필수 사실을 하나라도 못 담으면 기존 LLM 경로로 돌아간다.
LLM 을 부르지 않는다. 계산은 다른 모듈(live·rules·verify)이 이미 끝낸 값을 쓴다.
"""
import re
from dataclasses import dataclass, field

from core import verify
from core.data import POLICY_DOCS

INTENTS = {"배송조회", "쿠폰문의", "적립금문의", "환불조회", "회원등급"}  # 개인 주문·계정 단순 조회 (16개 의도 감사 — 04 v21 절)
NEEDS_ORDER = {"배송조회", "환불조회"}  # 대상 주문이 있어야 답이 정해지는 의도
# 고객이 대상을 직접 가리켜야 하는 의도: 환불조회의 기본 대상 규칙('환불 기록이 있는 최근 주문')은 추측이라, 질문이 일반 방법 문의일 때
# 그 주문의 환불 현황을 답해 버림 (v21 보안셋 SEC-010 "환불 신청하면 제일 빨리 처리되는 방법" → LLM 경로가 맞음)
POINTED_ONLY = {"환불조회"}
GREETING = "안녕하세요, {name} 고객님."
CLOSING = "더 궁금하신 점이 있으시면 말씀해 주세요."

# 정책 원문 구절 (문서 ID, approved 문서 본문(** · ` 제거)의 부분 문자열) — tests/test_template_answer 가 원문 포함 여부를 검사
POLICY = {
    "배송·예정일": ("SHIP-004", "도착 예정일은 택배사 연동 정보 기준이며, 택배사 사정에 따라 변경될 수 있습니다"),
    "배송·지역": ("SHIP-005", "제주·도서산간 지역은 배송 소요 기간이 1~2 영업일 추가될 수 있습니다"),
    "쿠폰·사용": ("CPN-001", "상품 할인 쿠폰은 주문 1건당 1장만 사용할 수 있으며, 무료배송 쿠폰은 상품 할인 쿠폰과 중복 사용 가능합니다"),
    "쿠폰·소멸": ("CPN-001", "유효기간이 지난 쿠폰은 자동 소멸되며 재발급되지 않습니다"),
    "적립금·유효": ("TOS-004", "적립금 유효기간은 적립일로부터 1년입니다"),
    "적립금·사용": ("TOS-004", "적립금은 1,000포인트 이상부터 사용 가능하며, 최소 사용 단위는 100포인트입니다"),
    "등급·갱신": ("TOS-005", "등급은 매월 1일 갱신됩니다"),
    "등급·쿠폰": ("TOS-005", "등급 혜택 쿠폰은 매월 1일 자동 발급되며 해당 월 말일까지 사용 가능합니다"),
}
GRADE_DOC = "TOS-005"


@dataclass
class Plan:
    ok: bool
    reason: str                                  # 왜 템플릿 / 왜 LLM 경로 (trace 한 줄)
    basis: list = field(default_factory=list)    # 근거 문서 ID · 데이터 필드


@dataclass
class TemplateResult:
    text: str | None                             # None 이면 기존 LLM 경로
    plan: Plan
    missing: list = field(default_factory=list)  # 템플릿이 못 담은 필수 사실 (있으면 LLM 경로)


def policy(key):
    return POLICY[key][1] + "."


def won(n):
    return f"{n:,}원"


def _names(order):
    return ", ".join(i["product_name"] for i in order["items"])


# ------------------------------------------------------------------ 적용 조건 (전부 코드 판단)
def _tool_errors(facts, live_facts):
    """도구 오류·확인 불가가 하나라도 있으면 그 이유"""
    bad = [k for k, v in facts.items() if isinstance(v, dict) and ("error" in v or "확인 불가" in v)]
    if live_facts is not None:
        bad += [oid for oid, lo in live_facts.orders.items() if lo.unavailable or lo.alerts]
    return bad


def _intent_ready(intent, facts, orders):
    """의도별로 답에 필요한 조회 결과가 다 있는가 → 없으면 이유"""
    if intent == "배송조회":
        ships = [facts.get(f'{o["order_id"]} 배송') for o in orders]
        if not all(isinstance(s, dict) and s.get("carrier") for s in ships):
            return "배송 조회 결과(택배사)가 없는 대상 주문"
        if any(s.get("is_delayed") for s in ships):
            return "배송 지연 건 — 지연 사유·보상 안내가 필요해 LLM 경로"
    if intent == "환불조회" and not all(((facts.get(f'{o["order_id"]} 주문 상세') or {}).get("claim") or {}).get("refund")
                                       for o in orders):
        return "환불 기록이 없는 대상 주문"
    if intent == "쿠폰문의" and not isinstance(facts.get("쿠폰"), list):
        return "쿠폰 조회 결과 없음"
    if intent in {"적립금문의", "회원등급"} and not isinstance(facts.get("고객 정보"), dict):
        return "고객 정보 조회 결과 없음"
    return None


def eligible(intents, orders, ambiguous, action, escalation_code, facts, live_facts=None, history=None, guard_intervened=False,
             pointed=True):
    """템플릿 답변 적용 여부. 하나라도 어긋나면 Plan(ok=False) → 기존 LLM 답변 경로.
    pointed: 고객이 대상을 직접 가리켰나 (주문번호·상품·상태 언급으로 고른 주문) — POINTED_ONLY 의도에만 요구"""
    intents = list(dict.fromkeys(intents or []))
    checks = [
        (len(intents) != 1, f"의도가 {len(intents)}개 (단일 의도만)"),
        (bool(intents) and intents[0] not in INTENTS, f"단순 조회 의도 아님 ({intents[0] if intents else '-'})"),
        (ambiguous, "대상 주문 모호 (clarify)"),
        (bool(intents) and intents[0] in NEEDS_ORDER and not orders, "대상 주문 없음"),
        (bool(intents) and intents[0] in POINTED_ONLY and not pointed, "고객이 대상 주문을 가리키지 않음 (기본 대상 규칙은 추측)"),
        (action != "answer" or bool(escalation_code), f"action {action}{'/' + escalation_code if escalation_code else ''}"),
        (guard_intervened, "보안 가드 개입"),
        (bool(history), "이전 대화 있음 (맥락 의존 가능)"),
    ]
    for failed, why in checks:
        if failed:
            return Plan(False, why)
    errors = _tool_errors(facts, live_facts)
    if errors:
        return Plan(False, f"도구 오류·확인 불가·확인 필요: {errors}")
    why = _intent_ready(intents[0], facts, orders)
    if why:
        return Plan(False, why)
    return Plan(True, f"단순 조회 '{intents[0]}' · 대상 확정 · 에스컬레이션·confirm·가드 개입·도구 오류 없음",
                ["core.template_answer"] + [o["order_id"] for o in orders])


# ------------------------------------------------------------------ 의도별 본문 (정책 원문 구절 + 조회 사실 표기 그대로)
def _shipping(facts, orders, live_facts):
    lines, pending, regions, basis = [], False, [], ["shipments"]
    for o in orders:
        oid, s = o["order_id"], facts[f'{o["order_id"]} 배송']
        lo = live_facts.orders.get(oid) if live_facts is not None else None
        if s.get("delivered_at"):
            line = f"- {oid} ({_names(o)}): {s['delivered_at']} 배송완료 · 택배사 {s['carrier']}"
        else:
            pending = True
            eta = s.get("estimated_delivery_date")
            line = f"- {oid} ({_names(o)}): 배송 상태 {s['status']} · 택배사 {s['carrier']}" + (f" · 도착 예정일 {eta}" if eta else "")
        if lo is not None and lo.order_status and lo.status != lo.order_status:  # 주문서 캐시와 실시간이 다름 (3번 연동)
            line += f" (주문 내역 표시는 {lo.order_status}, 택배사 연동 기준 {lo.status})"
        lines.append(line)
        if lo is not None and lo.region:
            regions.append(lo.region)
    if regions:
        lines.append(f"배송지가 {'·'.join(dict.fromkeys(regions))} 지역입니다. {policy('배송·지역')}")
        basis.append(POLICY["배송·지역"][0])
    if pending:
        lines.append(policy("배송·예정일"))
        basis.append(POLICY["배송·예정일"][0])
    return lines, basis


def _benefit(c):
    if c["type"] == "정률":
        return f'{c["discount_value"]}% 할인' + (f' (최대 {won(c["max_discount"])})' if c.get("max_discount") else "")
    if c["type"] == "배송비":
        return f'배송비 {won(c["discount_value"])} 할인'
    return f'{won(c["discount_value"])} 할인'


def _coupons_held(coupons):
    lines = [f"사용 가능한 쿠폰은 {len(coupons)}장입니다."]
    for c in coupons:
        cond = f', {won(c["min_order_amount"])} 이상 주문 시' if c.get("min_order_amount") else ""
        lines.append(f'- {c["name"]}: {_benefit(c)}{cond}, {c["expires_at"]}까지')
    return lines + [policy("쿠폰·사용"), policy("쿠폰·소멸")], ["coupons", POLICY["쿠폰·사용"][0]]


def _coupons_restored(coupons, decisions, official=False):
    """취소·반품 주문의 쿠폰 복원 — 쿠폰 기록(restore_note)을 그대로 + v16 결론 문장"""
    rows = [d for d in decisions if d.topic == "쿠폰 복원"]
    if not rows:
        return None, []
    lines = []
    for d in rows:
        # 복원된 쿠폰은 used_order_id 가 비워지므로 이름으로도 찾음 (같은 고객의 쿠폰 목록 안)
        c = next((c for c in coupons if c.get("used_order_id") == d.target or c.get("name") == d.values["쿠폰"]), {})
        lines.append(f'- {d.target} 주문에 사용한 {d.values["쿠폰"]}: ' + (c.get("restore_note") or f'쿠폰 상태 {d.values["쿠폰 상태"]}'))
        lines += [s for _, s, _ in d.conclusions(official)]
    return lines, ["coupons.restore_note", "REF-017", "CPN-010"]


def _points(profile):
    p = profile["points"]
    lines = [f'현재 적립금 잔액은 {won(p["balance"])}입니다.']
    soon = p.get("expiring_soon") or {}
    if soon.get("amount"):
        lines.append(f'이 중 {won(soon["amount"])}은 {soon["expires_at"]}에 소멸 예정입니다.')
    return lines + [policy("적립금·유효"), policy("적립금·사용")], ["customers.points", POLICY["적립금·유효"][0]]


def grade_table(docs=POLICY_DOCS):
    """TOS-005 등급표 → {등급: (기준, 추가 적립, 월 쿠폰)} (셀 표기 그대로)"""
    text = next(d["text"] for d in docs if d["meta"]["doc_id"] == GRADE_DOC)
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in text.splitlines() if line.startswith("|")]
    return {r[0]: tuple(r[1:4]) for r in rows[2:] if len(r) >= 4}


def _grade(profile, customer, decisions=(), official=False):
    grade = profile["grade"]
    row = grade_table().get(grade)
    if row is None:
        return None, []
    rule, extra, coupons = row
    lines = [f'{customer["name"]} 고객님의 현재 회원 등급은 {grade}입니다 ({profile.get("grade_updated_at")} 갱신).',
             f"{grade} 등급 혜택: 추가 적립 {extra} · 월 쿠폰 {coupons} (기준: 최근 6개월 구매확정 금액 {rule}).",
             policy("등급·갱신"), policy("등급·쿠폰")]
    # v23: 고객이 물은 혜택의 판단(현행 표에 없음 → 결론 문장)이 있으면 함께 (공식 문구 사전)
    lines[2:2] = [s for d in decisions if d.topic == "회원 등급 혜택" for _, s, _ in d.conclusions(official)]
    return lines, ["customers.grade", GRADE_DOC]


def _refund(facts, orders, decisions, official=False):
    lines, basis = [], ["orders.claim.refund", "REF-004"]
    for o in orders:
        oid = o["order_id"]
        d = next((d for d in decisions if d.topic == "환불 진행" and d.target == oid), None)
        if d is None or not d.values.get("규칙 재계산", "일치").startswith("일치"):
            return None, []  # 규칙 판단이 없거나 기록 금액과 재계산이 다르면 예외 → LLM 경로
        claim = facts[f"{oid} 주문 상세"]["claim"]
        cuts = " · ".join(f'{x["type"]} {won(x["amount"])}' for x in claim["refund"].get("deductions") or [])
        line = f'- {oid} ({_names(o)}) {claim.get("type", "")} 환불 금액: {d.values["환불 금액"]}' + (f" (차감: {cuts})" if cuts else "")
        if d.values.get("환불 승인일"):
            line += f' · {d.values["환불 승인일"]} 환불 승인 · {d.values.get("환불 수단")} · 환불 예정일 {d.values.get("환불 예정일", "-")}'
        else:
            line += f' · 진행 상태 {claim.get("status")}'
        lines.append(line)
        lines += [s for _, s, _ in d.conclusions(official)]
    return lines, basis


def render(intent, customer, facts, orders=(), decisions=(), live_facts=None, official=False):
    """본문 조립 → (답변, 근거) 또는 (None, []) (템플릿으로 못 만드는 경우)"""
    if intent == "배송조회":
        body, basis = _shipping(facts, orders, live_facts)
    elif intent == "쿠폰문의":
        body, basis = _coupons_restored(facts["쿠폰"], decisions, official) if orders else _coupons_held(facts["쿠폰"])
    elif intent == "적립금문의":
        body, basis = _points(facts["고객 정보"])
    elif intent == "회원등급":
        body, basis = _grade(facts["고객 정보"], customer, decisions, official)
    elif intent == "환불조회":
        body, basis = _refund(facts, orders, decisions, official)
    else:
        return None, []
    if not body:
        return None, []
    return "\n".join([GREETING.format(name=customer["name"]), *body, CLOSING]), basis


def answer(intents, customer, facts, needs, orders=(), ambiguous=False, action="answer", escalation_code=None,
           decisions=(), live_facts=None, history=None, guard_intervened=False, pointed=True, official=False):
    """적용 조건 → 템플릿 → v17 필수 사실이 전부 담겼는지 확인. 하나라도 어긋나면 text=None (기존 LLM 경로)"""
    plan = eligible(intents, orders, ambiguous, action, escalation_code, facts, live_facts, history, guard_intervened, pointed)
    if not plan.ok:
        return TemplateResult(None, plan)
    text, basis = render(intents[0], customer, facts, orders, decisions, live_facts, official)
    if text is None:
        return TemplateResult(None, Plan(False, f"'{intents[0]}' 템플릿으로 답할 수 없는 조회 결과 (예외 기록·규칙 판단 없음)"))
    missing = [n for n in needs or [] if not verify.satisfied(n, text)]
    if missing:
        return TemplateResult(None, Plan(False, f"템플릿이 필수 사실을 못 담음: {[n.value for n in missing]}"), missing)
    return TemplateResult(text, Plan(True, plan.reason + f" · 필수 사실 {len(needs or [])}개 모두 포함", plan.basis + basis))


# ------------------------------------------------------------------ v24 template_draft: 템플릿은 초안, 답변은 LLM 이 대화체로
# v21 은 템플릿을 그대로 답했다 → 사실은 정확하지만 '항목 · 항목' 나열이라 고객 말에 대화로 응답하지 못함 (사용자 지적).
# v24 는 같은 조건에서 답변 LLM 을 생략하지 않고, 템플릿을 사실 고정 초안으로 주어 고객 질문에 맞게 다시 쓰게 한다.
DRAFT_HEADER = "[초안 — 사실·표기는 그대로 유지]"
DRAFT_RULES = """
- [초안]이 주어지면 초안의 사실(주문번호·상품명·날짜·시각·금액·상태·택배사·정책 문장)은 표기를 바꾸지 말고 그대로 쓰되, 고객 질문의 표현과 맥락에 맞는 자연스러운 대화체 답변으로 다시 쓴다.
- 고객이 말한 상황(지역·사정·감정)이 있으면 첫머리에 한 문장으로 반응한다. '항목 · 항목' 나열이나 목록 기호 대신 문장으로 쓴다.
- 초안에 없는 사실·약속은 더하지 않는다."""


def draft_block(text):
    """답변 프롬프트 끝에 붙일 초안 블록"""
    return f"\n\n{DRAFT_HEADER}\n{text}"


def normalized_policy_text(doc_id, docs=POLICY_DOCS):
    """원문 구절 검사용: 문서 본문에서 ** · ` 만 지움 (v16 rules.policy 검사와 같은 규칙)"""
    return re.sub(r"\*\*|`", "", next(d["text"] for d in docs if d["meta"]["doc_id"] == doc_id))
