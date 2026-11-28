"""지식 검색 v2 (smart_search) — '어떤 문서를 찾을지'를 정한다

후보   : 현행 문서만 (approved + 적용 기간, core.search.is_active). 다른 현행 문서가 대체(supersedes)한 문서도 뺀다.
         구버전 문서에 더 잘 맞는 질의(예: '5만원 아니었나요?')는 superseded_by 체인을 따라 현행 문서로 넘긴다.
순위   : BM25(Kiwi 형태소 내용어 · 제목 2회 가중) 순위 3개를 RRF 로 합친다.
         ① 질의만  ② 질의 + 의도 설명  ③ ②를 의도 → 문서 분류(SHIP·REF·CPN·TOS·MAN) 안으로 좁힌 것 (라우팅)
         의도 분류가 틀려도 ①의 1위 문서는 항상 남긴다 (분류 오류 내성).
연결   : 시스템 데이터가 직접 가리키는 문서는 순위와 별개로 먼저 넣는다.
         대상 주문의 반품 조건 policy_refs · 클레임/배송 기록의 policy · 배송 유형/배송지 지역(=배송 문서 제목) · 에스컬레이션 코드
FAQ    : 순위에는 쓰지 않고(개발셋에서 top-1 정확도를 떨어뜨림) 보조 근거로만 1개 —
         게시중 + 이번에 고른 현행 문서에 직접 연결 + 질문이 충분히 비슷할 때만
반환   : SearchResult — 문서마다 점수와 고른 이유(trace 에만), 보조 근거 FAQ([FAQ 보조] 프롬프트 블록), trace 문장

사용:
    warmup()                                  # 러너·앱 시작 시 1회 (Kiwi 로딩·색인, 지연 측정에서 제외)
    found = search(query, intents, today=now.date(), orders=orders, intent_desc=INTENTS, escalation=code)
    res.trace += found.trace_lines()          # 고른 이유(연결·BM25·라우팅)는 trace 에만
    docs, faqs = split_faq(found.as_docs())   # 정책 문서 / [FAQ 보조] (프롬프트용, 이유 문구 없음)
"""
import re
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache

from rank_bm25 import BM25Okapi

from core.data import POLICY_DOCS, RETURNS, ROOT, SHIPMENTS, load_json
from core.search import is_active

K = 3               # 순위에서 가져올 문서 수 (연결 문서와 별도)
MAX_DOCS = 5        # 연결 문서 포함 최대 문서 수 (답변 프롬프트 토큰 상한)
K_RRF = 60          # RRF 표준 상수
TITLE_WEIGHT = 2    # 제목을 본문 앞에 몇 번 반복해 색인할지
FAQ_TOP = 5         # 보조 근거 후보로 볼 상위 FAQ 수
FAQ_MIN_OVERLAP = 0.2  # 보조 근거 FAQ 의 최소 질문 유사도 (내용어 Jaccard)
DOC_ID_RE = re.compile(r"\b(?:SHIP|REF|CPN|TOS|MAN)-\d{3}\b")
KIWI_TAGS = ("NNG", "NNP", "NR", "SL", "SN", "SH", "XR", "VV", "VA", "MAG")  # 내용어만 (조사·어미 제외)

# 의도 → 문서 분류(doc_id 접두어). SHIP 배송 · REF 취소/반품/교환/환불 · CPN 쿠폰/보상 · TOS 약관(적립금·등급) · MAN 상담 운영
INTENT_ROUTES = {
    "배송조회": ("SHIP",), "배송지연": ("SHIP", "CPN"), "배송문의": ("SHIP",), "배송비문의": ("SHIP",),
    "배송지변경": ("SHIP",), "배송사고": ("SHIP", "MAN"),
    "주문취소": ("REF",), "반품문의": ("REF",), "교환문의": ("REF",), "환불조회": ("REF",),
    "쿠폰문의": ("CPN",), "적립금문의": ("TOS",), "회원등급": ("TOS",),
    "보상요구": ("CPN", "MAN"), "상담원연결": ("MAN",),
}
# 연결 문서: 어떤 기록을 볼지 = workflow 가 그 의도에서 조회하는 기록과 같은 기준
RETURN_INTENTS = {"반품문의", "교환문의", "주문취소"}                   # 상품 반품 조건 (get_return_conditions)
CLAIM_INTENTS = {"환불조회", "반품문의", "교환문의", "쿠폰문의"}        # 주문 상세의 클레임·환불 차감 (get_order)
SHIPPING_INTENTS = {"배송조회", "배송지연", "배송문의", "배송비문의", "배송지변경", "배송사고", "보상요구"}  # get_shipment
DELIVERY_TYPE_INTENTS = SHIPPING_INTENTS | {"주문취소"}                # 새벽배송 취소 기한 (REF-003 4항 → SHIP-006)
DEFAULT_VALUES = {"일반", None, ""}                                     # 기본값은 별도 문서가 없음


