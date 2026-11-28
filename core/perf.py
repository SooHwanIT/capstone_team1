"""성능 — 답변 컨텍스트 고르기·압축 (플래그 lean_context, 통합 순서 마지막 v15)

측정 근거 (v8 공개 30문항 재구성 + 실측, docs/improvement/07_성능.md)
- 호출 1건 시간 ≈ 0.46초 + 프롬프트 1,000토큰당 0.08초 + 완성 100토큰당 2.53초 → 지연은 디코드(완성 토큰)가 지배.
- 답변 프롬프트 평균 1,827토큰 = 정책 문서 38% · 전체 주문 목록 21% · 기타 조회 결과 18% · 지시문 14%.
- 그래서 이 모듈의 몫은 '토큰(비용)'이다. 지연은 LLM 호출 수를 줄이는 쪽(5번 patch_missing, C1)이 맡는다.

메인 조정 (docs/improvement/00_메인_조정기록.md) 이후 역할
- v15 에서 적용: pick_items · lean_facts(3번 answer_facts 결과 위에서만) · compact_json · trim_history · static_system/intents_block
- 다른 영역에 흡수 (함수는 import 용으로 남김, v15 diff 에서는 중복 적용하지 않음)
  MemoTools → 3번 live.SafeCaller (C3) · clean_doc → 6번 guard.wrap_docs (C4) · required_hint → 5번 verify (C2)
- 실험 후보: LENGTH_RULE (답변 길이 지침, v15 측정 후 따로 판단)

workflow 에서 함수 호출 몇 줄로 붙이는 순수 함수/작은 클래스만 둔다. LLM 을 부르지 않는다.
"""
import json
import re

from core.live import ALL_WORDS  # '전부·모두·둘 다·다 반품' — 3번 대상 확정과 같은 표현으로 판단

# 부작용 없는 조회 도구만 캐시한다. escalate_to_agent 는 호출 자체가 행동(상담원 연결)이라 제외.
READ_ONLY = {"list_orders", "get_order", "get_shipment", "get_return_conditions", "search_knowledge",
             "list_coupons", "get_customer_profile"}

_WORD = re.compile(r"[0-9A-Za-z가-힣+]{2,}")
_LIST_REQUEST = re.compile(r"주문\s*(내역|목록)|전체\s*주문|모든\s*주문|주문한\s*거\s*다")  # 목록 자체를 묻는 질문
_PARTICLES = ("이랑", "하고", "에서", "으로", "만", "은", "는", "이", "가", "을", "를", "도", "랑", "와", "과", "의", "에", "로")


# ------------------------------------------------------------------ v15 에서 적용
def name_words(product_name):
    """상품명에서 비교에 쓸 낱말: 2글자 이상, 한글·영문 포함 ('[Final Sale]' 꼬리표, '500g'·'1++'·'4K' 같은 수량 표기 제외)"""
    name = re.sub(r"\[.*?\]", " ", product_name)
    return {w for w in _WORD.findall(name) if re.search(r"[가-힣A-Za-z]", w) and not re.fullmatch(r"\d+[A-Za-z]{1,2}", w)}


def said_words(text):
    """고객 말의 낱말에서 조사 하나를 뗀 형태 ('한우가' → '한우', '코트를' → '코트'). 떼고 2글자 미만이면 그대로"""
    out = set()
    for w in _WORD.findall(text.lower()):
        for p in _PARTICLES:
            if w.endswith(p) and len(w) - len(p) >= 2:
                w = w[:-len(p)]
                break
        out.add(w)
    return out


def mentions(product_name, words):
    """상품명 낱말과 같거나(한우 = 한우), 상품명 낱말 안에 들어 있는(코트 ⊂ 트렌치코트) 고객 낱말이 있는지.

    글자 조각(bigram) 겹침은 쓰지 않는다: '사이즈' ↔ '노이즈캔슬링', '프로모션' ↔ '프로' 처럼 엉뚱한 상품으로 좁혀질 수 있음.
    """
    names = {n.lower() for n in name_words(product_name)}
    return any(w in n for w in words if len(w) >= 2 for n in names)


