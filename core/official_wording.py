"""v23 공식 고객 안내 문구 (플래그 official_wording) — 규칙 결론 문장의 근거를 '승인 정책 원문 + 게시중 FAQ 답변'으로

v16 결론 문장(rules.CANON 49개)은 승인 정책 원문만 인용했다. 회사가 고객에게 실제로 쓰는 공식 문구는 게시중 FAQ 답변에도 있다.
결론 유형마다 같은 결론을 말하는 FAQ 답변 구절이 있으면 FAQ(고객 대상 문체)를, 없으면 정책 원문을 쓴다 (조정기록 C18).

출처 규칙
- 정책: approved · 오늘 유효 · visibility 가 internal 이 아닌 문서 본문(** · ` 제거)의 부분 문자열
- FAQ: status=published · related_docs 가 모두 유효(위 정책 조건) · related_docs 가 결론의 근거 문서(구절 문서 + 그 조항이 직접 인용한 문서)와
  겹침 · 답변 원문의 부분 문자열
'같은 결론' 판정 (same_conclusion — 코드로 설명 가능)
- 수치(금액·일·시간·영업일·회)가 같고, 부정 표지(불가·없·않·못) 유무가 같고, 가능 표지(가능·할 수 있) 유무가 같고,
  결론 유형마다 정한 대상어(SUBJECTS)가 FAQ 문장 또는 그 FAQ 질문에 모두 있을 것
- 구절 모양: FAQ 의 한 문장 전체, 또는 '…하며,' 앞까지의 앞 절(템플릿이 '합니다'로 맺음), 또는 쉼표 뒤 마지막 절,
  또는 첫 낱말(상태)을 뺀 나머지(템플릿 자리 <주문 상태>가 채움)
- FAQ 구절이 정책 구절의 일부일 뿐이면(새 표현 없음) 정책 유지
confirm 확인 질문(확인 요청)은 바꾸지 않는다 (C18). LLM 을 부르지 않는다.
"""
import datetime as dt
import json
import re

from core import rules
from core.data import DATA, POLICY_DOCS
from core.search import is_active

TODAY = dt.date(2026, 11, 28)
FAQS = {f["faq_id"]: f for f in json.loads((DATA / "knowledge/faq.json").read_text(encoding="utf-8"))}
POLICY = {d["meta"]["doc_id"]: d for d in POLICY_DOCS}

QTY = re.compile(r"\d[\d,]*(?:~\d+)?\s?(?:영업일|시간|포인트|원|일|회|%|시)")
NEG = re.compile(r"불가|없|않|못")
CAN = re.compile(r"가능|할 수 있|수 있습니다|수 있으며")
_REF = re.compile(r"\(((?:REF|SHIP|CPN|TOS|MAN)-\d{3})\)")