# ---------------------------------------------------------------- 결과 형식


@dataclass
class Hit:
    doc_id: str
    title: str
    status: str
    text: str
    meta: dict
    score: float                                   # RRF 결합 점수 (연결 문서는 0 일 수도 있음)
    reasons: list[str] = field(default_factory=list)

    def why(self):
        return " · ".join(self.reasons) or "-"


@dataclass
class SearchResult:
    hits: list[Hit]
    faqs: list[dict]                               # 보조 근거 FAQ
    routes: list[str]                              # 의도로 정한 문서 분류

    def doc_ids(self):
        return [h.doc_id for h in self.hits]

    def as_docs(self, with_faq=True):
        """기존 search_knowledge 반환 형식 [{doc_id, status, title, text}] — 고른 이유는 넣지 않음 (trace 에만, C5-2).
        FAQ 는 맨 뒤 (kind=faq, status=published) → split_faq 로 나눔"""
        docs = [{"doc_id": h.doc_id, "status": h.status, "title": h.title, "text": h.text} for h in self.hits]
        return docs + (self.faqs if with_faq else [])

    def faq_text(self):
        return faq_block(self.faqs)

    def trace_lines(self):
        lines = [f'검색 라우팅: {"·".join(self.routes) or "없음(전체)"}']
        lines += [f"검색 {n}. {h.doc_id} {h.title} — {h.why()}" for n, h in enumerate(self.hits, 1)]
        lines += [f'보조 FAQ: {f["faq_id"]} {f["question"]} ({", ".join(f["docs"])} 연결 · 유사도 {f["overlap"]:.2f})'
                  for f in self.faqs]
        return lines


# ---------------------------------------------------------------- 색인 (처음 검색할 때 한 번만 만듦)


@lru_cache(maxsize=1)
def _kiwi():
    from kiwipiepy import Kiwi
    return Kiwi()


@lru_cache(maxsize=4096)
def _tokens(text):
    return tuple(t.form for t in _kiwi().tokenize(text) if t.tag.split("-")[0] in KIWI_TAGS)


def tokenize(text):
    """Kiwi 형태소 분석 → 내용어(명사·동사/형용사 어간·외국어·숫자 등)"""
    return list(_tokens(text))


def _body(text):
    """'## [SHIP-001] 기본 배송 정책' 헤더 제거 (문서 ID 는 검색 신호가 아님)"""
    return re.sub(r"^## \[[^\]]+\]\s*", "", text).strip()


FAQS = [f for f in load_json("knowledge/faq.json") if f["status"] == "published"]  # outdated FAQ 는 아예 제외


def current_docs():
    """지금의 정책 문서 {doc_id: 문서} — 매번 POLICY_DOCS 에서 읽음 (문서가 추가·수정되면 색인도 다시 만들어짐)"""
    return {d["meta"]["doc_id"]: d for d in POLICY_DOCS}


def _doc_index(docs, title_weight=TITLE_WEIGHT):
    """전체 문서(구버전 포함) BM25 → (doc_id 목록, 색인). 구버전 점수를 현행 문서로 넘기려고 함께 색인 (내보내는 건 현행뿐).
    문서 구성(ID·제목·본문)이 같으면 캐시를 그대로 씀"""
    return _build_index(title_weight, tuple((i, d["meta"].get("title") or "", d["text"]) for i, d in docs.items()))


