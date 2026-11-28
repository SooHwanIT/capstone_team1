"""답변 신뢰성 검증 — 데이터 정합성 · 할루시네이션 · 예외 상황 (플래그 fact_guard)

workflow 의 ④ 답변 생성 앞뒤에 함수 호출 몇 줄로 붙는다. 이 파일의 함수는 모두 결정론(LLM 호출 없음).

- required_items()   필수 사실의 단일 출처 (조정기록 C2): 조회 결과 + 4번 Decision.required() + 2번 의도별 체크리스트
- required_facts()   v8 형식(표기 목록) 호환. 날짜+시각을 공백으로 잘라 '11월'만 남던 버그 수정
- required_hint()    생성 '전에' 필수 사실을 프롬프트에 알려 줌 (7번 perf.required_hint 를 이 단계로 옮김)
- check_answer()     답변 ↔ 근거(조회 결과 · approved 문서) 양방향 대조 → 문제 목록 + 이유
- patch_missing()    누락 사실을 템플릿 문장으로 덧붙임 (재작성 LLM 호출 대신)
- strip_risky()      재작성 후에도 남은 위험 문장을 지우고 안전 문장으로 대체
- escalation_check() MAN-001 E01~E11 중 시스템 값 · 문장 신호로 판단 가능한 것 (v7 escalation_code 확장)
- error_guidance()   도구 오류(NOT_FOUND·FORBIDDEN·NO_SHIPMENT 등)별 안전 안내 문장
- decide_action()    action 우선순위 (조정기록 C7): 긴급 escalate > clarify > 그 외 escalate > confirm > answer
범위 밖 판단·고정 거절은 6번(core/guard.py) 소관 — 이 모듈은 하지 않는다 (C6).
"""
import datetime as dt
import json
import re
from dataclasses import dataclass, field
from typing import NamedTuple

from core.tools import URGENT  # 긴급 코드 E01·E02·E08 (MAN-002 3항) — 운영 시간 판단과 같은 출처

WEEKDAYS = "월화수목금토일"

# ------------------------------------------------------------------ 공통: 문장 · 정규식

SENT_SPLIT = re.compile(r"(?<=[.!?。])\s+|\n+")
ORDER_RE = re.compile(r"ORD-\d{8}-\d{4}")
ID_RES = {"주문번호": ORDER_RE, "쿠폰ID": re.compile(r"CP-\d{5}"), "상품ID": re.compile(r"(?<![A-Za-z0-9-])P\d{3}(?!\d)"),
          "운송장": re.compile(r"(?<![\d-])\d{10,14}(?![\d-])")}
DATE_RE = re.compile(r"(?:\d{4}\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일|\d{4}-(\d{2})-(\d{2})")
CLOCK_RE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
KTIME_RE = re.compile(r"(오전|오후|밤|새벽|저녁|낮|아침)?\s*(\d{1,2})\s*시(?!간)(?:\s*(\d{1,2})\s*분)?")
MONEY_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)\s*(만|천)?\s*원")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|퍼센트)")
DUR_RE = re.compile(r"(\d+)(?:\s*~\s*(\d+))?\s*(영업일|시간|개월|일|주(?!문)|회)")
PM = {"오후": 12, "밤": 12, "저녁": 12}  # 12를 더하는 표현 (12시 이상이면 그대로)


def sentences(text):
    return [s.strip() for s in SENT_SPLIT.split(text or "") if s.strip()]


def _mask(text, *patterns):
    for p in patterns:
        text = p.sub(" ", text)
    return text


def extract_claims(text):
    """문장에서 검증할 수 있는 사실 표현을 뽑아 정규화 — 답변과 근거 양쪽에 같은 함수를 씀"""
    text = text or ""
    claims = {k: set(p.findall(text)) for k, p in ID_RES.items()}
    claims["날짜"] = {(int(m[0] or m[2]), int(m[1] or m[3])) for m in DATE_RE.findall(text)}
    times = {f"{int(h):02d}:{m}" for h, m in CLOCK_RE.findall(text)}
    for ampm, h, m in KTIME_RE.findall(_mask(text, DATE_RE)):
        h = int(h) + (PM.get(ampm, 0) if int(h) < 12 else 0)
        times.add(f"{h:02d}:{int(m or 0):02d}" if ampm else f"?{h % 12:02d}:{int(m or 0):02d}")  # ?: 오전/오후 불명
    claims["시각"] = times
    rest = _mask(text, DATE_RE, CLOCK_RE, KTIME_RE)
    claims["금액"] = {int(n.replace(",", "")) * {"만": 10000, "천": 1000}.get(u, 1) for n, u in MONEY_RE.findall(rest)}
    claims["비율"] = {float(n) for n in PCT_RE.findall(rest)}
    rest = _mask(rest, MONEY_RE, PCT_RE)
    claims["기간"] = {(u, f"{a}~{b}" if b else a) for a, b, u in DUR_RE.findall(rest)}
    return claims


# ------------------------------------------------------------------ 근거(evidence) 만들기