# 결론 유형별 대상어 (구절마다 하나씩, '|' 는 그중 하나) — 같은 결론인지 볼 때 FAQ 쪽에 모두 있어야 함
SUBJECTS = {
    "취소·출고후": [("취소", "반품 절차")],
    "취소·주문제작": [("주문제작", "취소")],
    "취소·새벽": [("새벽배송|1시간", "취소")],
    "취소·결제완료": [("즉시 취소", "전액 환불")],
    "취소·상품준비중": [("판매자 확인", "출고")],
    "확인 요청": [()],
    "반품·신선": [("신선식품", "단순변심 반품")],
    "반품·냉동": [("냉동식품", "단순변심 반품")],
    "반품·임박": [("유통기한 임박", "단순변심 반품")],
    "반품·FinalSale": [("Final Sale", "단순변심 반품·교환")],
    "반품·주문제작": [("주문제작", "취소·반품")],
    "반품·설치가전": [("설치 완료", "가전", "단순변심 반품")],
    "반품·조립가구": [("조립·설치 완료", "단순변심 반품")],
    "반품·개봉가전": [("박스 실링|실링", "개봉", "단순변심 반품")],
    "반품·개봉뷰티": [("개봉", "사용", "단순변심 반품")],
    "반품·개봉도서": [("비닐 포장", "개봉", "반품")],
    "반품·개봉위생": [("위생상품", "포장 개봉", "단순변심 반품")],
    "반품·기한": [("단순변심 반품", "수령일|수령 후", "7일")],
    "반품·상품별": [("상품별 조건", "카테고리 정책")],
    "반품·하자": [("하자", "오배송", "30일", "회사가 부담|회사 부담")],
    "반품·신선하자": [("품질 이상", "24시간", "사진")],
    "반품·정책": [("단순변심 반품", "수령일|수령 후", "7일"), ("왕복 배송비", "6,000원", "고객 부담")],
    "교환·1회": [("교환", "주문당 1회")],
    "교환·FinalSale": [("Final Sale", "단순변심 반품·교환")],
    "교환·옵션만": [("교환", "옵션", "변경만")],
    "교환·다른상품": [("다른 상품", "반품 후 재주문")],
    "교환·품절": [("품절", "반품·환불로 처리")],
    "교환·기한": [("단순변심 교환", "7일", "6,000원")],
    "교환·상품별": [("상품별 조건", "카테고리 정책")],
    "교환·하자": [("하자", "30일", "교환")],
    "배송비·기준": [("기본 배송비", "3,000원"), ("30,000원 이상", "무료배송")],
    "배송비·기본": [("기본 배송비", "3,000원"), ("30,000원 이상", "무료배송")],
    "배송비·무료": [("30,000원 이상", "무료배송")],
    "배송비·지역": [("추가 배송비", "무료배송 조건", "별도"), ("1~2 영업일", "배송")],
    "배송비·새벽": [("새벽배송", "40,000원", "3,500원")],
    "배송비·설치": [("설치배송", "상품가에 포함")],
    "배송지·가능": [("결제완료", "상품준비중", "변경"), ("본인 인증", "마이페이지", "대리 변경")],
    "배송지·배송중": [("배송중", "택배사에 직접 요청")],
    "쿠폰·복원": [("전체 취소·반품", "유효기간", "복원"), ("복원", "유효기간", "연장")],
    "쿠폰·만료": [("전체 취소·반품", "유효기간", "복원되지 않")],
    "쿠폰·부분": [("부분 취소·반품", "복원되지 않", "상품 금액 비율")],
    "쿠폰·무료배송": [("무료배송 쿠폰", "전체 취소")],
    "환불·검수": [("검수 완료 후", "환불")],
    "환불·카드": [("카드", "3~5 영업일")],
    "환불·계좌": [("계좌", "1~2 영업일")],
    "환불·간편": [("간편결제", "1~3 영업일")],
    "환불·적립금": [("적립금", "즉시", "환불")],
    "환불·휴대폰": [("당월", "익월", "계좌")],
    "환불·안분": [("쿠폰 할인액", "상품 금액 비율", "차감")],
}

