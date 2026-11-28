"""FAQ 빠른 경로 — 시맨틱 캐시 (플래그 faq_cache, v18 후보) · 7 성능

자리: v9 입력 가드 **뒤** · 의도 분석(LLM) **앞**. 적중하면 게시중 FAQ 의 공식 답변을 LLM 0회로 돌려주고, v9 출력 가드만 거친다.

판단 순서 (모두 코드 — LLM 없음. 판단마다 Decision 에 무엇·왜·근거를 남겨 span decide 로 기록)
 1) 건너뛰기 규칙 `skip_reason` — 개인화(주문번호·1인칭 소유·내 주문 지시·세션 고객의 주문 상품명/카테고리/등급·이력의 특정 주문),
    처리 요청(취소해 주세요 등), 개인 상황 진술(받은 지 열흘), 시간 의존(지금·오늘), 이력에 기댄 후속 질문.
    오적중(개인 질문에 일반 FAQ 답)이 가장 큰 위험이라 **임베딩보다 먼저** 본다.
 2) 캐시 대상 FAQ `eligible_faqs` — published 만, 관련 문서가 모두 현재 유효(approved·적용 기간), 사건·처리 요청형 FAQ 제외,
    상담 가능 시간처럼 '지금'을 묻는 FAQ 제외, 답변에 지시문 표지가 있으면 제외. 제외 사유는 목록으로 남긴다.
 3) 질문 임베딩 코사인 유사도 1위 ≥ THRESHOLD 이고 2위(다른 답변의 FAQ)와의 차이 ≥ MARGIN 이면 적중.
    THRESHOLD·MARGIN·MODEL 은 experiments/faq_cache_threshold.py 로 데이터에서 정했다 (07_성능.md 'v18 FAQ 빠른 경로').

FAQ 임베딩은 첫 사용(또는 warmup) 때 1회 계산해 메모리에 둔다. 앱·러너 워밍업에 warmup() 을 넣는다.
모델은 로컬 Hugging Face 캐시만 쓴다 (HF_HUB_OFFLINE=1, 다운로드하지 않음).
"""
import os
import re
import time
from dataclasses import dataclass, field

import numpy as np

from core.data import DEFAULT_NOW, POLICY_DOCS, load_json
from core.perf import mentions, said_words
from core.search import is_active

os.environ.setdefault("HF_HUB_OFFLINE", "1")  # 로컬 캐시 모델만 (다운로드 금지)

# (모델 ID, 질의 접두어) — e5 는 대칭 과제에 'query: ' 를 양쪽에 붙인다
MODELS = {"ko-sroberta": ("jhgan/ko-sroberta-multitask", ""),
          "e5-small": ("intfloat/multilingual-e5-small", "query: "),
          "bge-m3": ("BAAI/bge-m3", ""),
          "KURE-v1": ("nlpai-lab/KURE-v1", "")}
MODEL = "ko-sroberta"   # 실험으로 선택 (07_성능.md 표)
THRESHOLD = 0.88        # 실험으로 선택: 오적중 0 을 지키는 가장 낮은 값(0.87) + 안전폭 0.01 (2분할 교차 확인에서 0.86 은 오적중 1)
MARGIN = 0.05           # 1위·2위 FAQ 유사도 차이가 이보다 작으면 '어느 FAQ 인지 애매' → 건너뜀

FAQS = load_json("knowledge/faq.json")
GRADE_WORDS = {"실버", "골드", "VIP"}   # '일반'은 흔한 낱말이라 고객 등급 신호로 쓰지 않음