@lru_cache(maxsize=8)
def _build_index(title_weight, items):
    return [i for i, _, _ in items], BM25Okapi([tokenize((t + " ") * title_weight + _body(x)) for _, t, x in items])


@lru_cache(maxsize=1)
def _faq_index():
    """FAQ 질문 BM25 + 질문별 내용어 집합 (유사도 계산용)"""
    tokens = [tokenize(f["question"]) for f in FAQS]
    return BM25Okapi(tokens), [set(t) for t in tokens]


# ---------------------------------------------------------------- 현행 문서 · supersedes


def active_ids(today, docs=None):
    """현행 문서 ID. today=None 이면 status 만 봄. 다른 현행 문서가 supersedes 로 대체한 문서는 뺌 (상태 갱신 누락 방어)"""
    docs = docs or current_docs()
    ids = {i for i, d in docs.items() if (is_active(d["meta"], today) if today else d["meta"].get("status") == "approved")}
    replaced = {docs[i]["meta"].get("supersedes") for i in ids}
    return {i for i in ids if i not in replaced}


def successor(doc_id, active, docs=None):
    """구버전 → superseded_by 체인을 따라간 현행 문서. draft·rejected 처럼 후속이 없으면 None"""
    docs, seen = docs or current_docs(), set()
    while doc_id and doc_id not in active and doc_id not in seen:
        seen.add(doc_id)
        doc_id = docs.get(doc_id, {}).get("meta", {}).get("superseded_by")
    return doc_id if doc_id in active else None


def routes_for(intents):
    return list(dict.fromkeys(p for i in intents or () for p in INTENT_ROUTES.get(i, ())))


def intent_hint(intents, intent_desc):
    """라우팅 대상 의도의 이름+설명 (예: '환불조회 이미 진행 중이거나 끝난 환불의 금액·입금 시점·차감 사유')"""
    return " ".join(f"{i} {intent_desc.get(i, '')}" for i in intents or () if i in INTENT_ROUTES) if intent_desc else ""


# ---------------------------------------------------------------- 순위


def _rank(scores):
    """{doc_id: 점수} → {doc_id: 0부터 시작하는 순위} (점수 0 이하는 제외)"""
    ordered = sorted((d for d, s in scores.items() if s > 0), key=lambda d: -scores[d])
    return {d: r for r, d in enumerate(ordered)}


def bm25_scores(tokens, active, title_weight=TITLE_WEIGHT, carry=True, docs=None):
    """현행 문서별 BM25 점수와 메모. carry: 구버전에 맞은 점수를 후속 현행 문서로 넘김"""
    docs = docs or current_docs()
    ids, index = _doc_index(docs, title_weight)
    raw = dict(zip(ids, index.get_scores(tokens)))
    scores, notes = {d: raw[d] for d in active}, {}
    for d, s in raw.items():
        nxt = None if d in active or not carry else successor(d, active, docs)
        if nxt and s > scores.get(nxt, 0):
            scores[nxt], notes[nxt] = s, f"구버전 {d} 대신 (superseded_by)"
    return scores, notes


def rrf(*rank_maps):
    score = {}
    for m in rank_maps:
        for d, r in m.items():
            score[d] = score.get(d, 0) + 1 / (K_RRF + r + 1)
    return score


# ---------------------------------------------------------------- 시스템 데이터가 가리키는 문서


def _cited(record):
    """기록 안에 들어 있는 정책 문서 ID (policy_refs, policy 필드 등)"""
    return DOC_ID_RE.findall(str(record)) if record else []


def _title_docs(value, active, docs):
    """배송 속성 값(새벽·설치·제주·도서산간)이 제목에 들어간 현행 배송(SHIP) 문서"""
    if value in DEFAULT_VALUES:
        return []
    return [d for d in sorted(active) if d.startswith("SHIP") and value in (docs[d]["meta"].get("title") or "")]


