"""답변 문체 예시 (플래그 faq_style, v20 후보 · 2 의도 분석) — 비슷한 공식 FAQ 답변을 '말투·용어' 예시로 보여 줌

가설 (조정기록 C16): 남은 실패의 대부분은 사실 누락이 아니라 표현 차이다. 같은 범주의 공식 FAQ 답변 1~2개를 문체 예시로
주면 답변 LLM 이 정책 용어·문형을 따라 1차 답변이 좋아진다.

예시 고르기는 전부 코드 (LLM 없음, 새 모델 없음):
 1) 후보   : faq.json 중 게시중(published) + 관련 문서가 모두 현재 유효(approved·적용 기간) + 답변에 지시문 표지 없음
 2) 범주   : 요청 의도 → FAQ 범주(INTENT_CATEGORIES)가 맞는 FAQ 만. 의도가 '기타'뿐이면 예시 없음.
            사건 신고·처리 요청형 FAQ('파손되어 도착했어요')는 사건·행동 의도(INCIDENT_INTENTS)에만
 3) 유사도 : FAQ 질문과 고객 질문의 내용어(retrieval.tokenize — v14 Kiwi, 이미 워밍업됨) BM25 순위 + Jaccard ≥ MIN_OVERLAP
 4) 중복   : 이번 답변 프롬프트에 이미 [FAQ 보조](근거)로 들어간 FAQ 는 제외 — 같은 글을 근거와 예시로 두 번 넣지 않음
 5) 개수   : 의도가 여럿이면 의도마다 1개, 하나면 그 범주에서 최대 2개 · 블록 토큰 상한 MAX_BLOCK_TOKENS

오염 방지: 예시 답변의 숫자는 ○ 로 가린다 (mask=True). 숫자는 문체가 아니라 사실이고, 예시의 금액·기간이 답변에 옮겨지면
          다른 고객·다른 조건의 값이 이 고객의 사실처럼 보인다. 가리지 않은 경우에도 v12 verify 의 역방향 검증이 근거 없는
          값으로 잡는다 (FAQ 는 근거 문서가 아님 — verify.usable_docs 는 approved 만) → tests/test_style.py 로 확인.
과적합 방지: 공개셋 문장·must_include 를 보지 않는다. 쓰는 것은 FAQ 원문(질문·답변·범주·관련 문서)과 이번 질문·의도뿐.

사용 (workflow ⑧ 답변 span):
    sp = style.pick(query, intents, today=now.date(), exclude=[f["faq_id"] for f in faq_docs])
    user = ... + sp.block() + ...            # [고객 질문] 앞. 예시가 없으면 빈 문자열
    s.decide_all(sp.decisions())
"""
import math
import re
from dataclasses import dataclass, field

from core.data import DEFAULT_NOW, POLICY_DOCS, load_json
from core.search import is_active

FAQS = load_json("knowledge/faq.json")

# 요청 의도 → FAQ 범주 (faq.json 의 category). 의도 라벨 이름은 workflow.INTENTS 그대로 (1번 검색이 의존)
INTENT_CATEGORIES = {
    "배송조회": ("배송",), "배송지연": ("배송",), "배송문의": ("배송",), "배송비문의": ("배송",),
    "배송지변경": ("배송",), "배송사고": ("배송", "반품/환불"),
    "주문취소": ("주문/취소",), "반품문의": ("반품/환불",), "환불조회": ("반품/환불",), "교환문의": ("교환",),
    "쿠폰문의": ("쿠폰/적립금",), "적립금문의": ("쿠폰/적립금",), "회원등급": ("회원등급",),
    "보상요구": ("배송", "쿠폰/적립금"), "상담원연결": ("상담",), "기타": (),
}
MAX_EXAMPLES = 1          # v20 1회차는 2개 — 예시 말투가 조회 결과 표기·정책 조건을 덮어써(02 13절) 1개로 줄임
MAX_QUESTION_CHARS = 60
MAX_ANSWER_CHARS = 150     # FAQ 답변 평균 51자·최대 147자 — 거의 다 들어가고 긴 것만 문장 단위로 자름
MAX_BLOCK_TOKENS = 260     # 블록 전체 상한 (추정). 넘으면 뒤 예시부터 뺌
TOKENS_PER_CHAR = 0.7      # 공용 서버 실측 0.685 (블록 260자 → 178토큰, 02_의도분석.md v20 준비) 을 올림
MIN_OVERLAP = 0.2          # 질문 내용어 Jaccard 하한 (retrieval.FAQ_MIN_OVERLAP 과 같은 기준)
HEADER = "[답변 문체 예시 — 사실은 쓰지 말고 말투·용어만 참고]"
RULES = ("- 다른 고객 질문의 공식 FAQ 답변이다. 문장 끝맺음·어휘만 참고하고, ○ 값·조건은 이 고객의 사실이 아니다.\n"
         "- [조회 결과]의 상태·날짜·금액 표기와 [정책 문서]의 기한·절차는 예시 말투보다 우선해 그대로 쓴다.")