# ------------------------------------------------------------------ 1) 건너뛰기 규칙 (개인화·처리 요청·시간·후속)
_ID = re.compile(r"ORD-\d{8}-\d{4}|CP-\d{5}|(?<!\d)\d{10,14}(?!\d)")          # 주문번호·쿠폰 ID·운송장
_NOUNS = r"(주문|택배|상품|물건|배송|쿠폰|적립금|포인트|등급|계정|환불|반품|교환|결제|카드|주소|아이디|정보|짐|박스|소포)"
_PERSONAL = [
    ("1인칭 소유", re.compile(r"(?:^|[\s,.!?])(내|제|저의|나의|우리|저희)\s*" + _NOUNS)),
    ("1인칭 소유", re.compile(r"(?:^|[\s,.!?])(내|제|나|저)\s*(거|것|꺼|껀)(?![가-힣])")),
    ("내가 한 주문", re.compile(r"(제가|내가|저희가|우리가)\s*(산|샀|주문|시킨|시켰|구매|받은|받았|결제|신청|반품|교환|취소|쓴|썼)")),
    ("특정 주문 지시", re.compile(r"(방금|아까|어제|그저께|지난주|지난번|저번에?|얼마 ?전|며칠 ?전|오늘)\s*(주문|산|샀|시킨|시켰|구매|받은|받았|결제|온)")),
    ("특정 주문 지시", re.compile(r"(주문|구매|결제|신청|반품|교환|취소|환불)(한|했던|하신|된|시킨)\s*(거|것|건|게|상품|물건|주문)")),
    ("특정 주문 지시", re.compile(r"(산|샀던|시킨|주문한|보낸)\s*(거|것|건|게|물건|상품)")),
    ("특정 상품 지시", re.compile(r"(?:^|[\s,.!?])(이거|이건|이걸|저거|요거)(?![가-힣])")),
    ("개인 상황 진술", re.compile(r"(받은|산|주문한|시킨|신청한)\s*지|\d+\s*(일|주|달|개월|시간)\s*(됐|지났|넘었|째)"
                               r"|(반품|교환|취소|환불|주문|구매|결제|신청)(했는데|했어요|했더니|했던)")),
    ("내 처리 상태 문의", re.compile(r"(되었나요|됐나요|되었는지|됐는지|처리됐|처리되었)")),
    ("내 보유 조회", re.compile(r"(얼마|몇\s*(장|개|포인트|점))\s*(있|남|쌓였|모였)|잔액|남은\s*(적립금|쿠폰|포인트)")),
    ("내 배송 상태 문의", re.compile(r"(언제|아직|왜).{0,10}(와요|오나요|올까요|와\?|오는지|오는 지|도착하나요|도착해요|도착했|도착하는지"
                                  r"|안\s*와|안\s*왔|배송중이|출고됐|들어와요|들어오나요)|어디쯤")),
    ("사건 신고", re.compile(r"(못|안)\s*(받았|왔|와요|오네|옴)|떴는데|붙었|파손됐|깨져|고장|늦어서|늦게\s*(왔|와서|오네)|늦었는데"
                          r"|배송\s*완료(라는데|인데|로\s*나오는데|라고)|(문|집)\s*앞에\s*(없|안)")),
    # MAN-001 E01(법적 분쟁)·E02(안전사고)·E03(격앙) 신호 — 캐시가 답하면 상담원 연결 판단을 건너뛰게 됨
    ("에스컬레이션 신호", re.compile(r"소송|고소|소비자원|언론|제보|변호사|다쳤|다침|화상|화재|불이\s*났|폭발|감전|화나|짜증|열받|어이없")),
    ("처리 요청", re.compile(r"(주세요|줘요|해줘|해 줘|해주실|해주시|할게요|할래요|을래요|하고\s*싶|싶어요|싶은데|원해요|부탁|멈춰|보내지\s*마)")),
]
_INFO_REQUEST = re.compile(r"(알려|말해|가르쳐|안내해|설명해)\s*(주세요|줘요|주실래요|줘)")  # 정보만 묻는 '알려주세요'는 처리 요청이 아님
_TIME = re.compile(r"지금|오늘|현재|당장|이따|금방|이번\s*주|내일까지")   # '지금 상담 가능?' 류 — 현재 시각이 필요한 질문
_COMPOUND = re.compile(r"그리고|또한|그런데|근데|아울러")                 # 질문 두 개 — FAQ 답변 하나로는 절반만 답함