def linked_docs(orders, intents, active, escalation=None, docs=None):
    """대상 주문·에스컬레이션이 직접 가리키는 현행 문서 → {doc_id: 이유}. 의도와 관련된 기록만 본다"""
    want, out, docs = set(intents or ()), {}, docs or current_docs()

    def add(doc_id, why):
        doc_id = successor(doc_id, active, docs)
        if doc_id and doc_id not in out:
            out[doc_id] = why

    for o in orders or ():
        oid = o["order_id"]
        if want & RETURN_INTENTS:
            for item in o["items"]:
                for d in RETURNS.get(item["product_id"], {}).get("policy_refs", []):
                    add(d, f'{item["product_name"]} 반품 조건 policy_refs')
        if want & CLAIM_INTENTS:
            for d in _cited(o.get("claim")):
                add(d, f"{oid} 클레임 기록이 인용")
        if want & SHIPPING_INTENTS:
            for d in _cited(SHIPMENTS.get(oid)):
                add(d, f"{oid} 배송 기록이 인용")
        attrs = [("배송 유형", o.get("delivery_type"), DELIVERY_TYPE_INTENTS),
                 ("배송지 지역", (o.get("shipping_address") or {}).get("region_type"), SHIPPING_INTENTS)]
        for label, value, scope in attrs:
            for d in _title_docs(value, active, docs) if want & scope else []:
                add(d, f"{oid} {label}={value}")
    if escalation:  # 에스컬레이션 코드를 정의·언급한 문서 (MAN-001 등)
        for d in sorted(active):
            if re.search(rf"\b{escalation}\b", docs[d]["text"]):
                add(d, f"에스컬레이션 {escalation} 근거")
    return out


# ---------------------------------------------------------------- FAQ 보조 근거


def pick_faqs(q_tokens, chosen, exclude=None, n=1):
    """비슷한 게시중 FAQ 중 '이번에 고른 현행 문서에 직접 연결' + 질문 유사도(내용어 Jaccard) 기준을 넘는 것만.
    구버전 문서에만 연결된 FAQ 는 후속 문서로 넘기지 않음 (답변 내용이 옛 정책일 수 있으므로)"""
    bm25, faq_sets = _faq_index()
    scores, q = bm25.get_scores(q_tokens), set(q_tokens)
    out = []
    for i in sorted(range(len(FAQS)), key=lambda i: -scores[i])[:FAQ_TOP]:
        f = FAQS[i]
        common = [d for d in f["related_docs"] if d in chosen]
        sim = len(q & faq_sets[i]) / len(q | faq_sets[i]) if q | faq_sets[i] else 0.0
        if scores[i] > 0 and f["faq_id"] != exclude and common and sim >= FAQ_MIN_OVERLAP and len(out) < n:
            out.append({"kind": "faq", "doc_id": f["faq_id"], "faq_id": f["faq_id"], "status": f["status"],
                        "title": f["question"], "text": f'Q: {f["question"]}\nA: {f["answer"]}',
                        "question": f["question"], "answer": f["answer"], "docs": common, "overlap": round(sim, 2)})
    return out


def split_faq(items):
    """검색 결과(정책 문서 + FAQ) → (정책 문서, FAQ). 6번 sanitize_docs 를 거친 뒤 나눠도 됨"""
    return [d for d in items if d.get("kind") != "faq"], [d for d in items if d.get("kind") == "faq"]


def faq_block(faqs):
    """답변 프롬프트의 [FAQ 보조] 블록 — 정책 문서와 다르면 정책 문서가 우선 (C5-2). 고른 이유는 넣지 않음"""
    if not faqs:
        return ""
    body = "\n\n".join(f'[{f["faq_id"]}]\nQ: {f["question"]}\nA: {f["answer"]}' for f in faqs)
    return f"[FAQ 보조 — 정책 문서와 다르면 정책 문서를 따른다]\n{body}"


def warmup():
    """Kiwi 로딩 + 문서·FAQ 색인을 미리 만듦 → 걸린 초. 러너·앱 시작 시 1회 부르고 문항 지연 측정에서 뺀다"""
    t0 = time.perf_counter()
    _doc_index(current_docs())
    _faq_index()
    return time.perf_counter() - t0