def pick_items(items, text):
    """반품 조건을 조회할 상품만 고름 — 고객이 이름으로 가리킨 상품 (같은 상품 여러 주문은 3번 dedupe_same_product 가 먼저 정리).

    하나도 안 맞거나('청바지' ↔ '와이드 데님 팬츠'처럼 이름이 다름) '전부/모두/둘 다' 요청이면 전부 돌려준다 (지금 동작과 같음).
    좁히는 쪽이 틀리면 필요한 반품 조건을 놓치므로, 애매하면 좁히지 않는 쪽으로 만든다.
    반환: (고른 상품 목록, 좁혔는지 여부)
    """
    if ALL_WORDS.search(text) or "전체" in text:
        return items, False
    words = said_words(text)
    hit = [i for i in items if mentions(i["product_name"], words)]
    return (hit, True) if hit and len(hit) < len(items) else (items, False)


def wants_order_list(query):
    """고객이 주문 목록 자체를 물었는지 ('주문 내역 보여줘') — 이때만 전체 목록을 답변 컨텍스트에 남김"""
    return bool(_LIST_REQUEST.search(query))


def drop_empty(obj):
    """None·빈 문자열 필드만 지움. 빈 목록·빈 사전('비반품 사유 없음' 같은 사실일 수 있음)·False·0 은 남긴다"""
    if isinstance(obj, dict):
        return {k: drop_empty(v) for k, v in obj.items() if v is not None and v != ""}
    if isinstance(obj, list):
        return [drop_empty(v) for v in obj]
    return obj


def lean_facts(shown, target_ids, keep_all=False):
    """답변 컨텍스트용 조회 결과 — **3번 live.answer_facts 결과**(live_facts 꺼진 구성에선 facts)를 받아 고르기·압축만 한다.

    - '주문 목록'은 대상 주문 줄만 남긴다(대상이 없으면 뺀다, keep_all 이면 그대로).
      줄은 받은 그대로 쓴다: answer_facts 가 현재 상태로 바꾼 값(+ '주문서 상태' 표기)을 유지하고,
      주문서 원본(ORDERS)에서 줄을 다시 만들지 않는다 → 주문서 캐시 상태가 되살아나지 않음 (C3).
    - 각 조회 결과 안의 None·빈 문자열을 지운다. 최상위 값(쿠폰 [] = '보유 쿠폰 없음', '진행 중 배송' 문장, '확인 불가')은 그대로.
    입력은 바꾸지 않는다. 검증(5번)은 원본 facts 로 한다.
    """
    out = {}
    targets = set(target_ids)
    for key, val in shown.items():
        if key == "주문 목록" and isinstance(val, list) and not keep_all:
            rows = [r for r in val if isinstance(r, dict) and r.get("order_id") in targets]
            if rows:
                out["대상 주문 요약"] = rows
            continue
        out[key] = drop_empty(val) if isinstance(val, (dict, list)) and val else val
    return out