# 대체 사전: 키 → (바꾸는 정책 구절 번호들, [(FAQ ID, 구절)], 핵심 표기 [(FAQ ID, 표기)], 템플릿(없으면 v16 그대로))
#   번호들이 여럿이면 그 정책 구절들을 FAQ 구절 하나로 합친 것 (예: 배송비 기준 두 문장 → FAQ-002 한 문장)
_FS = "Final Sale 표시 상품은 단순변심 반품·교환이 불가"
_FAQ057 = ("FAQ-057", "상품 상세 및 시스템에 등록된 상품별 조건이 카테고리 정책보다 우선 적용됩니다")
_FAQ002 = ("FAQ-002", "기본 배송비는 3,000원이며, 쿠폰·적립금 차감 후 결제금액 30,000원 이상이면 무료배송입니다")
R = rules
REPLACEMENTS = {
    "취소·출고후": ((0,), [("FAQ-022", "상태에서는 취소가 불가합니다"), ("FAQ-022", "상품 수령 후 반품 절차를 이용해 주세요")],
                [("FAQ-022", "취소가 불가")], {R._ANY: "<주문 상태> <p1>. <p2>."}),
    "취소·상품준비중": ((0,), [("FAQ-021", "'상품준비중'은 취소 요청 후 판매자 확인(최대 1 영업일)을 거치며, 이미 출고된 경우 거절될 수 있습니다")],
                 [("FAQ-021", "판매자 확인")], {R._ANY: "<p1>."}),
    "반품·신선": ((0,), [("FAQ-043", "신선식품은 단순변심 반품이 불가합니다")], [("FAQ-043", "단순변심 반품이 불가")], None),
    "반품·냉동": ((0,), [("FAQ-044", "냉동식품은 단순변심 반품이 불가합니다")], [("FAQ-044", "단순변심 반품이 불가")], None),
    "반품·FinalSale": ((0,), [("FAQ-051", _FS)], [("FAQ-051", "단순변심 반품·교환이 불가")], {R._ANY: "<p1>합니다."}),
    "반품·설치가전": ((0,), [("FAQ-046", "설치 완료된 가전은 단순변심 반품이 불가합니다")], [("FAQ-046", "단순변심 반품이 불가")],
                {R._ANY: "<p1>."}),
    "반품·조립가구": ((0,), [("FAQ-048", "조립·설치 완료 후에는 단순변심 반품이 불가합니다")], [("FAQ-048", "단순변심 반품이 불가")], None),
    "반품·개봉가전": ((0,), [("FAQ-045", "박스 실링 개봉 시 단순변심 반품이 불가합니다")], [("FAQ-045", "개봉 시 단순변심 반품이 불가")], None),
    "반품·개봉뷰티": ((0,), [("FAQ-042", "개봉·사용한 화장품은 단순변심 반품이 불가합니다")], [("FAQ-042", "단순변심 반품이 불가")], None),
    "반품·개봉도서": ((0,), [("FAQ-049", "비닐 포장된 도서·음반은 개봉 시 반품이 불가합니다")], [("FAQ-049", "개봉 시 반품이 불가")], None),
    "반품·개봉위생": ((0,), [("FAQ-050", "위생상품은 포장 개봉 시 단순변심 반품이 불가")], [("FAQ-050", "포장 개봉 시 단순변심 반품이 불가")],
                {R._ANY: "<p1>합니다."}),
    "반품·기한": ((0,), [("FAQ-033", "단순변심 반품은 수령일로부터 7일 이내 신청 가능합니다")], [("FAQ-033", "7일 이내")], None),
    "반품·상품별": ((0,), [_FAQ057], [("FAQ-057", "상품별 조건")], None),
    "반품·정책": ((0,), [("FAQ-033", "단순변심 반품은 수령일로부터 7일 이내 신청 가능합니다")], [], None),
    "교환·FinalSale": ((0,), [("FAQ-051", _FS)], [("FAQ-051", "단순변심 반품·교환이 불가")], {R._ANY: "<p1>합니다."}),
    "교환·품절": ((0,), [("FAQ-062", "교환 옵션이 품절인 경우 반품·환불로 처리됩니다")], [("FAQ-062", "반품·환불로 처리")], None),
    "교환·상품별": ((0,), [_FAQ057], [("FAQ-057", "상품별 조건")], None),
    "배송비·기준": ((0, 1), [_FAQ002], [("FAQ-002", "30,000원 이상")], {R._ANY: "<p1>."}),
    "배송비·기본": ((0, 1), [_FAQ002], [("FAQ-002", "3,000원")], {R._ANY: "<p1> (결제 상품금액 <결제 상품금액>)."}),
    "배송비·지역": ((1,), [("FAQ-005", "배송 기간은 1~2 영업일 더 소요될 수 있습니다")], [],
                {R._ANY: "<배송 지역> 지역 추가 배송비 <지역 추가 배송비>: <p1>. <p2>."}),
    "배송비·새벽": ((0,), [("FAQ-009", "새벽배송은 40,000원 이상 무료, 미만 시 3,500원입니다")], [("FAQ-009", "40,000원 이상 무료")], None),
    "배송지·가능": ((0, ), [("FAQ-010", "주문 상태가 '결제완료' 또는 '상품준비중'일 때 마이페이지 > 주문상세에서 변경할 수 있습니다")],
                [("FAQ-010", "마이페이지")], None),
    "배송지·배송중": ((0,), [("FAQ-011", "배송중 상태에서는 A사에서 배송지를 변경할 수 없으며, 택배사에 직접 요청하셔야 합니다")],
                 [("FAQ-011", "택배사에 직접 요청")], None),
    "쿠폰·만료": ((0,), [("FAQ-052", "전체 취소·반품 시 쿠폰 유효기간이 남아 있으면 복원되고, 만료되었으면 복원되지 않습니다")],
               [("FAQ-052", "복원되지 않")], None),
    "환불·계좌": ((0,), [("FAQ-038", "환불 승인 후 1~2 영업일 내 결제 계좌로 환불됩니다")], [("FAQ-038", "1~2 영업일")],
               {R._ANY: "<p1> (환불 예정일 <환불 예정일>)."}),
    "환불·휴대폰": ((0,), [("FAQ-090", "결제 당월 취소 시 즉시 취소되며, 익월 이후에는 계좌로 1~2 영업일 내 환불됩니다")],
                [("FAQ-090", "1~2 영업일")], {R._ANY: "휴대폰 결제는 <p1>."}),
    "환불·적립금": ((0,), [("FAQ-037", "적립금은 즉시 환불됩니다")], [("FAQ-037", "즉시")], {R._ANY: "환불 승인 후 <p1>."}),
}
# 배송지·가능의 두 번째 구절(TOS-002)도 FAQ-083 이 같은 결론 — 구절 번호별로 따로 적용
EXTRA_REPLACEMENTS = {
    "배송지·가능": ((1,), [("FAQ-083", "개인정보 변경은 본인 인증 후 마이페이지에서만 가능하며, 상담 채널에서 대리 변경하지 않습니다")]),
}