# ---------------------------------------------------------------- v19 임베딩 하이브리드 (dense_hybrid)
# 12절 실험: 구어체·간접 표현처럼 정책 용어가 없는 질문(dev B)에서 v14 R@3 77% → v14 + bge-m3 ×2 87%.
# BM25·라우팅 순위에 임베딩 순위를 같은 RRF 로 더한다 (×2 = 같은 순위를 두 번). 문서 선택 규칙(현행·연결)은 그대로.

DENSE_MODEL = "BAAI/bge-m3"                         # 로컬 캐시 모델 (사용자 허락 후 다운로드, 2.29GB)
DENSE_WEIGHT = 2                                    # dev 로 정함: ×1 81% · ×2 87% · ×3 87% (dev B R@3)
DENSE_CACHE = ROOT / "outputs" / "emb_bge-m3.npz"  # 문서 임베딩 캐시 (experiments/retrieval_techniques.py 와 같은 형식)


def dense_text(doc):
    """문서 임베딩 입력: 제목 + 본문 (머리줄 제외) — 캐시 파일의 doc_texts 와 같은 형식"""
    return (doc["meta"].get("title") or "") + " " + _body(doc["text"])


class DenseIndex:
    """문서·질의 임베딩. 문서 벡터는 캐시 파일을 재사용하고 본문이 바뀌거나 새로 들어온 문서만 인코딩한다.
    질의는 prepare() 에서 1회 인코딩 (워크플로가 도구 호출 전에 부름 → 도구 타임아웃 밖). rank() 는 인코딩하지 않음"""

    def __init__(self, encoder, cache_path=None):
        import numpy as np
        self.np, self.encode, self.cache_path = np, encoder, cache_path
        self.doc_vec, self.query_vec, self.lock = {}, {}, threading.Lock()
        if cache_path and cache_path.exists():
            saved = np.load(cache_path, allow_pickle=True)
            self.doc_vec = dict(zip(saved["doc_texts"], saved["doc_mat"]))
        self.cached_docs = len(self.doc_vec)

    def ensure_docs(self, docs):
        """현재 approved 문서 중 벡터가 없는 것만 인코딩 → 새로 인코딩한 개수"""
        texts = [dense_text(d) for d in docs.values() if d["meta"].get("status") == "approved"]
        new = [t for t in dict.fromkeys(texts) if t not in self.doc_vec]
        if new:
            with self.lock:
                self.doc_vec.update(zip(new, self.encode(new)))
        return len(new)

    def save(self, docs):
        """원본 정책 문서의 벡터를 캐시 파일로 (오염 문서 주입 같은 임시 문서는 빼고)"""
        if not self.cache_path:
            return
        texts = [dense_text(d) for d in docs.values() if dense_text(d) in self.doc_vec]
        self.cache_path.parent.mkdir(exist_ok=True)
        keep = {}  # 실험 스크립트가 함께 저장한 질의 벡터(q_texts·q_mat)는 보존
        if self.cache_path.exists():
            old = self.np.load(self.cache_path, allow_pickle=True)
            keep = {k: old[k] for k in old.files if k not in ("doc_texts", "doc_mat")}
        self.np.savez(self.cache_path, doc_texts=self.np.array(texts, dtype=object),
                      doc_mat=self.np.stack([self.doc_vec[t] for t in texts]), **keep)

    def prepare(self, query):
        """질의 임베딩 → 인코딩 ms (이미 있으면 0)"""
        if query in self.query_vec:
            return 0.0
        t0 = time.perf_counter()
        vec = self.encode([query])[0]
        with self.lock:
            self.query_vec[query] = vec
        return (time.perf_counter() - t0) * 1000

    def rank(self, query, active, docs):
        """현행 문서의 임베딩 순위 {doc_id: 0부터 순위}. 준비 안 된 질의·문서가 있으면 None (도구 스레드에서 인코딩하지 않음)"""
        vec = self.query_vec.get(query)
        ids = sorted(active)
        texts = [dense_text(docs[d]) for d in ids]
        if vec is None or not ids or any(t not in self.doc_vec for t in texts):
            return None
        sims = self.np.stack([self.doc_vec[t] for t in texts]) @ vec
        return {ids[i]: r for r, i in enumerate(self.np.argsort(-sims, kind="stable"))}