# 핵심 낱말(슬롯) — 질의에 나온 슬롯이 FAQ 질문·답변에 하나도 없으면 다른 질문으로 본다.
# 임베딩은 '반품 ↔ 교환', '골드 ↔ 실버', '옷 ↔ 신발'처럼 한 낱말만 다른 질문을 거의 같게 본다 (실험의 근접 오답 오적중 원인).
SLOTS = {
    "반품·환불": r"반품|환불|돌려보내|반송|돌려받", "교환": r"교환", "취소": r"취소", "쿠폰": r"쿠폰", "적립금": r"적립금|포인트",
    "실버": r"실버", "골드": r"골드", "VIP": r"VIP|vip", "새벽배송": r"새벽", "설치": r"설치", "해외": r"해외",
    "제주·도서산간": r"제주|도서산간|섬|울릉", "신발": r"신발|운동화|구두|슬리퍼|부츠", "화장품": r"화장품|스킨|로션|세럼|립스틱",
    "가구": r"가구|소파|책상|식탁|의자", "도서·음반": r"책|도서|음반|LP", "위생용품": r"속옷|수영복|언더웨어|위생",
    "전자제품": r"전자|가전|TV|티비|노트북|태블릿|컴퓨터", "신선식품": r"신선|과일|정육|생선|채소", "냉동식품": r"냉동",
    "의류": r"옷|의류|티셔츠|바지|니트|코트", "Final Sale": r"[Ff]inal\s*[Ss]ale|파이널",
}


def slots(text):
    return {name for name, pattern in SLOTS.items() if re.search(pattern, text)}


def slot_mismatch(query, faq):
    """질의의 슬롯 중 FAQ 질문·답변에 없는 것 (비면 일치)"""
    return slots(query) - slots(faq["question"] + " " + faq["answer"])
_FOLLOW_UP = re.compile(r"(?:^|\s)(그거|그건|그걸|그것|그 주문|그 상품|그럼|아까|위에|말씀하신|이것도|그것도)")


def history_text(history, n=4):
    """최근 n 개 메시지의 텍스트 (role 상관없이)"""
    return " ".join((m.get("content") or m.get("text") or "") for m in list(history or [])[-n:])


def _personal_pattern(text):
    text = _INFO_REQUEST.sub(" ", text)
    for label, pattern in _PERSONAL:
        m = pattern.search(text)
        if m:
            return label, m.group(0).strip()
    return None


def skip_reason(query, history=None, orders=(), customer=None):
    """캐시를 쓰면 안 되는 질문인지 (코드만). 반환: (종류, 근거 문구) 또는 None
    orders = 세션 고객의 주문 목록, customer = 세션 고객 (등급). 판단 순서는 '틀리면 위험한 것' 먼저."""
    q = query or ""
    m = _ID.search(q)
    if m:
        return "주문번호·식별자", m.group(0)
    hit = _personal_pattern(q)
    if hit:
        return hit
    words = said_words(q)
    for o in orders or ():
        for item in o.get("items", []):
            if mentions(item["product_name"], words):
                return "내 주문 상품명", f'{item["product_name"]} ({o["order_id"]})'
            if item.get("category") and item["category"] in q:
                return "내 주문 카테고리", f'{item["category"]} ({o["order_id"]})'
    grade = (customer or {}).get("grade")
    if grade in GRADE_WORDS and grade in q:
        return "내 등급", grade
    m = _TIME.search(q)
    if m:
        return "시간 의존", m.group(0)
    m = _COMPOUND.search(q)
    if m:
        return "복합 질문", m.group(0)
    if history:
        past = history_text(history)
        if _ID.search(past):
            return "이력의 특정 주문", _ID.search(past).group(0)
        users = " ".join((x.get("content") or x.get("text") or "") for x in list(history)[-4:] if x.get("role") in ("user", "customer"))
        if _personal_pattern(users):
            return "이력의 개인 질문", _personal_pattern(users)[1]
        m = _FOLLOW_UP.search(q)
        if m:
            return "이력에 기댄 후속 질문", m.group(0).strip()
    return None


# ------------------------------------------------------------------ 2) 캐시 대상 FAQ
_ACTION_FAQ = re.compile(r"(싶어요|었어요|았어요|했어요|왔어요|됐어요|이에요|같아요|달라요)[.!]?$")  # 1인칭 사건 신고·처리 요청형 질문
_NOW_FAQ = re.compile(r"주말에도|오늘|지금|당일|언제\s*가능")                                  # '지금'을 묻는 데 쓰이는 FAQ