# 자동 판정(same_conclusion)은 통과하지만 쓰지 않는 FAQ 문장 — 이유를 적는다 (테스트가 빠짐없이 적혔는지 검사)
MANUAL_REJECT = {
    "반품·신선하자": {"FAQ-043": "안내(명령)형 '접수해 주세요' — 기한 경과(불가) 판정에서도 쓰이는 결론이라 판정과 맞지 않음"},
    "반품·정책": {"FAQ-034": "조건 절 추가('결제 시 배송비를 이미 내셨다면 3,000원만 차감') — 원문 구절보다 조건이 넓음"},
}
KEEP_NOTES = {  # 유지된 유형의 대표 사유 (표에 씀). 자동 판정 결과(rejections)가 함께 나감
    "확인 요청": "confirm 질문 — 원문 근거 없는 예외라 바꾸지 않음 (C18)",
}

# ------------------------------------------------------------------ 50번째 결론 유형: 등급 혜택 없음 (메인 결정 · C18 이후)
# 규칙(일반화): 고객이 묻는 혜택이 현행 TOS-005 등급표의 '자기 등급' 행에 없으면 '없음'. 특정 등급을 코드에 두지 않는다.
# - 반품비 면제: 현행 표에 그런 열이 없음(폐기된 TOS-006 은 골드 면제 = 정보 충돌 함정) → FAQ-076 공식 문구
# - 그 외 혜택(무료배송 쿠폰·추가 적립·할인쿠폰): TOS-005 표 셀을 그대로 인용
GRADE_DOC = "TOS-005"
GRADE_KEY = "등급·혜택없음"
GRADE_FAQ = ("FAQ-076", "현재 등급별 반품 배송비 면제 혜택은 없습니다")
BENEFITS = {  # 혜택 → (질문 표지, 표에서 있는지 보는 함수)
    "반품비 면제": (re.compile(r"반품\s?(비|배송비|비용).{0,8}(면제|무료|공짜|안 ?내)|(면제|무료).{0,8}반품\s?(비|배송비|비용)"),
               lambda row: False),  # 현행 표 열은 기준·추가 적립·월 쿠폰뿐
    "무료배송 쿠폰": (re.compile(r"무료\s?배송(?!.{0,4}반품)"), lambda row: "무료배송 쿠폰" in row[2]),
    "추가 적립": (re.compile(r"추가\s?적립|적립.{0,4}(더|추가)"), lambda row: row[1] not in {"0%", ""}),
    "할인쿠폰": (re.compile(r"할인\s?쿠폰"), lambda row: "할인쿠폰" in row[2]),
}