_DENSE = {"index": None, "load_sec": None, "error": None}


def _bge_encoder(model_id=DENSE_MODEL):
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(model_id, device="cpu", local_files_only=True)  # 새 다운로드 금지 — 로컬 캐시만
    model.max_seq_length = 512
    return lambda texts: model.encode(list(texts), normalize_embeddings=True, batch_size=8)


def dense_warmup(encoder=None, cache_path=DENSE_CACHE):
    """앱·러너 시작 시 1회: 모델 로딩 + 문서 임베딩(캐시 재사용) → 걸린 초. 실패하면 None (검색은 임베딩 없이 동작)"""
    if _DENSE["index"] is None and _DENSE["error"] is None:
        t0 = time.perf_counter()
        try:
            index = DenseIndex(encoder or _bge_encoder(), cache_path)
            docs = current_docs()
            if index.ensure_docs(docs) and cache_path:
                index.save(docs)
            index.encode(["워밍업 질의"])  # 첫 추론의 초기화 지연(수 초)을 시작 시에 치름 — 첫 질문 지연에서 빠짐
            _DENSE.update(index=index, load_sec=time.perf_counter() - t0)
        except Exception as e:  # 모델이 없거나 로딩 실패 → 임베딩 없이 v14 와 같게
            _DENSE["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return _DENSE["load_sec"]


_PREFETCH = {}            # 질의 → (시작 시각, Future)
_PREFETCH_MAX = 64        # 검색까지 안 간 질의(빠른 경로·가드 차단)가 쌓이지 않게
_POOL = []


def dense_prefetch(query):
    """워크플로 앞단(의도 분석 전)에서 질의 임베딩을 백그라운드로 시작 — 의도 분석 LLM 호출(네트워크 대기)과 겹쳐 지연을 숨김.
    모델이 아직 안 올라왔으면 아무것도 안 함 (로딩은 시작 시 워밍업 몫)"""
    index = _DENSE["index"]
    if index is None or query in index.query_vec or query in _PREFETCH:
        return
    if not _POOL:
        from concurrent.futures import ThreadPoolExecutor
        _POOL.append(ThreadPoolExecutor(max_workers=1, thread_name_prefix="dense"))
    while len(_PREFETCH) >= _PREFETCH_MAX:
        _PREFETCH.pop(next(iter(_PREFETCH)))
    _PREFETCH[query] = (time.perf_counter(), _POOL[0].submit(index.prepare, query))


def dense_prepare(query):
    """워크플로 검색 단계(도구 호출 전): 질의·새 문서 인코딩 → (질의 인코딩 ms, 상태 문장). 미리 시작했으면 남은 시간만 기다림"""
    dense_warmup()
    index = _DENSE["index"]
    if index is None:
        return None, f"임베딩 사용 안 함 — {_DENSE['error']}"
    new_docs = index.ensure_docs(current_docs())
    note = f"bge-m3 · 문서 벡터 캐시 {index.cached_docs}개 재사용{f' · 새 문서 {new_docs}개 인코딩' if new_docs else ''}"
    pending = _PREFETCH.pop(query, None)
    if pending:
        t0 = time.perf_counter()
        try:
            ms = pending[1].result()
            waited = (time.perf_counter() - t0) * 1000
            return ms, f"질의 임베딩 {ms:.0f}ms — 의도 분석과 겹쳐 미리 계산, 검색 단계 대기 {waited:.0f}ms ({note})"
        except Exception:  # 백그라운드 실패 → 아래에서 동기로 다시
            pass
    ms = index.prepare(query)
    return ms, f"질의 임베딩 {ms:.0f}ms ({note})"


def dense_rank(query, today):
    """도구(search_knowledge) 안에서: 준비된 질의의 현행 문서 임베딩 순위 또는 None (로딩·인코딩하지 않음)"""
    index = _DENSE["index"]
    if index is None:
        return None
    docs = current_docs()
    return index.rank(query, active_ids(today, docs), docs)


# ---------------------------------------------------------------- 검색


def search(query, intents=(), today=None, k=K, orders=(), *, intent_desc=None, escalation=None, max_docs=MAX_DOCS,
           use_routes=True, use_links=True, keep_top=True, title_weight=TITLE_WEIGHT, carry=True, exclude_faq=None,
           extra_ranks=(), dense_rank=None, dense_weight=DENSE_WEIGHT):
    """현행 문서 중 질의·의도·대상 주문에 맞는 문서.
    orders: 확정된 대상 주문(모호해서 되묻는 경우는 빈 목록) · intent_desc: {의도: 설명} (workflow.INTENTS)
    use_routes·use_links·keep_top·title_weight·carry·exclude_faq 는 비교 실험용 (기본값이 서비스 설정)
    extra_ranks: 실험용 — 바깥에서 만든 순위 {doc_id: 0부터 순위} 목록(임베딩 등)을 같은 RRF 에 더함 (기본 없음 = v14 그대로)
    dense_rank: v19 dense_hybrid — 임베딩 순위 {doc_id: 순위} 를 dense_weight 번 더함 (None 이면 v14 그대로)"""
    docs = current_docs()
    active = active_ids(today, docs)
    routes = routes_for(intents) if use_routes else []
    q_tokens = tokenize(query)
    hint_tokens = tokenize(intent_hint(intents, intent_desc))
    plain, notes = bm25_scores(q_tokens, active, title_weight, carry, docs)               # 질의만
    hinted, notes2 = bm25_scores(q_tokens + hint_tokens, active, title_weight, carry, docs) if hint_tokens else (plain, {})
    plain_rank = _rank(plain)
    route_rank = _rank({d: s for d, s in hinted.items() if d.split("-")[0] in routes})
    extra = [{d: r for d, r in m.items() if d in active} for m in extra_ranks]  # 현행 문서만 (함정 문서 차단은 그대로)
    dense = {d: r for d, r in (dense_rank or {}).items() if d in active}
    fused = rrf(plain_rank, route_rank, *([_rank(hinted)] if hint_tokens else []), *extra, *([dense] * dense_weight if dense else []))
    notes = {**notes2, **notes}

    links = linked_docs(orders, intents, active, escalation, docs) if use_links else {}
    chosen = list(links)[:max_docs - 1]  # 순위 문서 자리를 최소 1개 남김
    ranked = [d for d in sorted(fused, key=lambda d: -fused[d]) if d not in chosen]
    picked = ranked[:max(1, min(k, max_docs - len(chosen)))]
    top = min(plain_rank, key=plain_rank.get) if plain_rank else None
    kept = keep_top and top is not None and top not in chosen + picked and len(picked) >= 2
    if kept:  # 의도가 틀려도 질의 자체에 가장 잘 맞는 문서는 남김 (분류 오류 내성). 순위 자리가 1개뿐이면 결합 1위를 지킴
        picked = picked[:-1] + [top]
    chosen += picked

    hits = []
    for d in chosen:
        why = [f"연결: {links[d]}"] if d in links else []
        if d in plain_rank:
            why.append(f"BM25 {plain_rank[d] + 1}위({plain[d]:.1f})")
        if d in notes:
            why.append(notes[d])
        if d in route_rank:
            why.append(f'의도→{d.split("-")[0]} {route_rank[d] + 1}위')
        if kept and d == top:
            why.append("질의 1위 유지")
        why += [f"추가 순위{n + 1} {m[d] + 1}위" for n, m in enumerate(extra) if d in m]
        if d in dense:
            why.append(f"임베딩 {dense[d] + 1}위")
        m = docs[d]["meta"]
        hits.append(Hit(d, m.get("title") or "", m["status"], docs[d]["text"], m, round(fused.get(d, 0.0), 4), why))
    return SearchResult(hits, pick_faqs(q_tokens, set(chosen), exclude_faq), routes)