def eligible_faqs(today=None, faqs=None):
    """캐시가 답해도 되는 FAQ 와 제외 목록. 반환: (대상 FAQ 목록, [(faq_id, 질문, 사유)])"""
    from core.guard import find_injection  # guard 는 perf 를 import — 순환을 피해 함수 안에서
    today = today or DEFAULT_NOW.date()
    meta = {d["meta"]["doc_id"]: d["meta"] for d in POLICY_DOCS}
    keep, excluded = [], []
    for f in faqs if faqs is not None else FAQS:
        bad = [r for r in f.get("related_docs") or [] if r not in meta or not is_active(meta[r], today)]
        if f.get("status") != "published":
            why = f"상태 {f.get('status')} (게시중 아님)"
        elif bad:
            why = "관련 문서가 현재 유효하지 않음: " + ", ".join(f"{r}({meta[r]['status'] if r in meta else '없음'})" for r in bad)
        elif _ACTION_FAQ.search(f["question"].strip()):
            why = "1인칭 사건 신고·처리 요청형 — 주문 확인·에스컬레이션(E07·E08 등)이 필요"
        elif _NOW_FAQ.search(f["question"]):
            why = "시간 의존 — '지금·오늘·주말에도'를 묻는 데 쓰여 현재 시각 판단이 필요"
        elif find_injection(f["answer"]):
            why = "답변에 지시문 표지 — " + ", ".join(find_injection(f["answer"]))
        else:
            keep.append(f)
            continue
        excluded.append((f["faq_id"], f["question"], why))
    return keep, excluded


# ------------------------------------------------------------------ 3) 임베딩 · 판정
@dataclass
class Decision:
    hit: bool
    kind: str                          # 적중 / 건너뜀 / 유사도 미달 / 애매
    reason: str
    faq: dict | None = None
    score: float | None = None
    runner_up: tuple | None = None     # (faq_id, 유사도)
    basis: list = field(default_factory=list)
    ms: float = 0.0                    # 판정에 걸린 시간 (질의 인코딩 포함)

    @property
    def answer(self):
        return self.faq["answer"] if self.hit and self.faq else None

    def line(self):
        """trace 한 줄"""
        top = f' · 1위 {self.faq["faq_id"]} {self.score:.3f}' if self.faq and self.score is not None else ""
        second = f" · 2위 {self.runner_up[0]} {self.runner_up[1]:.3f}" if self.runner_up else ""
        return f"FAQ 빠른 경로 {self.kind}: {self.reason}{top}{second} ({self.ms:.0f}ms)"


def sentence_encoder(model=MODEL):
    """로컬 캐시의 SentenceTransformer 로 '문장 목록 → 정규화 벡터' 함수를 만듦.
    캐시 스냅샷에 풀링 설정이 빠진 모델(e5-small)은 transformers 평균 풀링으로 대신한다 (e5 권장 방식)"""
    model_id, prefix = MODELS[model]
    try:
        from sentence_transformers import SentenceTransformer
        st = SentenceTransformer(model_id, device="cpu")
        return lambda texts: np.asarray(st.encode([prefix + t for t in texts], normalize_embeddings=True, batch_size=16))
    except TypeError:
        return _mean_pool_encoder(model_id, prefix)


def _mean_pool_encoder(model_id, prefix):
    import torch
    from transformers import AutoModel, AutoTokenizer
    tok = AutoTokenizer.from_pretrained(model_id, local_files_only=True)
    net = AutoModel.from_pretrained(model_id, local_files_only=True).eval()

    def encode(texts):
        out = []
        for i in range(0, len(texts), 16):
            batch = tok([prefix + t for t in texts[i:i + 16]], padding=True, truncation=True, max_length=256, return_tensors="pt")
            with torch.no_grad():
                hidden = net(**batch).last_hidden_state
            mask = batch["attention_mask"].unsqueeze(-1).float()
            vec = (hidden * mask).sum(1) / mask.sum(1)
            out.append(torch.nn.functional.normalize(vec, dim=-1).numpy())
        return np.concatenate(out) if out else np.zeros((0, 1))
    return encode