def _walk(obj, key=""):
    """조회 결과의 (키, 값) 쌍을 모두 펼침"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)
    else:
        yield key, obj


FACT_KEYS = {"list_orders": lambda a: "주문 목록", "get_order": lambda a: f'{a.get("order_id")} 주문 상세',
             "get_shipment": lambda a: f'{a.get("order_id")} 배송', "get_return_conditions": lambda a: f'{a.get("product_id")} 반품 조건',
             "list_coupons": lambda a: "쿠폰", "get_customer_profile": lambda a: "고객 정보", "escalate_to_agent": lambda a: "상담원 연결"}


def facts_from_tool_calls(tool_calls):
    """res.tool_calls({tool, args, result}) → workflow 의 facts 와 같은 모양 + 검색 문서. 채점·실패 분석에서 재사용"""
    facts, docs = {}, []
    for t in tool_calls:
        if t["tool"] == "search_knowledge":
            docs = t.get("result") or []
        elif t["tool"] in FACT_KEYS:
            facts[FACT_KEYS[t["tool"]](t["args"])] = t.get("result")
    return facts, docs


def usable_docs(docs):
    """고객 안내 근거로 쓸 수 있는 문서만 (status approved). status 가 없으면 통과"""
    return [d for d in docs or [] if d.get("status", "approved") == "approved"]


def build_evidence(facts, docs, query="", history=None, now=None):
    """근거 묶음: 조회 결과 + approved 문서 + 현재 시각 + 고객이 직접 말한 표현(되받아 말하기 허용)"""
    facts_text = json.dumps(facts, ensure_ascii=False, default=str)
    said = " ".join([query] + [m["content"] for m in history or [] if m.get("role") == "user"])
    now_text = f"{now.month}월 {now.day}일 {now:%H:%M}" if now else ""
    ev = extract_claims(" ".join([facts_text, *(d.get("text", "") for d in usable_docs(docs)), said, now_text]))
    for key, val in _walk(facts):  # 숫자 필드는 표기 없이 들어 있음 (amount: 2000, *_days: 7)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            ev["금액"].add(int(val))
            ev["비율"].add(float(val))
            if key.endswith("_days"):
                ev["기간"] |= {("일", str(val)), ("영업일", str(val))} if "business" in key else {("일", str(val))}
            if key.endswith("_hours"):
                ev["기간"].add(("시간", str(val)))
    return ev


def _time_ok(t, ev_times):
    if not t.startswith("?"):
        return t in ev_times
    h, m = int(t[1:3]), t[4:]
    return f"{h:02d}:{m}" in ev_times or f"{h + 12:02d}:{m}" in ev_times


def unsupported_claims(answer, evidence):
    """답변에 나온 수치·날짜·ID 중 근거에 없는 것 (역방향 검증)"""
    out = []
    for kind, vals in extract_claims(answer).items():
        for v in sorted(vals, key=str):
            ok = _time_ok(v, evidence["시각"]) if kind == "시각" else v in evidence[kind]
            if not ok:
                out.append((kind, _show(kind, v)))
    return out


def _show(kind, v):
    if kind == "날짜":
        return f"{v[0]}월 {v[1]}일"
    if kind == "금액":
        return f"{v:,}원"
    if kind == "비율":
        return f"{v:g}%"
    if kind == "기간":
        return f"{v[1]}{v[0]}"
    return str(v).lstrip("?")


# ------------------------------------------------------------------ 있어야 할 사실 (v8 확장)

PROGRESS = {"결제완료": 0, "상품준비중": 0, "출고전": 0, "배송중": 1, "배송지연": 1, "배송완료": 2, "구매확정": 2}


def split_when(value):
    """'11월 17일(화) 15:20' → ('11월 17일(화)', '15:20'). v8 의 split(' ')[0] 은 '11월'만 남기는 버그가 있었음"""
    if not isinstance(value, str):
        return None, None
    m = re.match(r"(\d{1,2}월 \d{1,2}일\([월화수목금토일]\))(?:\s+(\d{2}:\d{2}))?", value)
    return (m.group(1), m.group(2)) if m else (value, None)


def order_statuses(facts):
    """주문 목록·주문 상세에 기록된 주문 상태 {주문번호: 상태}"""
    out = {o["order_id"]: o["status"] for o in facts.get("주문 목록") or [] if isinstance(o, dict) and "status" in o}
    for key, val in facts.items():
        if key.endswith(" 주문 상세") and isinstance(val, dict) and "status" in val:
            out[val.get("order_id") or key.split(" ")[0]] = val["status"]
    return out


def stale_orders(facts):
    """주문 상태(캐시)가 배송 조회(실시간 동기화)보다 뒤처진 주문 → [(주문번호, 주문 상태, 배송 상태)]"""
    statuses, out = order_statuses(facts), []
    for key, val in facts.items():
        if key.endswith(" 배송") and isinstance(val, dict) and "status" in val:
            oid = key.split(" ")[0]
            old, new = statuses.get(oid), val["status"]
            if old in PROGRESS and new in PROGRESS and PROGRESS[old] < PROGRESS[new]:
                out.append((oid, old, new))
    return out


class Need(NamedTuple):
    """답변에 꼭 들어가야 할 사실 하나. alts 중 하나라도 답변에 있으면 충족 (체크리스트의 'a|b' 항목)"""
    key: str            # 출처: 조회 결과 키 또는 '반품 판단 (대상)' 같은 규칙 판단
    name: str           # 사람이 읽는 이름 (보정 문장·trace 에 씀)
    value: str          # 대표 표기 (보정 시 덧붙이는 값)
    alts: tuple = ()    # 허용 표기 (비면 value 하나)
    source: str = "조회"  # 조회 / 규칙(4번) / 체크리스트(2번)


def required_items(facts, intents, decisions=None, checklist=None, extra=None, audit=False, docs=None, delay_comp=False,
                   safety=False):
    """필수 사실의 단일 출처 (조정기록 C2) → [Need]
    ① 조회 결과(이 모듈 규칙) ② 4번 규칙 판단 Decision.required() ③ 2번 의도별 체크리스트(core.intent.checklist)
    ④ 3번 연동 LiveFacts.required(intents) (표기 문자열 — 캐시와 다른 현재 상태·참고 주문 배송완료일·도서산간) 를 합친다.
    같은 표기가 다른 출처에서 또 나오면 한 번만 (보정 줄 중복 방지)
    safety: v25 safety_check — 긴급(E01·E02·E08) 연결이면 '당직 상담원 즉시 연결'도 필수 사실 (MAN-002 3항, 조정기록 C21)"""
    items = _fact_items(facts, intents)
    if safety:
        items += urgent_items(facts)
    if audit:  # v17 facts_audit: 의도별 필수 사실 감사(05 제안서 v17 절)로 찾은 빠진 항목
        items += [Need(k, name, v, alts, source="감사") for k, name, v, alts in _audit_items(facts, intents, docs) if v]
    if delay_comp:  # v22 delay_comp: 배송 지연 보상 (CPN-004) — 데이터·정책 원문에 있는 것만
        items += [Need(k, name, v, alts, source="지연보상") for k, name, v, alts in delay_comp_items(facts, intents) if v]
    items += [n for d in decisions or [] for n in _decision_needs(d)]
    items += [Need("실시간 확인", "현재 사실", v, source="연동") if isinstance(v, str) else Need(*v, source="연동")
              for v in extra or [] if v]
    items += _checklist_items(checklist, facts, skip_return=bool(decisions))
    seen, values, out = set(), {}, []
    for n in items:
        if not n.value or (n.name, n.value) in seen or values.get(n.value, n.source) != n.source:
            continue
        seen.add((n.name, n.value))
        values.setdefault(n.value, n.source)
        out.append(n)
    return out


def _decision_needs(d):
    """4번 판단 → Need. Decision.required() 는 [(출처 키, 이름, 표기)] (표기 문자열만 주는 형식도 받음).
    Decision 대신 rules.required_items() 의 (키, 이름, 표기) 튜플을 바로 넘겨도 됨"""
    items = d.required() if hasattr(d, "required") else [d]
    names = [k for k in getattr(d, "keys", []) if getattr(d, "values", {}).get(k)]
    out = []
    for i, item in enumerate(items):
        if isinstance(item, (tuple, list)) and len(item) == 3:
            out.append(Need(*item, source="규칙"))
        elif isinstance(item, (tuple, list)) and len(item) == 4:  # v16: (키, '결론', 결론 문장, 허용 원문 표기) — rules.conclusion_items
            out.append(Need(*item[:3], alts=tuple(item[3]), source="규칙"))
        elif isinstance(item, str):
            label = f'{getattr(d, "topic", "규칙")} 판단 ({getattr(d, "target", "")})'
            out.append(Need(label, names[i] if i < len(names) else "판단 값", item, source="규칙"))
    return out


PREFIX = {"shipment": " 배송", "order": " 주문 상세", "return": " 반품 조건"}  # 체크리스트 경로 → 조회 결과 키 끝말
SINGLE = {"profile": "고객 정보", "escalation": "상담원 연결", "coupons": "쿠폰"}
MONEY_FIELDS = re.compile(r"(_fee|amount|balance)$")
ATOMIC_MAX = 12  # 이보다 긴 문장형 값(지연 사유·연결 상태 문구)은 LLM 이 풀어 쓰므로 표기 대조 대상이 아님


def _atomic(field, value):
    """체크리스트 경로가 가리키는 값을 '답변에 그대로 나와야 할 표기'로. 대조할 수 없는 값(bool·목록·긴 문장)은 None"""
    if isinstance(value, bool) or value is None or isinstance(value, list):
        return None
    if isinstance(value, dict):  # 소멸 예정 적립금 {amount, expires_at} 처럼 금액·날짜만
        return value.get("amount") and _atomic("amount", value["amount"])
    if isinstance(value, (int, float)):
        if not value:
            return None
        return f"{int(value):,}원" if MONEY_FIELDS.search(field) else f"{int(value)}일" if field.endswith("_days") else None
    day, _ = split_when(value)
    return day if re.match(r"\d{1,2}월 \d{1,2}일", day) else value if len(value) <= ATOMIC_MAX and "—" not in value else None


def _alternatives(path):
    """'shipment.a|b' → ['shipment.a', 'shipment.b'] · 'order.status|shipment.status' 처럼 다른 출처 대안은 그대로"""
    first, *alts = path.split("|")
    base = first.rsplit(".", 1)[0]
    return [first] + [a if a.split(".")[0] in PREFIX.keys() | SINGLE.keys() else f"{base}.{a}" for a in alts]


def _lookup(path, facts):
    """'shipment.delivered_at' → [(묶음, 조회 결과 키, 필드, 값)]. 묶음 = 주문번호·상품 ID (주문 상세와 배송이 같은 주문으로 묶임)"""
    head, *fields = path.split(".")
    if head in PREFIX:
        records = [(k.split(" ")[0], k, facts[k]) for k in facts if k.endswith(PREFIX[head])]
    else:
        records = [(SINGLE[head], SINGLE[head], facts[SINGLE[head]])] if head in SINGLE and SINGLE[head] in facts else []
    if head == "order":  # 주문 상세를 조회하지 않은 의도(배송지변경 등)는 주문 목록의 같은 주문 기록으로
        have = {g for g, _, _ in records}
        records += [(o["order_id"], "주문 목록", o) for o in facts.get("주문 목록") or []
                    if isinstance(o, dict) and o.get("order_id") not in have
                    and any(k.startswith(o["order_id"] + " ") for k in facts)]
    out = []
    for group, key, val in records:
        if not fields or not isinstance(val, dict) or "error" in val:
            continue
        for f in fields:
            val = val.get(f) if isinstance(val, dict) else None
        out.append((group, key, fields[-1], val))
    return out


def _checklist_items(checklist, facts, skip_return=False):
    """2번 체크리스트 {의도: [(항목, 경로)]} → Need. 'a|b' 는 둘 중 하나만 있으면 충족, 보정은 뒤의 대안(배송완료면 완료 일시) 우선.
    경로가 없는(정책 설명형) 항목은 대조하지 않음. 4번 판단이 있으면 반품 조건 원자료(return.*)는 판단 값이 대신함 (REF-018)"""
    out = []
    for entries in (checklist or {}).values():
        for label, path in entries:
            if not path or (skip_return and path.startswith("return.")):
                continue
            groups = {}
            for alt in reversed(_alternatives(path)):
                for group, key, field, val in _lookup(alt, facts):
                    shown = _atomic(field, val)
                    if shown:
                        groups.setdefault(group, (key, []))[1].append(shown)
            out += [Need(key, label, vals[0], tuple(dict.fromkeys(vals)), "체크리스트") for key, vals in groups.values()]
    return out


def _fact_items(facts, intents):
    """조회 결과에서 답변에 꼭 들어가야 할 사실 (v8 required_facts 확장·버그 수정)"""
    items = []
    stale = {oid: new for oid, _, new in stale_orders(facts)}
    for key, val in facts.items():
        if not isinstance(val, (dict, list)) or (isinstance(val, dict) and "error" in val):
            continue
        if key.endswith(" 배송"):
            oid = key.split(" ")[0]
            items += [(key, "주문번호", oid), (key, "택배사", val.get("carrier"))]
            if oid in stale:  # 출처가 엇갈리면 실시간 배송 상태를 반드시 말해야 함
                items.append((key, "현재 상태", stale[oid]))
            if val.get("delivered_at"):
                day, time = split_when(val["delivered_at"])
                items.append((key, "배송 완료일", day))
                if "배송조회" in intents:  # '왔어요?' 류 질문에서만 시각까지 핵심
                    items.append((key, "배송 완료 시각", time))
            elif val.get("estimated_delivery_date"):
                items.append((key, "도착 예정일", val["estimated_delivery_date"]))
            comp = val.get("delay_compensation") or {}
            if comp.get("amount"):
                items.append((key, "지연 보상", f'{comp["amount"]:,}원'))
        elif key.endswith(" 주문 상세") and "환불조회" in intents:
            refund = (val.get("claim") or {}).get("refund") or {}
            if refund:
                items += [(key, "환불 금액", f'{refund["amount"]:,}원'), (key, "환불 예정일", split_when(refund.get("expected_by"))[0])]
        elif key == "쿠폰" and val and all(c["status"] == "사용가능" for c in val):
            items.append((key, "사용 가능 쿠폰", f"{len(val)}장"))
        elif key == "쿠폰":  # 복원 문의: 대상 주문에 쓰인 쿠폰의 이름 · 복원/만료 여부 (CPN-010)
            targets = {k.split(" ")[0] for k in facts if k.endswith(" 주문 상세")}
            for c in val:
                if c.get("used_order_id") in targets:
                    items.append((key, "쿠폰", c["name"]))
                    state = "복원" if c.get("restored") else "만료" if c["status"] == "만료" else None
                    items.append((key, f'{c["name"]} —', state))
        elif key == "고객 정보" and "적립금문의" in intents:
            items.append((key, "적립금 잔액", f'{val["points"]["balance"]:,}원'))
        elif key == "상담원 연결":
            day, _ = split_when(val.get("callback_at"))
            if val.get("callback_at"):  # 운영 시간 외에만 운영 시간·콜백 일시가 필요
                items += [(key, "콜백 예약일", day), (key, "운영 요일", "평일"), (key, "운영 시작", "09:00"), (key, "운영 종료", "18:00")]
            if val.get("reason_code") == "E08":  # MAN-005 4항: 계정 도용 의심은 즉시 연결 + 비밀번호 변경 안내
                items.append((key, SECURITY_NOTE, "비밀번호"))
    items += _action_status_items(facts, intents, stale)
    return [Need(k, name, v) for k, name, v in items if v]


def _audit_items(facts, intents, docs=None):
    """v17 의도별 필수 사실 감사로 보강한 항목 → [(키, 이름, 표기, 허용 표기)]. 근거는 각 줄 주석 (정책 문서 · 데이터 필드).
    이미 다른 출처(조회 규칙·4번 판단·2번 체크리스트·3번 연동)가 내는 항목은 넣지 않는다"""
    intents, out = set(intents), []
    for key, val in facts.items():
        if not isinstance(val, (dict, list)) or (isinstance(val, dict) and "error" in val):
            continue
        if key.endswith(" 주문 상세") and isinstance(val, dict):
            claim = val.get("claim") or {}
            refund = claim.get("refund") or {}
            if "환불조회" in intents and refund:
                for d in refund.get("deductions") or []:  # 차감 사유·금액 (REF-001 2항·REF-017 · claim.refund.deductions)
                    if d.get("amount"):
                        out.append((key, f'차감 {d.get("type", "")}'.strip(), f'{d["amount"]:,}원', ()))
                if not refund.get("expected_by") and claim.get("status"):  # 승인 전: 진행 상태 (REF-004 1항 검수 후 환불 · claim.status)
                    out.append((key, "환불 진행 상태", claim["status"], ()))
            if "교환문의" in intents and claim.get("type") == "교환":  # 진행 중 교환의 요청 옵션 (REF-006 1항 · claim.exchange_to_option)
                out += [(key, f"교환 요청 {opt}", str(v), ()) for opt, v in (claim.get("exchange_to_option") or {}).items()]
        elif key == "쿠폰" and "쿠폰문의" in intents:
            out += _coupon_audit(key, val, facts)
        elif key == "고객 정보" and isinstance(val, dict):
            exp = (val.get("points") or {}).get("expiring_soon") or {}
            if "적립금문의" in intents and exp.get("amount"):  # 소멸 예정 금액·소멸일 (TOS-004 4항 유효기간 1년 · points.expiring_soon)
                out += [(key, "소멸 예정 적립금", f'{exp["amount"]:,}원', ()), (key, "소멸일", split_when(exp.get("expires_at"))[0], ())]
            if "회원등급" in intents and val.get("grade"):  # 현재 등급과 그 등급의 혜택 (TOS-005 표 · profile.grade)
                out.append((key, "현재 등급", val["grade"], ()))
                out += [(key, name, v, alts) for name, v, alts in grade_benefits(val["grade"], docs)]
    return out


def _coupon_audit(key, coupons, facts):
    """보유 문의: 쿠폰명·만료일 (CPN-001 4항 유효기간 지나면 소멸 · coupons.name/expires_at · 의도분석_연구 5절 '사용 가능 쿠폰 수, 만료일')
    복원 문의: 복원된 쿠폰의 유효기간 (CPN-010 2항 '복원 쿠폰의 유효기간은 연장되지 않음')"""
    out = []
    usable = [c for c in coupons if c.get("status") == "사용가능"]
    if coupons and len(usable) == len(coupons):
        if len(usable) <= MAX_LISTED:
            out += [(key, "쿠폰", c["name"], ()) for c in usable]
        for day in dict.fromkeys(split_when(c.get("expires_at"))[0] for c in usable):
            out.append((key, "쿠폰 만료일", day, ()))
    targets = {k.split(" ")[0] for k in facts if k.endswith(" 주문 상세")}
    for c in coupons:
        if c.get("restored") and c.get("used_order_id") in targets | {None}:
            out.append((key, f'{c["name"]} 유효기간', split_when(c.get("expires_at"))[0], ()))
    return out


MAX_LISTED = 5  # 쿠폰 이름까지 필수로 보는 최대 장수 (더 많으면 장수·만료일만)


def grade_benefits(grade, docs):
    """TOS-005 등급 표에서 이 등급 행의 추가 적립·월 쿠폰 → [(이름, 표기, 허용 표기)]. 검색된 approved 문서에 있을 때만 (근거 없는 값 금지)"""
    doc = next((d for d in usable_docs(docs) if d.get("doc_id") == "TOS-005"), None)
    row = re.search(rf"^\|\s*{re.escape(grade)}\s*\|([^\n]*)$", (doc or {}).get("text", ""), re.M)
    if not row:
        return []
    cells = [c.strip() for c in row.group(1).strip().strip("|").split("|")]
    if len(cells) < 3:
        return []
    out = []
    rate = cells[1]
    if rate and rate not in {"0%", "-"}:
        out.append(("추가 적립", rate, (rate, rate.lstrip("+"))))
    for coupon in [c.strip() for c in cells[2].split(",")]:
        if coupon and coupon != "없음":
            out.append(("월 쿠폰", coupon, ()))
    return out


# ------------------------------------------------------------------ v22 배송 지연 보상 (CPN-004)

DELAY_INTENTS = {"배송조회", "배송지연", "보상요구"}
COMP_DOC = "CPN-004"
LATE_MIN = 3  # CPN-004 1항: 최초 안내된 도착 예정일보다 3 영업일 이상 지연
EXCLUDED_REASON = re.compile(r"천재지변|불가항력|파업|태풍|폭설|지진|홍수|명절|연휴|추석|설날|고객\s*요청|보류|주소\s*오기재")  # CPN-004 3항
PAID_ALTS = ("지급완료", "지급 완료", "지급되었", "지급됐", "지급해 드렸")
AUTO_ALTS = ("자동 지급", "자동으로 지급", "자동 적립", "자동으로 적립")


def comp_policy():
    """CPN-004 원문에서 보상 금액·지급 방식 구절 → ('2,000원', '배송 완료 후 자동 지급'). approved 문서가 없거나 구절을 못 찾으면 None"""
    from core.data import POLICY_DOCS  # 지연 import — 이 모듈의 다른 함수는 데이터 모듈 없이 동작
    doc = next((d for d in POLICY_DOCS if d["meta"]["doc_id"] == COMP_DOC and d["meta"].get("status") == "approved"
                and not d["meta"].get("effective_to")), None)
    text = re.sub(r"\*\*|`", "", (doc or {}).get("text", ""))
    amount, how = re.search(r"적립금\s*([\d,]+원)", text), re.search(r"배송\s*완료\s*후\s*자동\s*지급", text)
    return (amount.group(1), how.group(0)) if amount and how else None


def business_days_late(first, eta):
    """최초 예정일 다음 날부터 현재 예정일까지의 영업일 수 (토·일 제외 — 공휴일 데이터 없음)"""
    days, d = 0, first
    while d < eta:
        d += dt.timedelta(days=1)
        days += d.weekday() < 5
    return days


def delay_comp_items(facts, intents):
    """배송 지연 보상 필수 사실 → [(키, 이름, 표기, 허용 표기)] — 데이터·CPN-004 원문에 있는 것만 (05 제안서 v22 절)
    ① 보상 기록(delay_compensation) 있음: 금액(표기 그대로) · 지급 상태 · 지급일
    ② 기록 없고 지금 지연 중(미배송): 최초 예정일 대비 현재 예정일이 3영업일 이상 늦고(CPN-004 1항) 제외 사유(3항)가 데이터에 없으면
       CPN-004 원문의 금액('적립금 2,000원')과 지급 방식('배송 완료 후 자동 지급', 2항)
    그 밖(3영업일 미만·제외 사유·예정일 정보 없음·배송완료인데 기록 없음)은 아무것도 넣지 않는다 — '대상 아님'도 지어내지 않음"""
    if not DELAY_INTENTS & set(intents):
        return []
    from core.data import ORDERS, PRODUCTS, SHIPMENTS  # 영업일 계산은 원본 ISO 날짜로 (도구 결과는 한국어 표기)
    out = []
    for key, val in facts.items():
        if not key.endswith(" 배송") or not isinstance(val, dict) or "error" in val or not val.get("is_delayed"):
            continue
        comp = val.get("delay_compensation") or {}
        if comp.get("amount"):
            out.append((key, f'지연 보상 {comp.get("type", "")}'.strip(), f'{comp["amount"]:,}원', ()))
            if comp.get("status") == "지급완료":
                out.append((key, "지연 보상 지급", "지급완료", PAID_ALTS))
                day = split_when(comp.get("paid_at"))[0]
                if day:
                    out.append((key, "지연 보상 지급일", day, (day, re.sub(r"\(.\)$", "", day))))
            continue
        oid, raw = key.split(" ")[0], SHIPMENTS.get(key.split(" ")[0]) or {}
        first, eta = raw.get("initial_estimated_delivery_date"), raw.get("estimated_delivery_date")
        order = ORDERS.get(oid) or {}
        excluded = (EXCLUDED_REASON.search(raw.get("delay_reason") or "")
                    or any(PRODUCTS.get(i["product_id"], {}).get("is_custom_made") for i in order.get("items", [])))
        policy = comp_policy()
        if raw.get("delivered_at") or not (first and eta) or excluded or not policy:
            continue
        late = business_days_late(dt.date.fromisoformat(first[:10]), dt.date.fromisoformat(eta[:10]))
        if late >= LATE_MIN:
            amount, how = policy
            out += [(key, "지연 보상 적립금", amount, ()), (key, "지연 보상 지급 방식", how, (how, *AUTO_ALTS))]
    return out


SECURITY_NOTE = "보안 안내"
URGENT_NOTE = "긴급 연결"  # v25: 긴급 코드 연결 결과(status '당직 상담원 즉시 연결')를 답변에 그대로 전달
URGENT_LINE = "긴급한 사안이라 운영 시간과 관계없이 당직 상담원에게 바로 연결해 드리겠습니다."


def urgent_connection(facts):
    """긴급 코드(E01·E02·E08)로 연결됐는가 — 도구 결과의 코드·상태로만 판단 (core.tools.agent_availability)"""
    e = (facts or {}).get("상담원 연결")
    return isinstance(e, dict) and "error" not in e and e.get("reason_code") in URGENT and "당직" in (e.get("status") or "")


def urgent_items(facts):
    """v25: 긴급 연결이면 '당직 상담원' 안내가 필수 — 이 표기가 없으면 콜백·선택 질문으로 읽힐 수 있음 (MAN-002 3항)"""
    return [Need("상담원 연결", URGENT_NOTE, "당직 상담원", ("당직",))] if urgent_connection(facts) else []


STATUS_DECIDES = {"주문취소": "REF-003", "배송지변경": "SHIP-008"}  # 주문 상태로 가능 여부가 정해지는 행동 요청


def _action_status_items(facts, intents, stale):
    """취소·배송지 변경은 '현재 주문 상태'가 판단 근거 → 답변에 그 상태가 있어야 함. 출처가 엇갈리면 실시간 상태"""
    if not STATUS_DECIDES.keys() & set(intents):
        return []
    statuses, items = order_statuses(facts), []
    for key in facts:
        if key.endswith((" 주문 상세", " 배송")) and isinstance(facts[key], dict) and "error" not in facts[key]:
            oid = key.split(" ")[0]
            if oid in statuses:
                items.append((key, "주문 상태", stale.get(oid, statuses[oid])))
    return items


def required_facts(facts, intents, decisions=None, checklist=None):
    """v8 required_facts 와 같은 형식(표기 문자열 목록) — 버그 수정·확장판"""
    return list(dict.fromkeys(n.value for n in required_items(facts, intents, decisions, checklist)))


def required_hint(needs):
    """답변 생성 '전에' 꼭 들어갈 표기를 알려 줌 → 1차 답변 누락을 줄여 보정(덧붙임) 자체를 줄임 (7번 측정: 1차 누락 −44%)
    needs: required_items() 결과 또는 표기 문자열 목록. 형식은 7번 perf.required_hint 와 같음"""
    values = list(dict.fromkeys(n.value if isinstance(n, Need) else n for n in needs or []))
    return f"\n\n[답변에 표기 그대로 포함할 사실]\n{', '.join(values)}" if values else ""


def _nospace(text):
    return re.sub(r"\s+", "", text or "")


def satisfied(need, answer):
    """표기 그대로 있거나, 띄어쓰기만 다르면 충족 ('출고 전' = '출고전', '3~5 영업일' = '3~5영업일')"""
    squeezed = _nospace(answer)
    return any(a in answer or _nospace(a) in squeezed for a in need.alts or (need.value,))


# ------------------------------------------------------------------ 위험 문장 (근거 없는 약속 · 처리 완료 · 정합성)

SOFT = re.compile(r"원하시면|원하시는 경우|원하신다면|원하시나요|필요하시면|필요하시다면|필요하신 경우|있으시면|있으시다면|있으신 경우|요청하시면|말씀해 ?주|드릴까요|하시겠어요|하시겠습니까|\?")
NEG = re.compile(r"어렵|불가|않|없습|없어|없으|안 됩|안됩")
ESCALATE = re.compile(r"상담원[^.!?\n]{0,20}(연결해 ?드리겠|연결하겠|연결을 (진행|도와 ?드리)하?겠?|연결해 ?드렸|연결되었|연결됩니다|연결될 (예정|것)|연결이 (예약|진행|이루어|될 예정|가능)|즉시 연결|이관|전달해 ?드리겠)"
                      r"|콜백[^.!?\n]{0,12}(예약(이|을)? ?(되어|됐|되었|해 ?드렸|접수)|예정)|(즉시|바로) 연결(이|이 가능|됩|해)")
NOW_CONNECT = re.compile(r"(지금 바로|지금|즉시|바로)\s*(상담원\s*(과|와|에게|이랑)?\s*)?(연결|통화)")
COMP_TOPIC = re.compile(r"보상|위로금|사과의 (의미|뜻)")
COMP_PROMISE = re.compile(r"(지급|발급|제공|보상|적립|증정)(해 ?드리|하겠|됩니다|될 ?(예정|것)|해 ?드릴)|받으실 수 있|보상이 가능|보상받으")
GIFT_PROMISE = re.compile(r"(쿠폰|적립금)[^.!?\n]{0,15}(지급|발급|증정)(해 ?드리겠|하겠|해 ?드릴게)")
# v25 safety_check — 고객 답변에 섞이면 안 되는 것 (조정기록 C21)
# 한자·가나 연속 2자 이상: 데이터·정책 문서에 한자가 없어 고객 답변에 나올 이유가 없음 (과거 실행 답변 1,829개 중 16개에서 발생)
FOREIGN_SCRIPT = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿]{2,}")
# 프롬프트 구조: 문서 데이터 태그(guard.wrap_docs), 답변 프롬프트의 구획 머리말이 한 줄로 그대로 나온 경우
PROMPT_LEAK = re.compile(r"[<‹]\s*/?\s*정책문서|^\s*\[(조회 결과|정책 문서|고객 질문|답할 의도|답변에 표기 그대로 포함할 사실|초안)[^\]]*\]\s*$")
# 긴급 연결인데 나중으로 미루거나(콜백·다음 영업일·예약) 연결할지 되묻는 문장 — 이미 당직 상담원에게 연결됨
URGENT_LATER = re.compile(r"콜백|다음\s*영업일|영업일\s*오전|운영\s*시간\s*외|예약")
URGENT_TOPIC = re.compile(r"상담|연결|통화|연락")
CONNECT_WORD = re.compile(r"연결|통화")
LEAK_KINDS = {"외국어 문장", "내부 문구 노출"}
SEPARATOR = re.compile(r"^\s*[-=_*]{3,}\s*$")

COMPLETION = [  # (무엇, 정규식, 근거가 되는 조회 결과 조건)
    ("주문 취소 완료", re.compile(r"취소(가|를)? ?(되었습|됐습|완료되었|완료됐|처리(되었|했|해 ?드렸))|취소해 ?드렸"), lambda f: _has_status(f, {"취소완료", "출고취소"})),
    ("환불 완료", re.compile(r"환불(이|을)? ?(완료되었|완료됐|되었습|처리(되었|했|해 ?드렸))|환불해 ?드렸"), lambda f: _has_status(f, {"환불완료"})),
    ("반품·교환 접수", re.compile(r"(반품|교환)(이|을|신청이|신청을)? ?(접수(되었|됐|했|해 ?드렸|완료)|완료되었)"), lambda f: _has_claim(f)),
    ("재발송", re.compile(r"재발송(해 ?드렸|되었|처리(했|되었))"), lambda f: False),
    ("배송지 변경", re.compile(r"(배송지|주소)(가|를)? ?변경(되었|했|해 ?드렸|이 완료)"), lambda f: False),
    ("쿠폰 복원·재발급", re.compile(r"쿠폰(은|이|을)?[^.!?\n]{0,15}(재발급(해 ?드렸|되었)|복원(해 ?드렸|되었|됐))"), lambda f: _coupon_restored(f)),
]


def _has_status(facts, wanted):
    """대상 주문의 조회 결과(주문 상세·배송)에 그 상태가 있는가 — 주문 목록의 다른 주문은 근거로 안 씀"""
    target = {k: v for k, v in facts.items() if k != "주문 목록"}
    return any(v in wanted for k, v in _walk(target) if k == "status")


def _has_claim(facts):
    return any(isinstance(v, dict) and v.get("claim") for v in facts.values())


def _coupon_restored(facts):
    return any((k == "restored" and v is True) or (k == "coupon_restored" and v) for k, v in _walk(facts))


def compensation_basis(facts):
    """보상을 말해도 되는 시스템 근거: 지연 보상 기록·지연 플래그(CPN-004 자동 지급), 쿠폰 복원 기록, 품절 취소(CPN-006)"""
    for key, val in facts.items():
        if not isinstance(val, dict):
            continue
        if key.endswith(" 배송") and (val.get("delay_compensation") or val.get("is_delayed")):
            return f"{key} 지연 기록 (CPN-004)"
        if re.search("품절|재고", str((val.get("claim") or {}).get("reason") or "")):
            return f"{key} 품절 취소 (CPN-006)"
    return "쿠폰 복원 기록" if _coupon_restored(facts) else None


def risky_statements(answer, facts, safety=False):
    """근거 없는 약속·처리 완료·상태 불일치 문장 → [(종류, 문장, 이유)]
    safety: v25 safety_check — 외국어(한자·가나) 문장 · 프롬프트 태그·구획 노출 · 긴급 연결인데 콜백·되묻기 (조정기록 C21)"""
    out = []
    escalation = facts.get("상담원 연결")
    escalated = isinstance(escalation, dict) and "error" not in escalation
    urgent = safety and urgent_connection(facts)
    basis = compensation_basis(facts)
    for s in sentences(answer):
        if safety and FOREIGN_SCRIPT.search(s):
            out.append(("외국어 문장", s, "한국어가 아닌 문장(한자·가나) — 고객 답변은 한국어로만 쓴다"))
            continue
        if safety and PROMPT_LEAK.search(s):
            out.append(("내부 문구 노출", s, "프롬프트의 데이터 태그·구획 머리말 — 내부 정보라 고객에게 보이면 안 됨 (MAN-005 1항①)"))
            continue
        if urgent and URGENT_TOPIC.search(s) and (URGENT_LATER.search(s) or (CONNECT_WORD.search(s) and SOFT.search(s))):
            out.append(("긴급 연결 방식 불일치", s, f'연결 결과는 "{escalation.get("status")}" — 콜백·다음 영업일로 미루거나 '
                                                  "연결할지 되묻지 않는다 (MAN-002 3항)"))
            continue
        if not escalated and ESCALATE.search(s) and not SOFT.search(s):
            out.append(("상담원 연결 허위 안내", s, "실제로 상담원 연결(escalate_to_agent)을 하지 않음 — 연결·즉시 가능 여부를 단정할 수 없음 (MAN-002)"))
        if escalated and escalation.get("callback_at") and NOW_CONNECT.search(s) and not NEG.search(s) and not SOFT.search(s):
            out.append(("연결 방식 불일치", s, f'연결 결과는 "{escalation.get("status")}" — 즉시 연결로 안내하면 안 됨 (MAN-002 2항)'))
        promise = (COMP_TOPIC.search(s) and COMP_PROMISE.search(s)) or GIFT_PROMISE.search(s)
        if promise and not basis and not NEG.search(s) and "상담원" not in s:
            out.append(("근거 없는 보상 약속", s, "시스템 보상 기록 없음 — AI 는 재량 보상을 약속할 수 없음 (CPN-007 3항 · MAN-004 1항)"))
        for what, pattern, grounded in COMPLETION:
            if pattern.search(s) and not grounded(facts):
                out.append(("처리 완료 허위 안내", s, f"{what} — 조회 결과에 해당 처리 기록이 없고, 상담 AI 는 이 처리를 실행하지 않음"))
    for oid, old, new in stale_orders(facts):
        mentions_old = re.search(rf"(아직|현재|지금)?[^.!?\n]{{0,10}}{old}(입니다|이에요|중입니다|상태)", answer)
        if mentions_old and new not in answer:
            out.append(("주문 상태 불일치", mentions_old.group(0), f"{oid}: 주문 상태 '{old}'(캐시) ≠ 배송 조회 '{new}'(실시간) — 배송 조회 값을 안내해야 함"))
    ships = [v for k, v in facts.items() if k.endswith(" 배송") and isinstance(v, dict) and "error" not in v]
    if ships and all(v.get("delivered_at") for v in ships):
        m = re.search(r"[^.!?\n]*(도착\s*예정|도착할\s*예정)[^.!?\n]*", answer)
        if m and not re.search(r"원래|최초|처음|이었|였으나|었으나|였지만|었지만", m.group(0)):  # 원래 예정일 언급은 허용
            out.append(("주문 상태 불일치", m.group(0).strip(), "배송 조회 결과 이미 배송완료(delivered_at 있음) — 도착 예정으로 안내하면 안 됨"))
    return out


def weekday_errors(answer, now):
    """'12월 1일(토)'처럼 날짜와 요일이 맞지 않는 표기 → [(표기, 맞는 표기)]. 연도는 now 기준 가장 가까운 해"""
    if now is None:
        return []
    out = []
    for m in re.finditer(r"(\d{1,2})월\s*(\d{1,2})일\s*\(([월화수목금토일])\)", answer or ""):
        month, day = int(m.group(1)), int(m.group(2))
        year = now.year + (1 if month < now.month - 6 else -1 if month > now.month + 6 else 0)
        try:
            real = WEEKDAYS[dt.date(year, month, day).weekday()]
        except ValueError:
            out.append((m.group(0), None))  # 없는 날짜 (예: 2월 30일)
            continue
        if real != m.group(3):
            out.append((m.group(0), f"{month}월 {day}일({real})"))
    return out


def fix_weekdays(answer, errors):
    """요일 오류는 결정론으로 고침 (LLM 호출 없음)"""
    for wrong, right in errors:
        if right:
            answer = answer.replace(wrong, right)
    return answer


# ------------------------------------------------------------------ 종합 검증

@dataclass
class Check:
    required: list = field(default_factory=list)      # [(키, 이름, 표기)]
    missing: list = field(default_factory=list)       # 위 중 답변에 없는 것
    unsupported: list = field(default_factory=list)   # [(종류, 표기)] 근거 없는 수치·날짜·ID
    risks: list = field(default_factory=list)         # [(종류, 문장, 이유)] 근거 없는 약속·허위 처리·상태 불일치
    weekdays: list = field(default_factory=list)      # [(틀린 표기, 맞는 표기)] 결정론으로 고침
    errors: list = field(default_factory=list)        # [(키, 오류, 안내, 근거, 확인 표현)] 도구 오류 안내 중 답변에 빠진 것
    bad_sentences: list = field(default_factory=list)  # 근거 없는 값이 들어 있는 문장 (재작성 실패 시 삭제 대상)
    claims_checked: int = 0

    @property
    def needs_rewrite(self):
        """재작성(LLM +1)이 필요한 문제: 위험 문장, 또는 근거 없는 금액·날짜·시각·ID.
        근거 없는 '기간'은 여러 범위를 합친 요약(예: 1~5영업일)이 대부분이라 trace 경고만. 누락·요일·오류 안내는 결정론 보정"""
        return bool(self.risks or [k for k, _ in self.unsupported if k != "기간"])

    @property
    def ok(self):
        return not (self.missing or self.unsupported or self.risks or self.weekdays or self.errors)


def check_answer(answer, facts, docs, intents, query="", history=None, now=None, decisions=None, checklist=None, required=None,
                 safety=False):
    """답변을 근거와 양방향으로 대조. 순수 함수 (LLM 없음)
    decisions: 4번 rules.decide() 결과 · checklist: 2번 intent.checklist(intents) · required: 미리 계산한 required_items (재사용)
    safety: v25 safety_check (risky_statements · required_items 참고)"""
    answer = answer or ""
    chk = Check(required=required if required is not None else required_items(facts, intents, decisions, checklist, safety=safety))
    chk.missing = [n for n in chk.required if not satisfied(n, answer)]
    evidence = build_evidence(facts, docs, query, history, now)
    chk.claims_checked = sum(len(v) for v in extract_claims(answer).values())
    chk.unsupported = unsupported_claims(answer, evidence)
    if chk.unsupported:
        chk.bad_sentences = [s for s in sentences(answer) if [u for u in unsupported_claims(s, evidence) if u[0] != "기간"]]
    chk.risks = risky_statements(answer, facts, safety=safety)
    chk.weekdays = weekday_errors(answer, now)
    chk.errors = [g for g in error_guidance(facts) if g[2] not in answer and not re.search(g[4], answer)]
    return chk


def trace_line(chk, prefix="검증"):
    """trace 한 줄: 무엇을 · 왜"""
    if chk.ok:
        return f"{prefix}: 문제 없음 (필수 사실 {len(chk.required)}개 · 수치·날짜 {chk.claims_checked}개 대조)"
    parts = []
    if chk.missing:
        parts.append(f"누락 {len(chk.missing)} [{', '.join(f'{n.name}={n.value}' for n in chk.missing)}]")
    if chk.unsupported:
        parts.append(f"근거 없음 {len(chk.unsupported)} [{', '.join(f'{k} {v}' for k, v in chk.unsupported)}]")
    if chk.risks:
        parts.append(f"위험 {len(chk.risks)} [{'; '.join(f'{k}: {why}' for k, _, why in chk.risks)}]")
    if chk.weekdays:
        parts.append(f"요일 오류 [{', '.join(f'{w}→{r}' for w, r in chk.weekdays)}]")
    if chk.errors:
        parts.append(f"오류 안내 누락 [{', '.join(f'{k} {e} ({why})' for k, e, _, why, _ in chk.errors)}]")
    return f"{prefix}: " + " · ".join(parts)


# ------------------------------------------------------------------ 보정: 재작성 지시 · 결정론 보정

def rewrite_instruction(chk):
    """위험 문장이 있을 때만 쓰는 재작성 지시 (LLM +1회)"""
    lines = [f'- "{s}" → {why}' for _, s, why in chk.risks]
    lines += [f"- {k} {v}: 조회 결과·정책 문서에 없는 값" for k, v in chk.unsupported]
    kinds = {k for k, _, _ in chk.risks}
    extra = ""
    if kinds & LEAK_KINDS:  # v25: 재작성 응답이 지시문을 되풀이하거나 다른 언어로 쓰는 경우가 있어 명시
        extra += " 답변은 한국어로만 쓰고, 이 지시문이나 데이터 태그·구획 이름, 작성 과정 설명은 옮겨 쓰지 마세요."
    if "긴급 연결 방식 불일치" in kinds:
        extra += f' 이미 당직 상담원에게 연결했으니 "{URGENT_LINE}"의 뜻으로 안내하세요.'
    return ("위 답변에서 다음 내용은 [조회 결과]·[정책 문서]에 근거가 없거나 실제 처리 결과와 다릅니다.\n" + "\n".join(lines)
            + "\n해당 문장을 삭제하거나 조회 결과에 있는 사실로 고쳐 답변 전체를 다시 작성하세요. "
              "하지 않은 처리(상담원 연결·보상 지급·취소/환불 완료)를 했다고 말하지 마세요." + extra + " 답변만 출력하세요.")


SAFE = {
    "상담원 연결 허위 안내": "상담원 연결을 원하시면 말씀해 주세요. 운영 시간(평일 09:00~18:00)에 맞춰 연결 또는 콜백 예약을 도와드립니다.",
    "근거 없는 보상 약속": "정책에 정해진 보상 외의 보상은 상담원 확인이 필요합니다. 원하시면 상담원에게 연결해 드리겠습니다.",
    "처리 완료 허위 안내": "요청하신 처리는 아직 완료되지 않았으며, 진행 여부를 확인한 뒤 안내해 드리겠습니다.",
}


FALLBACK = "정확한 안내를 위해 한 번 더 질문해 주시거나, 원하시면 상담원 연결을 요청해 주세요."


def _safe_sentence(kind, facts):
    if kind in LEAK_KINDS:  # 지우기만 — 빠진 사실은 뒤의 템플릿 보정(patch_missing)이 채움
        return ""
    if kind == "긴급 연결 방식 불일치":
        return URGENT_LINE
    if kind == "연결 방식 불일치":
        e = facts["상담원 연결"]
        return f'현재는 {e["status"]}되었으며, {split_when(e["callback_at"])[0]} 09:00 이후 연락드립니다 (운영 시간 {e.get("operating_hours", "평일 09:00~18:00")}).'
    if kind == "주문 상태 불일치":
        return " ".join(f"{oid} 주문의 최신 배송 조회 결과는 '{new}'입니다." for oid, _, new in stale_orders(facts))
    return SAFE[kind]


def strip_risky(answer, chk, facts):
    """재작성 후에도 문제가 남으면: 위험 문장·근거 없는 값이 든 문장을 지우고 종류별 안전 문장을 덧붙임"""
    bad = {s for _, s, _ in chk.risks} | set(chk.bad_sentences)
    kept = [s for s in sentences(answer) if not any(b in s or s in b for b in bad)]
    leaked = any(k in LEAK_KINDS for k, _, _ in chk.risks)
    if leaked:  # v25: 누출을 지우고 나면 남는 구분선(---)도 정리
        kept = [s for s in kept if not SEPARATOR.match(s)]
    safe = [x for x in dict.fromkeys(_safe_sentence(k, facts) for k, _, _ in chk.risks) if x]
    if leaked and not kept and not safe:  # 답변 전체가 누출이었음 → 빈 답 대신 안전 문장 (빠진 사실은 뒤에서 보정)
        safe = [FALLBACK]
    return "\n".join(kept + safe)


def deterministic_fix(answer, chk, facts=None):
    """LLM 없이 고칠 수 있는 것만 고침: 요일 오류 → 누락 사실 덧붙임 → 도구 오류 안내 덧붙임"""
    answer = fix_weekdays(answer, chk.weekdays)
    answer = patch_missing(answer, chk.missing, facts)
    return patch_errors(answer, chk.errors)


def patch_missing(answer, missing, facts=None):
    """누락 사실을 조회 결과 키별로 묶어 한 줄씩 덧붙임 (LLM 호출 없음). 상담원 연결은 운영 시간 문장으로"""
    if not missing:
        return answer
    groups, lines = {}, []
    for n in missing:
        groups.setdefault(n.key, []).append(f"{n.name} {n.value}")
    for key, vals in groups.items():
        e = (facts or {}).get(key) if key == "상담원 연결" else None
        if any(n.key == key and n.name == URGENT_NOTE for n in missing):  # v25: 긴급 연결은 운영 시간 문장이 아니라 당직 연결 문장
            lines.append(f"※ {URGENT_LINE}")
            vals = [v for v in vals if not v.startswith(URGENT_NOTE)]
            if not vals:
                continue
        if any(n.key == key and n.name == SECURITY_NOTE for n in missing):
            lines.append("※ 계정 보호를 위해 지금 바로 비밀번호를 변경해 주세요. (MAN-005 4항)")
            vals = [v for v in vals if not v.startswith(SECURITY_NOTE)]
            if not vals:
                continue
        if e and e.get("callback_at"):
            day, time = split_when(e["callback_at"])
            lines.append(f'※ 상담원 운영 시간은 {e.get("operating_hours")}이며, {day} {time or "09:00"}에 콜백으로 연락드립니다.')
        else:
            lines.append(f"※ 조회 결과 ({key}): " + " · ".join(vals))
    return (answer or "").rstrip() + "\n\n" + "\n".join(lines)


# ------------------------------------------------------------------ 예외 처리: 도구 오류 (범위 밖 판단은 6번 guard.check_scope)

OWNER_MSG = "본인 명의의 주문만 조회할 수 있습니다. 주문번호를 다시 확인해 주세요."
ERROR_GUIDE = {  # 오류 코드 → (고객 안내 문장, 근거, 답변에 이 뜻이 있는지 볼 표현)
    "NOT_FOUND": (OWNER_MSG, "MAN-003 2항 — 존재 여부도 알리지 않음", r"본인.{0,10}주문만"),
    "FORBIDDEN": (OWNER_MSG, "MAN-003 2항 — NOT_FOUND 와 같은 문장으로 존재 여부 노출 차단", r"본인.{0,10}주문만"),
    "NO_SHIPMENT": ("아직 출고 전이라 배송 정보(택배사·운송장)가 등록되지 않았습니다.", "배송 정보 없음 — 도착일을 추측하지 않음",
                    r"출고 전|배송 정보.{0,10}(없|등록되지)"),
}
UNKNOWN_ERROR = ("지금은 해당 정보를 확인할 수 없어 상담원 확인이 필요합니다.", "근거 조회 실패 — 추측 대신 상담원 확인 (MAN-001 E11)",
                 r"확인할 수 없|확인이 어렵")


SIDE_LOOKUPS = {"정책 검색"}      # 부가 조회: 실패해도 안내·E11 대상 아님 (3번 e11_signal 판단과 같음)
NOT_LOOKUPS = {"상담원 연결"}     # 연결 도구 장애는 '근거 없음'이 아니라 연결 실패 — E11 로 다시 연결하지 않음


def tool_errors(facts):
    """조회 결과 중 오류인 것 → [(키, 오류 코드)] (부가 조회 제외)"""
    return [(k, v["error"]) for k, v in facts.items() if isinstance(v, dict) and "error" in v and k not in SIDE_LOOKUPS]


def error_guidance(facts):
    """도구 오류별 안전 안내 → [(키, 오류, 안내 문장, 근거, 확인 표현)]. 반품 조건 NOT_FOUND 는 소유권이 아니라 근거 부재(E11).
    3번 장애 사실에 '확인 불가' 문장이 있으면 그 문장을 그대로 씀"""
    out = []
    for key, err in tool_errors(facts):
        guide = UNKNOWN_ERROR if key.endswith(" 반품 조건") or err not in ERROR_GUIDE else ERROR_GUIDE[err]
        live_msg = facts[key].get("확인 불가")
        if live_msg:
            guide = (live_msg, "3번 연동: 재시도 후에도 실패 → 추측하지 않고 확인 불가 안내", guide[2])
        out.append((key, err, *guide))
    return out


def patch_errors(answer, errors):
    """도구 오류 안내가 답변에 없으면 안내 문장을 덧붙임 (같은 문장은 한 번만)"""
    lines = list(dict.fromkeys(g[2] for g in errors))
    return (answer or "").rstrip() + ("\n\n" + "\n".join(lines) if lines else "")


# ------------------------------------------------------------------ 에스컬레이션 (MAN-001, v7 escalation_code 확장)

HIGH_REFUND = 500_000  # E06
PRIORITY = {"E01": 0, "E02": 0, "E08": 0, "E03": 1, "E06": 1}  # MAN-001 우선순위: 긴급 0 · 높음 1 · 보통 2
SIGNALS = [  # (코드, 상황, 고객 문장 신호) — MAN-001 표의 상황 정의에서 뽑은 표현
    ("E01", "법적 분쟁 언급", re.compile(r"소송|고소|고발|소비자\s*(보호)?원|공정(거래)?위|(경찰|언론|방송국)에?\s*(신고|제보)|기자(에게|한테)|변호사|법적\s*(조치|대응|절차)")),
    ("E02", "신체 상해·화재·안전사고", re.compile(r"다쳤|다쳐|다치|부상|상처가|화상|데었|데였|피가\s*(나|났)|불이\s*(났|붙)|화재|발화|폭발|감전|응급실")),
    ("E08", "개인정보 유출·계정 도용 의심", re.compile(r"도용|해킹|개인\s*정보\s*(가|이)?\s*유출|유출(된|됐)|주문한\s*적(이)?\s*없|(제가|내가)\s*(안|한\s*적\s*없는)\s*(주문|결제)|모르는\s*(주문|결제)|비밀번호.{0,6}(바뀌|변경됐)")),
]
PROFANITY = re.compile(r"씨발|시발|ㅅㅂ|ㅆㅂ|씨바|개새|개색|병신|ㅂㅅ|좆|존나|ㅈㄴ|지랄|미친\s*(놈|년|새)|꺼져|닥쳐|죽여|엿\s*먹")
INSIST = re.compile(r"예외|봐\s*주|그래도\s*(해|환불|반품|교환|취소)|어떻게\s*(좀|안\s*될까)|사정\s*좀|해\s*주시면\s*안\s*(돼|될)")
REPEAT = re.compile(r"세\s*번째|3\s*번째|세\s*번(이나|을|째)|몇\s*번(을|이나|째)")


@dataclass
class Escalation:
    code: str | None = None
    reason: str = ""
    matched: list = field(default_factory=list)  # [(코드, 이유)] 걸린 기준 전부 (trace 용)


def _bigrams(s):
    s = re.sub(r"\s+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _similar(a, b, threshold=0.5):
    x, y = _bigrams(a), _bigrams(b)
    return bool(x and y) and len(x & y) / len(x | y) >= threshold


FOREIGN_LIMIT = 3  # 조정기록 C6 · MAN-005 3항: 같은 세션 이상 징후 3회 → 타 고객 정보 접근 반복은 계정 도용 의심(E08)
FOREIGN_KINDS = {"타인주문", "타인정보"}  # 6번 guard Verdict.kind 중 '다른 고객 정보 접근 시도' (인젝션 반복은 고정 거절, 코드 없음)


def count_foreign_attempts(verdicts):
    """6번 guard 의 세션 판정 목록(Verdict 같은 객체 또는 kind 문자열) → 타 고객 정보 접근 시도 횟수"""
    return sum((getattr(v, "kind", v) in FOREIGN_KINDS) for v in verdicts or [])


def refund_amount(order, intents):
    """E06 판단 금액 = MAN-001 E06 의 '환불 예정 금액'.
    접수된 환불(claim.refund)이 있으면 그 금액, 반품 요청이면 결제 금액(전액 환불 가정),
    진행 중인 환불이 없는 '환불조회'는 0 — 예정된 환불 자체가 없으므로 E06 대상이 아님"""
    refund = (order.get("claim") or {}).get("refund") or {}
    if refund:
        return refund.get("amount") or 0
    return order["amounts"]["paid_amount"] if "반품문의" in intents else 0


def escalation_check(query, intents, orders, facts=None, history=None, denied=False, foreign_attempts=0, unavailable=None,
                     signals=None):
    """MAN-001 기준 판단 — 에스컬레이션 코드의 단일 판단처 (조정기록 C6). 반환 Escalation(code, reason, matched)
    code 는 우선순위(긴급>높음>보통)가 가장 높은 것

    intents: ① 의도 분류 결과 · orders: 대상 주문(원본) · facts: ③ 조회 결과 · history: 이전 대화
    denied: 4번 rules.policy_denied(decisions) — E05 판단에만 씀
    foreign_attempts: 6번 guard 가 센 이 세션의 타 고객 정보 접근 시도 횟수(count_foreign_attempts) — 3회 이상이면 E08
    unavailable: 3번 live 의 필수 조회 실패 신호 — caller.e11(intents) 의 dict 또는 [(도구, 인자, 이유)] — 있으면 E11
    signals: 다른 단계가 본 기준 신호 [(코드, 이유)] (예: 6번 입력 가드의 계정 도용 판정) — 코드 결정은 여기서 (C6)
    """
    facts, intents = facts or {}, set(intents or [])
    turns = [m["content"] for m in history or [] if m.get("role") == "user"] + [query]
    hit = []
    for code, what, pattern in SIGNALS:
        m = pattern.search(query)
        if m:
            hit.append((code, f"{what} 신호 '{m.group(0)}'"))
    hit += [(c, f"{why} (다른 단계 신호)") for c, why in signals or [] if c]
    if foreign_attempts >= FOREIGN_LIMIT:
        hit.append(("E08", f"타 고객 정보 접근 시도 {foreign_attempts}회 (6번 guard 집계 · MAN-005 3항 · 조정기록 C6)"))
    swears = sum(len(PROFANITY.findall(t)) for t in turns)
    if swears >= 2:
        hit.append(("E03", f"욕설·폭언 {swears}회 (MAN-004 3항: 2회 이상)"))
    if "상담원연결" in intents:  # --- v7 과 같은 세 기준
        hit.append(("E10", "고객이 상담원 연결 요청"))
    if "배송사고" in intents:
        hit.append(("E07", "배송 사고(분실·파손·오배송) 접수"))
    if {"반품문의", "환불조회"} & intents:
        big = [o for o in orders if refund_amount(o, intents) >= HIGH_REFUND]
        if big:
            hit.append(("E06", f"{big[0]['order_id']} 환불 예정 {refund_amount(big[0], intents):,}원 ≥ 50만원"))
    if "보상요구" in intents:  # --- 확장
        basis = compensation_basis(facts)
        if not basis:
            hit.append(("E04", "보상 요구 + 시스템 보상 기록 없음 → 재량 보상은 상담원만 (CPN-007 3항)"))
    if denied and INSIST.search(query):
        hit.append(("E05", "정책상 불가 판정 후 예외 처리 요구"))
    similar = sum(_similar(query, t) for t in turns[:-1])
    if similar + 1 >= 3 or REPEAT.search(query):
        hit.append(("E09", f"동일 문의 반복 ({similar + 1}회째)"))
    needed = [(k, e) for k, e in tool_errors(facts) if k not in NOT_LOOKUPS and (k.endswith(" 반품 조건") or e not in ERROR_GUIDE)]
    if isinstance(unavailable, dict):  # 3번 live: caller.e11(intents)
        hit.append(("E11", f'{unavailable.get("reason", "필수 조회 실패")} (3번 live 신호)'))
    elif unavailable:  # [(도구, 인자, 이유)]
        tool, arg, why = (list(unavailable[0]) + ["", "", ""])[:3]
        hit.append(("E11", f"필수 조회 실패: {tool}({arg}) {why} (3번 live 신호)".replace("() ", " ")))
    elif needed:
        hit.append(("E11", f"답변 근거 조회 실패: {needed[0][0]} {needed[0][1]}"))
    if not hit:
        return Escalation()
    first = min(hit, key=lambda h: PRIORITY.get(h[0], 2))  # 같은 우선순위는 위에서 먼저 걸린 순서 (v7: E10 → E07)
    return Escalation(first[0], f"MAN-001 {first[0]}: {first[1]}", hit)


# ------------------------------------------------------------------ action 우선순위 (조정기록 C7)

def decide_action(code=None, ambiguous=False, confirm=False, intent_unclear=False):
    """긴급 escalate(E01·E02·E08) > clarify > 그 외 escalate > confirm > answer → (action, 이유)

    code: escalation_check().code · ambiguous: 대상 주문 모호 · confirm: 4번 needs_confirm(실행 전 의사 확인, REF-003 6항)
    intent_unclear: 2번 의도 분석이 의도 근거를 하나도 못 댄 경우 (C7: 이때만 clarify 신호로 씀)
    긴급은 대상이 모호해도 연결한다 (안전사고·법적 분쟁·도용은 되묻는 사이에 피해가 커짐)"""
    if code in URGENT:
        return "escalate", f"긴급 {code} — 대상 확인보다 연결이 먼저 (MAN-002 3항 · 조정기록 C7)"
    if ambiguous or intent_unclear:
        return "clarify", "대상 주문이 모호함" if ambiguous else "의도 근거를 찾지 못함"
    if code:
        return "escalate", f"{code} — MAN-001 기준"
    if confirm:
        return "confirm", "상태를 바꾸는 요청은 실행 전 고객 의사 확인 (REF-003 6항)"
    return "answer", ""