def grade_table():
    """TOS-005 등급표 → {등급: (기준, 추가 적립, 월 쿠폰)} (셀 표기 그대로, 현행 approved 문서만)"""
    assert policy_ok(GRADE_DOC)
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in policy_text(GRADE_DOC).splitlines()
            if line.startswith("|")]
    return {r[0]: tuple(r[1:4]) for r in rows[2:] if len(r) >= 4}


def asked_benefits(query):
    """질문이 묻는 등급 혜택 (결정론 표지). 반품비 면제를 무료배송보다 먼저 봄 ('반품비 무료' ≠ 무료배송)"""
    found = [name for name, (pattern, _) in BENEFITS.items() if pattern.search(query or "")]
    return ["반품비 면제"] if "반품비 면제" in found else found


def grade_benefit(grade, benefit):
    """등급 혜택 판단 → rules.Decision. 표에 없으면 '불가'(없음) + 결론 문장 키, 있으면 '안내'(표 셀 그대로, 결론 문장 없음)"""
    row = grade_table().get(grade)
    if row is None or benefit not in BENEFITS:
        return rules.Decision("회원 등급 혜택", grade or "-", rules.AMBIGUOUS, "등급표에 없는 등급·혜택 — 판단하지 않음", [GRADE_DOC])
    rule, extra, coupons = row
    values = {"등급": grade, "혜택": benefit, "추가 적립": extra, "월 쿠폰": coupons, "기준": rule}
    refs = [GRADE_DOC, "customers.grade"] + ([GRADE_FAQ[0]] if benefit == "반품비 면제" else [])
    if BENEFITS[benefit][1](row):
        return rules.Decision("회원 등급 혜택", grade, rules.INFO, f"현행 {grade} 등급 혜택에 {benefit} 있음 (TOS-005)", refs, values)
    # 필수 표기는 결론 문장 하나(셀은 문장 안에 있음) — 표 셀을 따로 강제하면 같은 내용이 템플릿 보정으로 두 번 붙음
    d = rules.Decision("회원 등급 혜택", grade, rules.IMPOSSIBLE, f"현행 {grade} 등급 혜택에 {benefit} 없음 (TOS-005 · 폐기된 TOS-006 은 쓰지 않음)",
                       refs, values)
    d.canon = (GRADE_KEY,)
    return d


def _grade_entry(values):
    """50번째 유형의 구절: 반품비 면제는 FAQ-076, 그 외 혜택은 그 등급의 TOS-005 표 셀 (부분 문자열 검사 대상)"""
    if (values or {}).get("혜택") == "반품비 면제":
        return ((GRADE_FAQ,), (("FAQ-076", "면제 혜택은 없"),),
                {rules._ANY: "<p1> (현행 <등급> 등급 혜택: 추가 적립 <추가 적립> · 월 쿠폰 <월 쿠폰>)."})
    cells = ((GRADE_DOC, values.get("추가 적립", "")), (GRADE_DOC, values.get("월 쿠폰", "")))
    return (cells, cells, {rules._ANY: "<혜택>: 현행 <등급> 등급 혜택(추가 적립 <p1> · 월 쿠폰 <p2>)에 없음 (TOS-005)."})


# ------------------------------------------------------------------ 출처 조건
def policy_text(doc_id):
    return re.sub(r"\*\*|`", "", POLICY[doc_id]["text"])


def policy_ok(doc_id, today=TODAY):
    meta = (POLICY.get(doc_id) or {}).get("meta") or {}
    return bool(meta) and is_active(meta, today) and meta.get("visibility") != "internal"