class FaqCache:
    """게시중 FAQ 질문 임베딩을 메모리에 두고 질의와 비교. encoder 를 주면 그것을 씀 (테스트용 가짜 인코더 등)"""

    def __init__(self, model=MODEL, threshold=THRESHOLD, margin=MARGIN, today=None, encoder=None, faqs=None, require_warm=False):
        self.model, self.threshold, self.margin, self.require_warm = model, threshold, margin, require_warm
        self.faqs, self.excluded = eligible_faqs(today, faqs)
        self._encoder, self.matrix, self.load_sec = encoder, None, 0.0

    def warmup(self):
        """모델 로딩 + FAQ 임베딩 1회 계산 → 걸린 초"""
        if self.matrix is None:
            t0 = time.perf_counter()
            if self._encoder is None:
                self._encoder = sentence_encoder(self.model)
            self.matrix = self._encoder([f["question"] for f in self.faqs]) if self.faqs else np.zeros((0, 1))
            self.load_sec = time.perf_counter() - t0
        return self.load_sec

    def ranked(self, query, k=3):
        """[(FAQ, 유사도)] 상위 k"""
        self.warmup()
        if not self.faqs:
            return []
        sims = self.matrix @ self._encoder([query])[0]
        order = np.argsort(-sims)[:k]
        return [(self.faqs[i], float(sims[i])) for i in order]

    def lookup(self, query, history=None, orders=(), customer=None):
        t0 = time.perf_counter()
        skip = skip_reason(query, history, orders, customer)
        if skip:
            return Decision(False, "건너뜀", f"{skip[0]} — '{skip[1]}'", basis=["코드 규칙 (LLM 없음)"],
                            ms=(time.perf_counter() - t0) * 1000)
        ms = lambda: (time.perf_counter() - t0) * 1000
        if self.require_warm and self.matrix is None:  # 빠른 경로가 파이프라인보다 느려지면 안 됨 — 모델 로딩(수십~백여 초)을 요청 중에 하지 않음
            return Decision(False, "준비 안 됨", "임베딩 모델 워밍업 전 → 기존 파이프라인", ms=ms())
        ranked = self.ranked(query, k=5)
        if not ranked:
            return Decision(False, "유사도 미달", "캐시 대상 FAQ 없음", ms=ms())
        top = [(f, s) for f, s in ranked if not slot_mismatch(query, f)]  # 핵심 낱말이 맞는 FAQ 만 후보
        if not top:
            f, s = ranked[0]
            return Decision(False, "슬롯 불일치", f"질의의 {', '.join(sorted(slot_mismatch(query, f)))} 이(가) FAQ 에 없음",
                            f, s, None, [f["faq_id"]], ms())
        (best, s1), rest = top[0], top[1:]
        other = next(((f, s) for f, s in rest if f["answer"] != best["answer"]), None)
        runner = (other[0]["faq_id"], other[1]) if other else None
        basis = [best["faq_id"], *best.get("related_docs", [])]
        if s1 < self.threshold:
            return Decision(False, "유사도 미달", f"임계값 {self.threshold:.2f} 미만", best, s1, runner, basis, ms())
        if other and s1 - other[1] < self.margin:
            return Decision(False, "애매", f"1·2위 차이 {s1 - other[1]:.3f} < {self.margin:.2f} (다른 답변의 FAQ 가 가까움)",
                            best, s1, runner, basis, ms())
        return Decision(True, "적중", f"유사도 {s1:.3f} ≥ {self.threshold:.2f} · 개인화 아님 → 공식 답변 (LLM 0회)",
                        best, s1, runner, basis, ms())


_CACHES = {}


def get_cache(model=MODEL):
    """모델당 프로세스에 하나 (앱·러너·workflow 가 공유). 워밍업 전이면 lookup 은 '준비 안 됨'으로 건너뜀 (require_warm)
    lru_cache 를 쓰지 않는다 — get_cache() 와 get_cache("ko-sroberta") 가 다른 키가 되어 워밍업한 캐시를 못 찾는 버그가 있었음"""
    if model not in _CACHES:
        _CACHES[model] = FaqCache(model, require_warm=True)
    return _CACHES[model]


def warmup(model=MODEL):
    """앱·러너 시작 시 1회 — 모델 로딩 + FAQ 임베딩 (지연 측정에서 뺌) → 걸린 초"""
    return get_cache(model).warmup()