def compact_json(obj):
    """구분자 공백을 뺀 JSON (', ' → ',', ': ' → ':')"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def trim_history(history, max_msgs=4, max_chars=400):
    """답변 프롬프트에 넣을 대화 이력: 최근 max_msgs 개 (분류 단계와 같은 창), 긴 상담원 답변은 앞부분만

    위험: 오래전 턴에만 나온 정보는 빠짐 → 대상 주문은 분류·대상 확정 단계에서 이미 정해져 [대상 주문]으로 들어가므로 영향이 작다.
    """
    out = []
    for m in list(history or [])[-max_msgs:]:
        text = m.get("content") or ""
        if m.get("role") == "assistant" and len(text) > max_chars:
            text = text[:max_chars] + "…"
        out.append({"role": m["role"], "content": text})
    return out


INTENTS_SLOT = "고객 질문의 의도 [{intents}]를"


def static_system(template):
    """system 지시문에서 요청마다 바뀌는 의도 자리를 빼 고정 문자열로 → 서버 prefix 캐시가 system 전체를 재사용.

    다른 영역이 system 에 더한 고정 규칙(6번 PROMPT_RULES 등)은 그대로 둔다. 의도는 user 메시지의 intents_block 으로.
    """
    return template.replace(INTENTS_SLOT, "[답할 의도]에 적힌 의도를").replace("{intents}", "[답할 의도]에 적힌 의도")


def intents_block(intents):
    """user 메시지에 넣는 [답할 의도] 블록"""
    return f"[답할 의도]\n{', '.join(intents)}"


def size_note(before, after, label="답변 컨텍스트"):
    """trace 한 줄: 무엇을 얼마나 줄였는지"""
    if not before:
        return None
    return f"{label} {before:,}자 → {after:,}자 (-{1 - after / before:.0%})"


# ------------------------------------------------------------------ 실험 후보 (v15 기본 diff 에는 넣지 않음)
# 완성 100토큰 ≈ 2.5초. 답변 평균 ~200토큰 → 150토큰이면 약 -1.3초. 필수 사실 누락 위험이 있어 v15 측정 뒤 따로 판단.
LENGTH_RULE = "- 답변은 핵심부터 4문장 안팎으로 쓴다. 조회 결과의 날짜·금액·주문번호는 줄이지 않는다."


# ------------------------------------------------------------------ 다른 영역에 흡수된 것 (import 용으로 남김)
class MemoTools:
    """[3번 live.SafeCaller 로 흡수, C3] 한 요청 안에서 같은 도구 + 같은 인자 조회는 한 번만 실행 (ToolBox 를 감쌈)

    live_facts 가 꺼진 구성에서만 쓸 대체품. lean_context(v15) diff 에서는 적용하지 않는다 (SafeCaller 와 이중 캐시 방지).
    캐시는 요청마다 새로 만든다 → 요청 사이 데이터 변경(최신성) 문제 없음.
    """

    def __init__(self, toolbox):
        self.toolbox, self.cache, self.skipped = toolbox, {}, []

    def call(self, name, args):
        if name not in READ_ONLY:
            return self.toolbox.call(name, args)
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if key in self.cache:
            self.skipped.append(f"{name}({', '.join(str(v) for v in args.values())})")
            return self.cache[key]
        self.cache[key] = self.toolbox.call(name, args)
        return self.cache[key]

    def trace_line(self):
        return f"중복 조회 생략 {len(self.skipped)}회: {', '.join(self.skipped)}" if self.skipped else None

    def __getattr__(self, attr):  # call_json 등 나머지는 원래 ToolBox 로
        return getattr(self.toolbox, attr)


def clean_doc(text):
    """[6번 guard.wrap_docs 가 본문에 적용, C4] 정책 문서 꾸밈 제거 — 내용 글자는 그대로

    '## [ID] 제목' 줄 → 제목만 (ID 는 머리표에 이미 있음), 굵게(**)·코드(`)·표 구분선(| --- |)·가로줄(---)·빈 줄 제거.
    문서 55개 기준 -8% (9,180 → 8,407토큰). 위험: 굵게 강조가 사라짐.
    """
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s == "---" or re.fullmatch(r"\|?(\s*:?-{3,}:?\s*\|)+\s*:?-*:?\s*", s):
            continue
        s = re.sub(r"^##\s*\[[^\]]+\]\s*", "", s)
        lines.append(s.replace("**", "").replace("`", ""))
    return "\n".join(lines)


def required_hint(required):
    """[5번 verify 단계로 이동, C2] 답변 생성 '전에' 꼭 들어가야 할 표기를 알려 1차 누락을 줄임 (9문항 실측 -44%).

    required 는 5번 verify.required_facts 결과(단일 출처). v15 diff 에서는 적용하지 않는다.
    """
    return f"\n\n[답변에 표기 그대로 포함할 사실]\n{', '.join(required)}" if required else ""