# 사건 신고·처리 요청형 FAQ('파손되어 도착했어요')는 사건·행동 의도에만 예시로 씀 — 단순 조회에 사건 안내 말투가 섞이지 않게
INCIDENT_INTENTS = {"배송사고", "배송지연", "보상요구", "주문취소", "반품문의", "교환문의"}
_NUM = re.compile(r"\d[\d,.]*\d|\d")
_SENT_END = re.compile(r"(?<=[.!?。])\s+")


def mask_numbers(text):
    """'4,500원' → '○원', '9일' → '○일', '10월 2일' → '○월 ○일' (단위·문형은 남기고 값만 가림)"""
    return _NUM.sub("○", text)


def clip(text, limit):
    """limit 글자 안에서 문장 단위로 자름. 첫 문장부터 길면 글자 단위로 자르고 '…'"""
    if len(text) <= limit:
        return text
    out = ""
    for sent in _SENT_END.split(text):
        if len(out) + len(sent) + 1 > limit:
            break
        out = f"{out} {sent}".strip()
    return out or text[:limit - 1] + "…"


def estimate_tokens(text):
    return math.ceil(len(text) * TOKENS_PER_CHAR)


def style_pool(today=None, faqs=None):
    """예시 후보 FAQ 와 제외 목록 → (후보, [(faq_id, 사유)]). 사건 신고형 질문도 공식 말투 예시로는 쓸 수 있어 남김
    (v18 빠른 경로의 eligible_faqs 는 '그대로 답해도 되는가'라 더 엄격하다)"""
    from core.guard import find_injection  # guard 가 perf 를 import — faq_cache 와 같이 함수 안에서
    today = today or DEFAULT_NOW.date()
    meta = {d["meta"]["doc_id"]: d["meta"] for d in POLICY_DOCS}
    keep, excluded = [], []
    for f in faqs if faqs is not None else FAQS:
        bad = [r for r in f.get("related_docs") or [] if r not in meta or not is_active(meta[r], today)]
        if f.get("status") != "published":
            excluded.append((f["faq_id"], f"상태 {f.get('status')} (게시중 아님)"))
        elif bad:
            excluded.append((f["faq_id"], "관련 문서 비유효: " + ", ".join(bad)))
        elif find_injection(f["answer"]):
            excluded.append((f["faq_id"], "답변에 지시문 표지"))
        else:
            keep.append(f)
    return keep, excluded


def _tokens(text):
    from core import retrieval  # Kiwi 형태소 내용어 (v14 검색과 같은 토크나이저 — 새 모델 없음)
    return retrieval.tokenize(text)


def rank(query, faqs, tokenizer=None):
    """[(FAQ, BM25 점수, Jaccard)] 점수순. 내용어가 하나도 안 겹치면 빠짐"""
    from rank_bm25 import BM25Okapi
    tok = tokenizer or _tokens
    if not faqs:
        return []
    docs = [tok(f["question"]) for f in faqs]
    q = tok(query)
    if not q or not any(docs):
        return []
    scores = BM25Okapi([d or ["_"] for d in docs]).get_scores(q)
    qs, out = set(q), []
    for f, d, s in zip(faqs, docs, scores):
        ds = set(d)
        common = qs & ds
        if common:
            out.append((f, float(s), len(common) / len(qs | ds)))
    return sorted(out, key=lambda x: (-x[1], -x[2], -(x[0].get("view_count") or 0)))