def faq_ok(faq, today=TODAY):
    docs = faq.get("related_docs") or []
    return faq.get("status") == "published" and bool(docs) and all(policy_ok(d, today) for d in docs)


def source_text(src):
    return FAQS[src]["answer"] if src.startswith("FAQ-") else policy_text(src)


def key_docs(key):
    """결론의 근거 문서 = 구절 문서 + 그 구절이 있는 조항이 직접 인용한 문서 (예: REF-003 5항 '(REF-015)')"""
    docs = set()
    for doc_id, text in rules.CANON[key][0]:
        docs.add(doc_id)
        line = next((l for l in policy_text(doc_id).splitlines() if text in l), "")
        docs |= set(_REF.findall(line))
    return docs


# ------------------------------------------------------------------ 같은 결론 판정
def signature(text):
    return (frozenset(q.replace(" ", "") for q in QTY.findall(text)), bool(NEG.search(text)), bool(CAN.search(text)))


def has_subjects(subjects, text):
    return all(any(alt in text for alt in term.split("|")) for term in subjects)


def same_conclusion(policy_phrase, faq_phrase, subjects, context=""):
    """수치·부정·가능 표지가 같고 대상어가 FAQ 문장(+질문)에 모두 있으면 같은 결론"""
    return signature(policy_phrase) == signature(faq_phrase) and has_subjects(subjects, f"{faq_phrase} {context}")


def sentences(answer):
    return [s.strip().rstrip(".") for s in re.split(r"(?<=\.)\s+", answer) if s.strip()]


def fragment_ok(faq_id, fragment):
    """구절 모양 검사: 문장 전체 · '…하며,' 앞 절 · 쉼표 뒤 마지막 절 · 첫 낱말(상태)을 뺀 나머지"""
    for s in sentences(FAQS[faq_id]["answer"]):
        if fragment == s or s.startswith(fragment + "하며,") or (", " + fragment) in s and s.endswith(fragment):
            return True
        if " " in s and s.split(" ", 1)[1] == fragment:
            return True
    return False


# ------------------------------------------------------------------ 결과 사전
def _merged(key):
    """키의 실제 사용 구절·핵심 표기·템플릿 (대체가 없으면 v16 그대로)"""
    phrases, cores, templates = rules.CANON[key]
    if key not in REPLACEMENTS:
        return phrases, cores, templates
    idx, faq_phrases, faq_cores, tpl = REPLACEMENTS[key]
    out = [p for i, p in enumerate(phrases) if i not in idx]
    out[min(idx):min(idx)] = faq_phrases
    if key in EXTRA_REPLACEMENTS:
        e_idx, e_phrases = EXTRA_REPLACEMENTS[key]
        out = [p for i, p in enumerate(out) if i not in e_idx]
        out[min(e_idx):min(e_idx)] = e_phrases
    return tuple(out), tuple(faq_cores) + tuple(cores), tpl or templates


def entry(key, values=None):
    """(구절들, 핵심 표기들, 템플릿) — v16 CANON 과 같은 모양. 핵심 표기는 FAQ·정책 공식 표기 둘 다 허용.
    50번째 유형(등급 혜택 없음)은 판단 값(어떤 혜택·어느 등급)에 따라 구절이 정해짐"""
    return _grade_entry(values or {"혜택": "반품비 면제"}) if key == GRADE_KEY else _merged(key)


TYPES = list(rules.CANON) + [GRADE_KEY]  # 50개 결론 유형


def conclusion(key, verdict, values, extra=None):
    """rules.conclusion 과 같은 조립 규칙 — 구절만 공식 문구 사전에서"""
    phrases, cores, templates = entry(key, values)
    tpl = templates.get(verdict) or templates.get(rules._ANY) or "<p1>."
    slots = {**(values or {}), **(extra or {}), **{f"p{i + 1}": text for i, (_, text) in enumerate(phrases)}}
    if any(not slots.get(name) for name in rules._SLOT.findall(tpl)):
        tpl = " ".join(f"<p{i + 1}>." for i in range(len(phrases)))
    sentence = rules._SLOT.sub(lambda m: str(slots[m.group(1)]), tpl)
    return key, sentence, (sentence, *dict.fromkeys(text for _, text in cores))