@dataclass
class StylePick:
    examples: list = field(default_factory=list)   # [{"faq_id", "category", "question", "answer", "score", "overlap", "intent"}]
    excluded: list = field(default_factory=list)   # [(faq_id, 사유)] — 이번 질문의 상위 후보 중 뺀 것만 (trace 를 짧게)
    reason: str = ""                               # 예시가 없을 때 이유

    def block(self):
        """답변 프롬프트 블록 (예시 없으면 빈 문자열)"""
        if not self.examples:
            return ""
        body = "\n".join(f'예시 {i}) Q: {e["question"]}\nA: {e["answer"]}' for i, e in enumerate(self.examples, 1))
        return f"\n\n{HEADER}\n{RULES}\n{body}"

    def tokens(self):
        return estimate_tokens(self.block())

    def line(self):
        """trace 한 줄"""
        if not self.examples:
            return f"문체 예시 없음: {self.reason}"
        shown = " · ".join(f'{e["faq_id"]}({e["category"]} · {e["intent"]} · 유사도 {e["overlap"]:.2f})' for e in self.examples)
        cut = f' · 제외 {", ".join(f"{i} {r}" for i, r in self.excluded)}' if self.excluded else ""
        return f"문체 예시 {shown} · 약 {self.tokens()}토큰{cut}"

    def decisions(self):
        """운영 영역 span.decide_all 용 (무엇, 이유, 누가, 개입, 근거)"""
        if not self.examples:
            return [("문체 예시 없음", self.reason, "code", False, ["faq.json"])]
        return [(f'문체 예시 {e["faq_id"]}', f'{e["intent"]} → 범주 {e["category"]} · 질문 유사도 {e["overlap"]:.2f} · 숫자 가림',
                 "code", False, [e["faq_id"], *e.get("related_docs", [])]) for e in self.examples]


def pick(query, intents, today=None, exclude=(), n=MAX_EXAMPLES, mask=True, faqs=None, tokenizer=None):
    """질문·의도로 문체 예시 FAQ 를 고름 → StylePick. exclude = 이미 [FAQ 보조] 로 들어간 FAQ ID"""
    cats = {i: INTENT_CATEGORIES.get(i, ()) for i in dict.fromkeys(intents)}
    if not any(cats.values()):
        return StylePick(reason=f"의도 {list(intents)} 에 맞는 FAQ 범주 없음")
    from core.faq_cache import _ACTION_FAQ  # v18 과 같은 '1인칭 사건 신고·처리 요청형 질문' 판정 (한 곳에서)
    from core.guard import _neutralize      # v9 wrap_docs 와 같은 2차 방어 (태그 탈출·지시문 줄 제거)
    pool, _ = style_pool(today, faqs)
    wanted = {c for cs in cats.values() for c in cs}
    incident_ok = bool(INCIDENT_INTENTS & set(cats))
    pool = [f for f in pool if f.get("category") in wanted and (incident_ok or not _ACTION_FAQ.search(f["question"].strip()))]
    ranked = rank(query, pool, tokenizer)
    excluded, usable = [], []
    for f, score, overlap in ranked[:8]:
        if f["faq_id"] in set(exclude):
            excluded.append((f["faq_id"], "이미 [FAQ 보조]"))
        elif overlap < MIN_OVERLAP:
            excluded.append((f["faq_id"], f"유사도 {overlap:.2f} < {MIN_OVERLAP}"))
        else:
            usable.append((f, score, overlap))
    chosen = []
    per_intent = 1 if len([i for i, c in cats.items() if c]) > 1 else n  # 의도 여럿이면 의도마다 1개
    for intent, cs in cats.items():
        for f, score, overlap in [u for u in usable if u[0]["category"] in cs][:per_intent]:
            if len(chosen) < n and f["faq_id"] not in {e["faq_id"] for e in chosen}:
                answer = _neutralize(clip(f["answer"], MAX_ANSWER_CHARS))
                chosen.append({"faq_id": f["faq_id"], "category": f["category"], "intent": intent, "score": score, "overlap": overlap,
                               "question": _neutralize(clip(f["question"], MAX_QUESTION_CHARS)), "related_docs": f.get("related_docs") or [],
                               "answer": mask_numbers(answer) if mask else answer})
    sp = StylePick(chosen, excluded, "" if chosen else "범주가 맞고 질문이 충분히 비슷한 게시중 FAQ 없음")
    while len(sp.examples) > 1 and sp.tokens() > MAX_BLOCK_TOKENS:  # 토큰 상한 — 뒤 예시부터 뺌
        dropped = sp.examples.pop()
        sp.excluded.append((dropped["faq_id"], f"토큰 상한 {MAX_BLOCK_TOKENS}"))
    return sp