def conclusions(decision):
    return [conclusion(k, decision.verdict, decision.values) for k in decision.canon if k in rules.CANON or k == GRADE_KEY]


def conclusion_items(decisions, confirm=False):
    """rules.conclusion_items 와 같은 모양 — v23 에서 workflow 가 이것으로 바꿔 부름. confirm 질문은 v16 그대로"""
    out, seen = [], set()
    for d in decisions:
        for _, sentence, alts in conclusions(d):
            if sentence not in seen:
                seen.add(sentence)
                out.append((f"{d.topic} 판단 ({d.target})", "결론", sentence, alts))
    if confirm:
        out += [i for i in rules.conclusion_items(decisions, confirm=True) if i[1] == "확인 질문"]
    return out


def fact(decision):
    """Decision.fact(canonical=True) 와 같은 모양 — '결론 문장'만 공식 문구로"""
    d = decision.fact()
    if decision.canon:
        d["결론 문장"] = [s for _, s, _ in conclusions(decision)]
    return d


# ------------------------------------------------------------------ 감사 (테스트·문서 표)
def candidates(key, phrase_index):
    """결론 근거 문서와 겹치는 게시중·유효 FAQ 의 문장들 → [(FAQ ID, 문장, 질문)]"""
    docs = key_docs(key)
    return [(fid, s, f["question"]) for fid, f in FAQS.items() if faq_ok(f) and docs & set(f.get("related_docs") or [])
            for s in sentences(f["answer"])]


def rejections(key):
    """유지된 구절마다 자동 판정 결과: 통과 후보(쓰지 않으면 MANUAL_REJECT 에 이유가 있어야 함)와 대표 불일치 사유"""
    phrases = rules.CANON[key][0]
    replaced = set(REPLACEMENTS.get(key, ((),))[0]) | set(EXTRA_REPLACEMENTS.get(key, ((),))[0])
    out = []
    for i, (_, text) in enumerate(phrases):
        if i in replaced or key in rules.CANON_EXCEPTIONS:
            continue
        subjects = SUBJECTS[key][i]
        passing, scored = [], {}
        for fid, s, q in candidates(key, i):
            hit = has_subjects(subjects, f"{s} {q}")
            if s in text:
                reason = "FAQ 문장이 정책 구절의 일부 (새 표현 없음)"
            elif same_conclusion(text, s, subjects, q):
                passing.append((fid, s))
                continue
            else:
                ps, fs = signature(text), signature(s)
                reason = ("수치가 다름" if ps[0] != fs[0] else "부정 표지가 다름" if ps[1] != fs[1] else
                          "가능 표지가 다름 (판정이 섞임)" if ps[2] != fs[2] else "대상어가 다름")
            if fid not in scored or (hit, s in text) > scored[fid][0]:  # 같은 FAQ 의 여러 문장 중 대상어가 맞는 문장의 사유를 대표로
                scored[fid] = ((hit, s in text), reason)
        why = {fid: r for fid, (_, r) in sorted(scored.items(), key=lambda kv: kv[1][0], reverse=True)}
        out.append((i, passing, why))
    return out


def problems():
    """사전 검사 → 문제 목록 (비면 정상): 출처 조건 · 부분 문자열 · 구절 모양 · 같은 결론 · 유지 유형의 놓친 후보"""
    bad = []
    for key in rules.CANON:
        phrases, cores, _ = entry(key)
        for src, text in list(phrases) + [c for c in cores if c[0]]:
            ok = faq_ok(FAQS[src]) if src.startswith("FAQ-") else policy_ok(src)
            if not ok or text not in source_text(src):
                bad.append(f"{key}: 출처 조건·원문 불일치 {src} '{text}'")
            if src.startswith("FAQ-") and not key_docs(key) & set(FAQS[src].get("related_docs") or []):
                bad.append(f"{key}: {src} 가 결론 근거 문서({sorted(key_docs(key))})와 무관")
    for key, (idx, faq_phrases, _, _) in REPLACEMENTS.items():
        policy_joined = " ".join(rules.CANON[key][0][i][1] for i in idx)
        faq_joined = " ".join(t for _, t in faq_phrases)
        subjects = tuple(t for i in idx for t in SUBJECTS[key][i])
        context = " ".join(FAQS[f]["question"] for f, _ in faq_phrases)
        if not same_conclusion(policy_joined, faq_joined, subjects, context):
            bad.append(f"{key}: 같은 결론 아님 — 정책 {signature(policy_joined)} / FAQ {signature(faq_joined)}")
        bad += [f"{key}: 구절 모양 {f} '{t}'" for f, t in faq_phrases if not fragment_ok(f, t)]
    for key, rows in ((k, rejections(k)) for k in rules.CANON):
        for i, passing, _ in rows:
            for fid, s in passing:
                if fid not in MANUAL_REJECT.get(key, {}):
                    bad.append(f"{key}[{i}]: 같은 결론인 FAQ 가 있는데 유지 — {fid} '{s}' (대체하거나 MANUAL_REJECT 에 이유)")
    bad += grade_problems()
    return bad


def grade_problems():
    """50번째 유형 검사: FAQ-076·TOS-005 출처 조건, 등급×혜택 전부의 결론 구절이 원문 부분 문자열인지"""
    bad = []
    if not (faq_ok(FAQS[GRADE_FAQ[0]]) and GRADE_FAQ[1] in source_text(GRADE_FAQ[0]) and policy_ok(GRADE_DOC)):
        bad.append(f"{GRADE_KEY}: 출처 조건·원문 불일치")
    if not {GRADE_DOC, "REF-001"} & set(FAQS[GRADE_FAQ[0]].get("related_docs") or []):
        bad.append(f"{GRADE_KEY}: FAQ-076 이 등급·반품 문서와 무관")
    for grade in grade_table():
        for benefit in BENEFITS:
            d = grade_benefit(grade, benefit)
            for _, sentence, _ in conclusions(d):
                phrases, _, _ = entry(GRADE_KEY, d.values)
                if not all(text and text in source_text(src) and text in sentence for src, text in phrases):
                    bad.append(f"{GRADE_KEY}: {grade}·{benefit} 구절 불일치 {phrases}")
    return bad


def table():
    """문서용 표 행: (키, 결정, 사용 구절 출처·문구, 사유)"""
    rows = []
    for key in rules.CANON:
        phrases, _, _ = entry(key)
        used = " / ".join(f"{src} \"{text}\"" for src, text in phrases)
        if key in rules.CANON_EXCEPTIONS:
            rows.append((key, "유지", used, KEEP_NOTES[key]))
            continue
        reasons = []
        for i, passing, why in rejections(key):
            reasons += [f"{fid}: {MANUAL_REJECT[key][fid]}" for fid, _ in passing if fid in MANUAL_REJECT.get(key, {})]
            reasons += [f"{fid}: {w}" for fid, w in why.items()]
        if key in REPLACEMENTS:
            part = "대체" if len(phrases) == len([p for p in phrases if p[0].startswith("FAQ-")]) else "부분 대체"
            rows.append((key, part, used, "; ".join(reasons[:2]) if part == "부분 대체" else "같은 결론의 게시중 FAQ 문구"))
        else:
            rows.append((key, "유지", used, "; ".join(reasons[:3]) or "결론 근거 문서와 연결된 게시중 FAQ 없음"))
    rows.append((GRADE_KEY, "추가 (50번째)", f'{GRADE_FAQ[0]} "{GRADE_FAQ[1]}" (반품비 면제) / {GRADE_DOC} 등급표 셀 그대로 (그 외 혜택)',
                 "묻는 혜택이 현행 TOS-005 자기 등급 행에 없으면 없음 — 폐기된 TOS-006(골드 반품비 면제)은 출처 아님"))
    return rows
