"""검색 기법 비교 — v14 smart_search(기준선) vs RAG-Fusion · HyDE · CRAG식 · 임베딩 하이브리드 · Long-context

목적: 공개셋 점수가 아니라 **비공개셋 강건성** — 공개셋과 다르게 표현된 질문에서도 맞는 문서를 찾는가.

실행 (프로젝트 폴더에서, PYTHONIOENCODING=utf-8):
  uv run python experiments/retrieval_techniques.py devb      # dev B(바꿔 말하기 세트) 생성 + 의도 라벨 (LLM, 1회만)
  uv run python experiments/retrieval_techniques.py offline   # dev A·dev B·공개셋(측정용) 검색 비교 (LLM 결과는 캐시)
  uv run python experiments/retrieval_techniques.py latency   # LLM 기법 단건 지연 (배치가 아닌 질의 1개씩)
  uv run python experiments/retrieval_techniques.py tokens    # Long-context 문서 블록 토큰 (서버 토크나이저로 정확히)
  uv run python experiments/retrieval_techniques.py e2e <기법> # 공개셋 end-to-end → outputs/ (점수판 미반영)

데이터
- dev A: 게시중 FAQ 93문항 leave-one-out (정답 = related_docs 중 현행, 의도 = tests/test_retrieval.FAQ_INTENTS)
- dev B: data/eval/dev_paraphrase.jsonl — FAQ 질문·과거 상담 발화를 구어체·간접·오타·감정·복합으로 바꿔 쓴 44문항
- 공개셋: 측정용 (reference_docs). 의도·대상 주문은 v8 첫 실행 기록 (tests/test_retrieval._eval_set)
규칙: 공유 파일은 수정하지 않는다. e2e 는 이 프로세스 안에서만 ToolBox.search_knowledge 를 바꿔 끼운다 (monkeypatch).
모델: 로컬 Hugging Face 캐시만 (HF_HUB_OFFLINE=1). LLM 호출 상한 250회 — 캐시 파일에 누적 기록.
"""
import argparse
import dataclasses
import datetime as dt
import json
import os
import pathlib
import re
import statistics
import sys
import time

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import retrieval as R  # noqa: E402
from core.data import DEFAULT_NOW, ORDERS, load_eval, load_json  # noqa: E402
from core.intent import INTENTS  # noqa: E402  (v14 ToolBox 와 같은 의도 설명)
from core.llm import chat  # noqa: E402
from core.result import Result  # noqa: E402
from core.search import bigrams, search_policies  # noqa: E402

TODAY = DEFAULT_NOW.date()
OUT = ROOT / "outputs"
CACHE_PATH = OUT / "retrieval_techniques_cache.json"
DEVB_PATH = ROOT / "data" / "eval" / "dev_paraphrase.jsonl"
LLM_BUDGET = 250
EMBED_MODELS = {"ko-sroberta": ("jhgan/ko-sroberta-multitask", "", ""),           # 로컬 캐시에 원래 있던 것
                "e5-small": ("intfloat/multilingual-e5-small", "query: ", "passage: "),
                "bge-m3": ("BAAI/bge-m3", "", ""),                               # 사용자 허락 후 다운로드 (각 약 2.3GB)
                "KURE-v1": ("nlpai-lab/KURE-v1", "", "")}


# ================================================================ LLM 호출 (상한·캐시)


class Budget:
    def __init__(self):
        self.cache = json.loads(CACHE_PATH.read_text(encoding="utf-8")) if CACHE_PATH.exists() else {}
        self.cache.setdefault("llm_calls", 0)
        self.res = Result()

    def save(self):
        OUT.mkdir(exist_ok=True)
        CACHE_PATH.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")

    def call(self, messages, schema=None, max_tokens=800, res=None):
        if self.cache["llm_calls"] >= LLM_BUDGET:
            raise SystemExit(f"LLM 호출 상한 {LLM_BUDGET}회 도달")
        kw = {"max_tokens": max_tokens}
        if schema:
            kw["response_format"] = schema
        out = chat(res or self.res, messages, **kw).content or ""
        self.cache["llm_calls"] += 1
        self.save()
        return out


def items_schema(name, ids, props):
    """배치 응답: {items: [{id, ...props}]} (strict json_schema)"""
    item = {"type": "object", "properties": {"id": {"type": "string", "enum": ids}, **props},
            "required": ["id", *props], "additionalProperties": False}
    return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": {
        "type": "object", "properties": {"items": {"type": "array", "items": item}},
        "required": ["items"], "additionalProperties": False}}}


def batched(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ================================================================ 평가 세트


def dev_a():
    from tests.test_retrieval import _dev_set
    return [{**q, "orders": [], "esc": None} for q in _dev_set()]


def dev_b():
    rows = [json.loads(line) for line in DEVB_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [{"id": r["id"], "query": r["query"], "gold": r["gold"], "intents": r.get("intents") or [], "orders": [], "esc": None}
            for r in rows]


def public():
    from tests.test_retrieval import _eval_set
    return _eval_set()


# ---------------------------------------------------------------- dev B 생성 (eval 문장 미사용)

SINGLE = ["FAQ-001", "FAQ-004", "FAQ-005", "FAQ-008", "FAQ-011", "FAQ-013", "FAQ-016", "FAQ-019",  # 배송
          "FAQ-022", "FAQ-027", "FAQ-028",                                                        # 주문/취소
          "FAQ-033", "FAQ-036", "FAQ-037", "FAQ-040", "FAQ-043", "FAQ-045", "FAQ-049", "FAQ-052",  # 반품/환불
          "FAQ-061", "FAQ-062", "FAQ-064", "FAQ-070", "FAQ-072", "FAQ-074", "FAQ-076",            # 교환·쿠폰·등급
          "FAQ-083", "FAQ-086", "FAQ-090", "FAQ-092"]                                             # 계정·결제·상담
STYLES = {"구어체": "반말·줄임말이 섞인 채팅 말투", "간접": "원하는 것을 직접 묻지 않고 자기 상황을 설명하며 돌려 말함",
          "오타": "띄어쓰기를 틀리거나 오타 1~2개 (뜻은 알아볼 수 있게)", "감정": "불만·급함이 섞인 말투",
          "복합": "두 질문을 한 메시지에 모두 담음 (둘 다 빠짐없이)", "상담발화": "같은 요청을 다른 단어로 다시 말함"}
HISTORY = [  # (과거 상담 ID, 같은 요청의 FAQ — 정답 문서는 그 FAQ 의 related_docs 중 현행)
    ("CS-0001", "FAQ-033"),  # 받은지 열흘 됐는데 단순변심 반품 되나요?
    ("CS-0004", "FAQ-002"),  # 무료배송 얼마부터에요?
    ("CS-0003", "FAQ-010"),  # 배송지 바꿀 수 있어요?
    ("CS-0016", "FAQ-037"),  # 환불 언제 들어와요?
    ("CS-0031", "FAQ-058"),  # 사이즈가 안 맞아서 바꾸고 싶어요
    ("CS-0005", "FAQ-019"),  # 상품이 늦게 와서 일정 다 꼬였어요. 보상해 주세요.
    ("CS-0022", "FAQ-091"),  # 사람이랑 얘기하고 싶어요
    ("CS-0080", "FAQ-013"),  # 배송완료라는데 문 앞에 없어요
]
PAIRS = [("FAQ-001", "FAQ-033"), ("FAQ-010", "FAQ-002"), ("FAQ-037", "FAQ-052"), ("FAQ-075", "FAQ-070"),
         ("FAQ-021", "FAQ-029"), ("FAQ-041", "FAQ-059")]
GEN_SYSTEM = """너는 쇼핑몰 고객 상담 평가용 문장을 만든다. 각 원문을 실제 고객이 채팅창에 쓸 법한 다른 문장으로 바꿔 쓴다.
- 원하는 정보(뜻)는 그대로 둔다. 새 사실·숫자·상품명·문서 번호를 지어내지 않는다.
- 원문의 핵심 단어(정책 용어)를 가능한 한 그대로 쓰지 말고 고객이 쓰는 말로 바꾼다. (예: 단순변심 → 그냥 마음이 바뀌어서)
- 지정한 스타일을 따른다. 한두 문장."""


def _source_text(src, faqs, history):
    return faqs[src]["question"] if src.startswith("FAQ") else history[src]


def build_devb(b):
    if DEVB_PATH.exists():
        print(f"이미 있음: {DEVB_PATH.relative_to(ROOT)}")
        return
    faqs = {f["faq_id"]: f for f in load_json("knowledge/faq.json")}
    history = {}
    for r in load_json("knowledge/consultation_history.json"):
        history.setdefault(r["consultation_id"], r["messages"][0]["text"])
    active = R.active_ids(TODAY)

    def gold(*fids):
        return list(dict.fromkeys(d for f in fids for d in faqs[f]["related_docs"] if d in active))

    plan = []
    styles = ["구어체", "간접", "오타", "감정"]
    for n, fid in enumerate(SINGLE):
        plan.append({"source": fid, "style": styles[n % 4], "text": faqs[fid]["question"], "gold": gold(fid), "gold_from": fid})
    for cs, fid in HISTORY:
        plan.append({"source": cs, "style": "상담발화", "text": history[cs], "gold": gold(fid), "gold_from": fid})
    for f1, f2 in PAIRS:
        plan.append({"source": f"{f1}+{f2}", "style": "복합", "text": f'{faqs[f1]["question"]} / {faqs[f2]["question"]}',
                     "gold": gold(f1, f2), "gold_from": f"{f1}+{f2}"})
    for n, p in enumerate(plan, 1):
        p["id"] = f"DEVB-{n:02d}"

    out = {}
    for chunk in batched(plan, 11):
        listing = "\n".join(f'{p["id"]} | 스타일: {p["style"]} ({STYLES[p["style"]]}) | 원문: {p["text"]}' for p in chunk)
        raw = b.call([{"role": "system", "content": GEN_SYSTEM}, {"role": "user", "content": listing}],
                     items_schema("paraphrase", [p["id"] for p in chunk], {"text": {"type": "string"}}), max_tokens=1500)
        out.update({it["id"]: it["text"].strip() for it in json.loads(raw)["items"]})
    eval_q = [e["query"] for e in load_eval()]
    rows = []
    for p in plan:
        q = out.get(p["id"], "")
        sim_src = len(bigrams(q) & bigrams(p["text"])) / max(1, len(bigrams(q) | bigrams(p["text"])))
        sim_eval = max(len(bigrams(q) & bigrams(e)) / max(1, len(bigrams(q) | bigrams(e))) for e in eval_q)
        ok = q and not re.search(r"[A-Z]{2,4}-\d{3}", q) and q not in eval_q and sim_eval < 0.6
        rows.append({"id": p["id"], "query": q, "style": p["style"], "source": p["source"], "source_text": p["text"],
                     "gold": p["gold"], "gold_from": p["gold_from"], "sim_source": round(sim_src, 2),
                     "sim_eval_max": round(sim_eval, 2), "valid": bool(ok)})
    label_intents(b, rows)
    DEVB_PATH.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    print(f"저장: {DEVB_PATH.relative_to(ROOT)} · {len(rows)}문항 · 무효 {sum(not r['valid'] for r in rows)} · "
          f"원문과 글자쌍 유사도 평균 {statistics.mean(r['sim_source'] for r in rows):.2f} · LLM 누적 {b.cache['llm_calls']}회")


def label_intents(b, rows):
    """dev A 와 같은 방식: workflow 분류 프롬프트(의도 목록·규칙)로 배치 분류"""
    from systems.workflow import CLASSIFY_SYSTEM
    system = CLASSIFY_SYSTEM.split("\n\n대상 주문:")[0] + "\n\n여러 질문이 주어지면 질문마다 따로 분류한다."
    for chunk in batched(rows, 16):
        schema = items_schema("intents", [r["id"] for r in chunk],
                              {"intents": {"type": "array", "items": {"type": "string", "enum": list(INTENTS)}, "minItems": 1}})
        raw = b.call([{"role": "system", "content": system},
                      {"role": "user", "content": "\n".join(f'{r["id"]}: {r["query"]}' for r in chunk)}], schema, max_tokens=1500)
        got = {it["id"]: it["intents"] for it in json.loads(raw)["items"]}
        for r in chunk:
            r["intents"] = got.get(r["id"], [])


# ================================================================ 기법


def v14(q, k, query=None, extra_ranks=()):
    """기준선: v14 smart_search 와 같은 호출 (ToolBox 와 같은 인자)"""
    return R.search(query or q["query"], q["intents"], today=TODAY, k=k, max_docs=max(k, R.MAX_DOCS), orders=q["orders"],
                    intent_desc=INTENTS, escalation=q.get("esc"), extra_ranks=extra_ranks).doc_ids()


def rrf_lists(*lists):
    score = {}
    for lst in lists:
        for r, d in enumerate(lst):
            score[d] = score.get(d, 0) + 1 / (R.K_RRF + r + 1)
    return sorted(score, key=lambda d: -score[d])


# ---------------------------------------------------------------- LLM 생성물 (배치, 캐시)

FUSION_PROMPT = """각 고객 질문마다, 같은 뜻을 쇼핑몰 정책 문서에서 찾기 좋게 다르게 표현한 검색 질의 3개를 만든다.
- 짧은 명사구 위주, 정책 문서에 나올 법한 용어로 (예: '반품 기간', '배송비 무료 기준')
- 질문에 없는 사실을 지어내지 않는다."""
HYDE_PROMPT = """각 고객 질문마다, 쇼핑몰 상담 정책 문서에 들어 있을 법한 답변 문단을 2~3문장으로 쓴다.
- 정책 문서 말투와 용어로. 정확하지 않아도 되지만 질문과 같은 주제여야 한다."""
GRADE_PROMPT = """각 고객 질문마다 검색된 정책 문서 3개가 주어진다. 질문에 답하는 데 필요한 정보를 담은 문서의 ID 만 고른다.
하나도 없으면 빈 배열."""
REWRITE_PROMPT = """각 고객 질문을 쇼핑몰 정책 문서 검색에 쓰기 좋은 질의 한 줄로 다시 쓴다. 고객 말을 정책 용어로 바꾸고, 질문에 없는 사실은 넣지 않는다."""


def gen_fusion(b, qs):
    store = b.cache.setdefault("fusion", {})
    todo = [q for q in qs if q["id"] not in store]
    for chunk in batched(todo, 10):
        schema = items_schema("fusion", [q["id"] for q in chunk],
                              {"queries": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}})
        raw = b.call([{"role": "system", "content": FUSION_PROMPT},
                      {"role": "user", "content": "\n".join(f'{q["id"]}: {q["query"]}' for q in chunk)}], schema, 1500)
        store.update({it["id"]: it["queries"] for it in json.loads(raw)["items"]})
        b.save()
    return store


def gen_hyde(b, qs):
    store = b.cache.setdefault("hyde", {})
    todo = [q for q in qs if q["id"] not in store]
    for chunk in batched(todo, 8):
        schema = items_schema("hyde", [q["id"] for q in chunk], {"answer": {"type": "string"}})
        raw = b.call([{"role": "system", "content": HYDE_PROMPT},
                      {"role": "user", "content": "\n".join(f'{q["id"]}: {q["query"]}' for q in chunk)}], schema, 2000)
        store.update({it["id"]: it["answer"] for it in json.loads(raw)["items"]})
        b.save()
    return store


def snippet(doc_id, n=160):
    d = R.current_docs()[doc_id]
    body = re.sub(r"\s+", " ", re.sub(r"[*|#`>-]+", " ", R._body(d["text"]))).strip()
    return f'{doc_id} {d["meta"].get("title", "")}: {body[:n]}'


def gen_crag(b, qs):
    """CRAG 식: 상위 3개 문서 관련성 채점(배치) → 관련 문서가 하나도 없으면 질의 재작성(배치)"""
    grades, rewrites = b.cache.setdefault("crag_grade", {}), b.cache.setdefault("crag_rewrite", {})
    todo = [q for q in qs if q["id"] not in grades]
    for chunk in batched(todo, 5):
        tops = {q["id"]: v14(q, 3) for q in chunk}
        ids = sorted({d for v in tops.values() for d in v})
        schema = items_schema("grade", [q["id"] for q in chunk],
                              {"relevant": {"type": "array", "items": {"type": "string", "enum": ids or ["NONE"]}}})
        listing = "\n\n".join(f'{q["id"]}: {q["query"]}\n' + "\n".join(f"  - {snippet(d)}" for d in tops[q["id"]]) for q in chunk)
        raw = b.call([{"role": "system", "content": GRADE_PROMPT}, {"role": "user", "content": listing}], schema, 1200)
        grades.update({it["id"]: it["relevant"] for it in json.loads(raw)["items"]})
        b.save()
    need = [q for q in qs if not grades.get(q["id"]) and q["id"] not in rewrites]
    for chunk in batched(need, 10):
        schema = items_schema("rewrite", [q["id"] for q in chunk], {"query": {"type": "string"}})
        raw = b.call([{"role": "system", "content": REWRITE_PROMPT},
                      {"role": "user", "content": "\n".join(f'{q["id"]}: {q["query"]}' for q in chunk)}], schema, 1200)
        rewrites.update({it["id"]: it["query"] for it in json.loads(raw)["items"]})
        b.save()
    return grades, rewrites


def crag_rank(q, grades, rewrites):
    first = v14(q, 10)
    good = [d for d in first[:3] if d in (grades.get(q["id"]) or [])]
    bad = [d for d in first[:3] if d not in good]
    if good:  # 관련 문서가 있으면 그것을 앞으로, 관련 없다고 본 문서는 뒤로
        rest = [d for d in first if d not in good and d not in bad]
        return good + rest + bad
    again = v14(q, 10, query=rewrites.get(q["id"]) or q["query"])
    return [d for d in rrf_lists(again, first) if d not in bad] + bad


# ---------------------------------------------------------------- 임베딩 (로컬 캐시만)


class Dense:
    """로컬 캐시 모델로 현행 문서 임베딩. 문서·질의 벡터는 outputs/emb_<모델>.npz 에 캐시해 다음 실행에서 재사용"""

    def __init__(self, name):
        import numpy as np
        from sentence_transformers import SentenceTransformer
        self.np, self.name = np, name
        hf_id, self.qp, self.dp = EMBED_MODELS[name]
        t0 = time.perf_counter()
        self.model = SentenceTransformer(hf_id, device="cpu")
        self.model.max_seq_length = min(self.model.max_seq_length or 512, 512)
        self.load_s = time.perf_counter() - t0
        docs = R.current_docs()
        self.ids = sorted(R.active_ids(TODAY, docs))
        texts = [self.dp + docs[d]["meta"].get("title", "") + " " + R._body(docs[d]["text"]) for d in self.ids]
        self.path = OUT / f"emb_{name}.npz"
        saved = dict(np.load(self.path, allow_pickle=True)) if self.path.exists() else {}
        t0 = time.perf_counter()
        if saved and list(saved["doc_texts"]) == texts:
            self.mat, self.index_cached = saved["doc_mat"], True
        else:
            self.mat, self.index_cached = self.model.encode(texts, normalize_embeddings=True, batch_size=8), False
        self.index_s = time.perf_counter() - t0
        self.doc_texts = texts
        self.qvec = dict(zip(saved.get("q_texts", []), saved.get("q_mat", []))) if saved else {}
        self.cache = {}

    def vec(self, text):
        if text not in self.qvec:
            self.qvec[text] = self.model.encode([self.qp + text], normalize_embeddings=True)[0]
        return self.qvec[text]

    def rank(self, text):
        if text not in self.cache:
            v = self.vec(text)
            order = sorted(range(len(self.ids)), key=lambda i: -float(self.mat[i] @ v))
            self.cache[text] = {self.ids[i]: r for r, i in enumerate(order)}
        return self.cache[text]

    def save(self):
        q = list(self.qvec)
        self.np.savez(self.path, doc_texts=self.np.array(self.doc_texts, dtype=object), doc_mat=self.mat,
                      q_texts=self.np.array(q, dtype=object), q_mat=self.np.stack([self.qvec[t] for t in q]) if q else self.np.zeros((0, 1)))

    def query_ms(self, texts):
        t0 = time.perf_counter()
        for t in texts:
            self.model.encode([self.qp + t + " "], normalize_embeddings=True)
        return (time.perf_counter() - t0) * 1000 / len(texts)


# ================================================================ 측정


def visible_docs():
    """Long-context: 고객에게 보여도 되는 현행 문서 전부 (approved + 기간 + internal 아님)"""
    docs = R.current_docs()
    return [d for d in sorted(R.active_ids(TODAY, docs)) if docs[d]["meta"].get("visibility") != "internal"]


def metrics(rows):
    """rows: [(정답, 순위 3개, 순위 5개, 순위 10개)]"""
    n = len(rows)
    active = R.active_ids(TODAY)

    def rec(g, r):
        return len(set(g) & set(r)) / len(g)

    return {"R@3": sum(rec(g, r3) for g, r3, _, _ in rows) / n, "R@5": sum(rec(g, r5) for g, _, r5, _ in rows) / n,
            "MRR": sum(next((1 / (i + 1) for i, d in enumerate(r10) if d in g), 0) for g, _, _, r10 in rows) / n,
            "Hit@3": sum(bool(set(g) & set(r3)) for g, r3, _, _ in rows) / n,
            "함정@5": sum(any(d not in active for d in r5) for _, _, r5, _ in rows)}


def offline(b, models=None):
    sets = {"devA": dev_a(), "devB": dev_b(), "public": public()}
    allq = [q for s in sets.values() for q in s]
    print(f"질의: dev A {len(sets['devA'])} · dev B {len(sets['devB'])} · 공개셋 {len(sets['public'])} · LLM 누적 {b.cache['llm_calls']}회")
    fusion, hyde = gen_fusion(b, allq), gen_hyde(b, allq)
    grades, rewrites = gen_crag(b, allq)
    print(f"LLM 생성 완료 · 누적 {b.cache['llm_calls']}회")
    R.warmup()

    dense, dense_info = {}, {}
    for name in models or EMBED_MODELS:
        try:
            dense[name] = Dense(name)
            dense_info[name] = {"load_s": round(dense[name].load_s, 1), "index_s": round(dense[name].index_s, 1),
                                "index_cached": dense[name].index_cached, "dim": int(dense[name].mat.shape[1]),
                                "query_ms": round(dense[name].query_ms([q["query"] for q in allq[:15]]), 1)}
        except Exception as e:  # 캐시에 없는 파일(토크나이저 등)이 있으면 오프라인 로딩 실패
            dense_info[name] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        print(name, dense_info[name], flush=True)

    methods = {
        "bigram top-k (v5~v13)": (lambda q, k: [d["meta"]["doc_id"] for d in search_policies(q["query"], k=k, today=TODAY)], 0),
        "v14 smart_search (기준선)": (lambda q, k: v14(q, k), 0),
        "RAG-Fusion (질의 3개 + 원질의 RRF)": (lambda q, k: rrf_lists(v14(q, 10), *(v14(q, 10, query=x) for x in fusion[q["id"]]))[:k], 1),
        "HyDE (가상 답변 + 원질의 RRF)": (lambda q, k: rrf_lists(v14(q, 10), v14(q, 10, query=hyde[q["id"]]))[:k], 1),
        "HyDE (가상 답변만)": (lambda q, k: v14(q, k, query=hyde[q["id"]]), 1),
        "CRAG 식 (채점 → 재작성 재검색)": (lambda q, k: crag_rank(q, grades, rewrites)[:k], None),
    }
    for name, dm in dense.items():
        methods[f"임베딩 {name} 단독"] = (lambda q, k, dm=dm: sorted(dm.rank(q["query"]), key=dm.rank(q["query"]).get)[:k], 0)
        methods[f"v14 + 임베딩 {name} (RRF)"] = (lambda q, k, dm=dm: v14(q, k, extra_ranks=[dm.rank(q["query"])]), 0)
        methods[f"HyDE + 임베딩 {name}"] = (lambda q, k, dm=dm: v14(q, k, extra_ranks=[dm.rank(hyde[q["id"]])]), 1)

    table = {}
    for name, (fn, calls) in methods.items():
        table[name] = {}
        for sname, qs in sets.items():
            t0 = time.perf_counter()
            rows = [(q["gold"], fn(q, 3), fn(q, 5), fn(q, 10)) for q in qs]
            ms = (time.perf_counter() - t0) * 1000 / (3 * len(qs))
            n_calls = calls if calls is not None else 1 + sum(not grades.get(q["id"]) for q in qs) / len(qs)
            table[name][sname] = {**metrics(rows), "ms": ms, "llm_calls": n_calls}
        print(name, {s: f'R@3 {v["R@3"]:.0%} R@5 {v["R@5"]:.0%}' for s, v in table[name].items()}, flush=True)
    for dm in dense.values():
        dm.save()  # 문서·질의 벡터 캐시 (다음 실행·e2e 에서 재사용)

    vis = set(visible_docs())
    table["Long-context (검색 없음, 고객 노출 문서 전부)"] = {
        sname: {"R@3": None, "R@5": None, "MRR": None, "Hit@3": None, "함정@5": 0, "ms": 0, "llm_calls": 0,
                "coverage": sum(len(set(q["gold"]) & vis) / len(q["gold"]) for q in qs) / len(qs)}
        for sname, qs in sets.items()}

    report = {"run_at": dt.datetime.now().isoformat(timespec="seconds"), "llm_calls_total": b.cache["llm_calls"],
              "n": {s: len(v) for s, v in sets.items()}, "dense": dense_info, "visible_docs": len(vis),
              "crag_rewrite_rate": {s: sum(not grades.get(q["id"]) for q in qs) / len(qs) for s, qs in sets.items()},
              "table": table, "latency": b.cache.get("latency", {}), "tokens": b.cache.get("tokens", {})}
    path = OUT / f"retrieval_techniques_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print_table(report)
    print(f"\n저장: {path.relative_to(ROOT)}")


def print_table(rep):
    lat = rep.get("latency", {})
    print("\n| 기법 | dev A R@3 | dev A R@5 | dev A MRR | dev B R@3 | dev B R@5 | dev B MRR | dev B Hit@3 | 공개셋 R@3 | 함정@5 | 질의당 지연 | LLM 호출/질의 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, row in rep["table"].items():
        a, b_, p = row["devA"], row["devB"], row["public"]
        if a["R@3"] is None:
            print(f"| {name} | 포함률 {a['coverage']:.0%} | - | - | 포함률 {b_['coverage']:.0%} | - | - | - | 포함률 {p['coverage']:.0%} | 0 | (토큰 표 참고) | 0 |")
            continue
        key = next((k for k in lat if name.startswith(k)), None)
        llm_s = lat[key]["avg_s"] if key else 0
        delay = f'{b_["ms"]:.0f}ms' + (f' + LLM {llm_s:.1f}s' if row["devB"]["llm_calls"] else "")
        print(f"| {name} | {a['R@3']:.0%} | {a['R@5']:.0%} | {a['MRR']:.2f} | {b_['R@3']:.0%} | {b_['R@5']:.0%} | {b_['MRR']:.2f} "
              f"| {b_['Hit@3']:.0%} | {p['R@3']:.0%} | {a['함정@5'] + b_['함정@5'] + p['함정@5']} | {delay} | {b_['llm_calls']:.2f} |")


def latency(b):
    """LLM 기법의 실제 서비스 형태(질의 1개당 호출 1회) 지연 — dev B 앞 5문항"""
    qs = dev_b()[:5]
    out = b.cache.setdefault("latency", {})
    R.warmup()  # Kiwi 로딩은 지연에서 제외 (서비스는 시작 시 워밍업)
    for key, system, schema_props in [("RAG-Fusion", FUSION_PROMPT, {"queries": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}}),
                                      ("HyDE", HYDE_PROMPT, {"answer": {"type": "string"}})]:
        if key in out:
            continue
        times = []
        for q in qs:
            t0 = time.perf_counter()
            b.call([{"role": "system", "content": system}, {"role": "user", "content": f'{q["id"]}: {q["query"]}'}],
                   items_schema("one", [q["id"]], schema_props), 400)
            times.append(time.perf_counter() - t0)
        out[key] = {"avg_s": statistics.mean(times), "max_s": max(times), "n": len(times)}
        print(key, out[key])
    times = []
    for q in ([] if "CRAG" in out else qs):  # CRAG: 채점 1회 (+ 관련 없음이면 재작성 1회)
        t0 = time.perf_counter()
        top = v14(q, 3)
        raw = b.call([{"role": "system", "content": GRADE_PROMPT},
                      {"role": "user", "content": f'{q["id"]}: {q["query"]}\n' + "\n".join(f"  - {snippet(d)}" for d in top)}],
                     items_schema("one", [q["id"]], {"relevant": {"type": "array", "items": {"type": "string", "enum": top}}}), 300)
        if not json.loads(raw)["items"] or not json.loads(raw)["items"][0]["relevant"]:
            b.call([{"role": "system", "content": REWRITE_PROMPT}, {"role": "user", "content": f'{q["id"]}: {q["query"]}'}],
                   items_schema("one", [q["id"]], {"query": {"type": "string"}}), 200)
        times.append(time.perf_counter() - t0)
    if times:
        out["CRAG"] = {"avg_s": statistics.mean(times), "max_s": max(times), "n": len(times)}
    print("CRAG", out["CRAG"])
    b.save()


def tokens(b):
    """Long-context 문서 블록 토큰을 서버 토크나이저로 정확히: (블록 포함 프롬프트) − (빈 프롬프트) 의 prompt_tokens 차이"""
    from core import guard
    docs = R.current_docs()
    block = guard.wrap_docs([{"doc_id": d, "status": docs[d]["meta"]["status"], "title": docs[d]["meta"].get("title"),
                              "text": docs[d]["text"]} for d in visible_docs()])

    def prompt_tokens(text):
        res = Result()
        b.call([{"role": "user", "content": text}], max_tokens=1, res=res)
        return res.prompt_tokens

    base = prompt_tokens(".")
    full = prompt_tokens("." + block)
    sample = public()[:1]
    q = sample[0]
    v14_docs = R.search(q["query"], q["intents"], today=TODAY, orders=q["orders"], intent_desc=INTENTS, escalation=q["esc"]).as_docs()
    v14_block = guard.wrap_docs(guard.sanitize_docs(v14_docs)[0])
    one = prompt_tokens("." + v14_block)
    b.cache["tokens"] = {"long_context_docs": len(visible_docs()), "long_context_chars": len(block),
                         "long_context_tokens": full - base, "sample_v14_chars": len(v14_block), "sample_v14_tokens": one - base,
                         "chars_per_token": round(len(block) / max(1, full - base), 2)}
    b.save()
    print(b.cache["tokens"])


class CachedDense(Dense):
    """offline 이 저장한 outputs/emb_<모델>.npz 만으로 순위 계산 (모델 로딩 없음 — 캐시에 없는 질의는 오류)"""

    def __init__(self, name):
        import numpy as np
        saved = dict(np.load(OUT / f"emb_{name}.npz", allow_pickle=True))
        docs = R.current_docs()
        self.ids = sorted(R.active_ids(TODAY, docs))
        self.mat, self.qvec, self.cache = saved["doc_mat"], dict(zip(saved["q_texts"], saved["q_mat"])), {}


def weights(models):
    """임베딩 비중 비교 (dev 기준): v14 RRF 에 임베딩 순위를 w 번 더함. w=0 은 v14, '단독'은 임베딩만"""
    sets = {"devA": dev_a(), "devB": dev_b(), "public": public()}
    R.warmup()
    print("| 모델 | 방식 | dev A R@3 | dev A R@5 | dev B R@3 | dev B R@5 | 공개셋 R@3 | 공개셋 R@5 |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name in models:
        dm = CachedDense(name)
        variants = {f"v14 + 임베딩 x{w}": (lambda q, k, w=w: v14(q, k, extra_ranks=[dm.rank(q["query"])] * w)) for w in (1, 2, 3)}
        variants["임베딩 단독"] = lambda q, k: sorted(dm.rank(q["query"]), key=dm.rank(q["query"]).get)[:k]

        def dense_links(q, k):  # 데이터 연결 문서(v14 와 같음) + 나머지는 임베딩 순위
            links = list(R.linked_docs(q["orders"], q["intents"], R.active_ids(TODAY), q.get("esc")))[:R.MAX_DOCS - 1]
            rest = [d for d in sorted(dm.rank(q["query"]), key=dm.rank(q["query"]).get) if d not in links]
            return links + rest[:k]
        variants["임베딩 + 데이터 연결"] = dense_links
        for vname, fn in variants.items():
            cols = []
            for qs in sets.values():
                m = metrics([(q["gold"], fn(q, 3), fn(q, 5), fn(q, 10)) for q in qs])
                cols += [m["R@3"], m["R@5"]]
            print(f"| {name} | {vname} | " + " | ".join(f"{c:.0%}" for c in cols) + " |", flush=True)


def v19_path():
    """v19 서비스 경로(retrieval.DenseIndex + search(dense_rank=...))로 dev A·B·공개셋 재현율 — 벡터는 offline 이 저장한 캐시"""
    import numpy as np
    saved = np.load(OUT / "emb_bge-m3.npz", allow_pickle=True)

    def no_encode(texts):
        raise RuntimeError(f"캐시에 없는 문장 {len(texts)}개 — offline 을 먼저 실행")

    index = R.DenseIndex(no_encode, OUT / "emb_bge-m3.npz")
    index.query_vec = dict(zip(saved["q_texts"], saved["q_mat"]))
    sets = {"devA": dev_a(), "devB": dev_b(), "public": public()}
    R.warmup()
    docs = R.current_docs()
    print("| 경로 | dev A R@3 | dev A R@5 | dev B R@3 | dev B R@5 | 공개셋 R@3 | 공개셋 R@5 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, use in [("v14 (dense 끔)", False), ("v19 dense_hybrid (bge-m3 ×2)", True)]:
        def fn(q, k):
            dr = index.rank(q["query"], R.active_ids(TODAY, docs), docs) if use else None
            return R.search(q["query"], q["intents"], today=TODAY, k=k, max_docs=max(k, R.MAX_DOCS), orders=q["orders"],
                            intent_desc=INTENTS, escalation=q.get("esc"), dense_rank=dr).doc_ids()
        cols = []
        for qs in sets.values():
            m = metrics([(q["gold"], fn(q, 3), fn(q, 5), fn(q, 10)) for q in qs])
            cols += [m["R@3"], m["R@5"]]
        print(f"| {name} | " + " | ".join(f"{c:.0%}" for c in cols) + " |", flush=True)


# ================================================================ end-to-end (공개셋, 점수판 미반영)


def e2e(b, tech):
    from core import live, tools
    from evaluation.run_eval import evaluate
    from evaluation.scoring import summarize
    from systems import VERSIONS

    parts = tech.split(":")  # dense:<모델>[:<비중>] — 비중 = 임베딩 순위를 RRF 에 더하는 횟수 (dev 에서 고른 값 2)
    dense = Dense(parts[1] if len(parts) > 1 else "ko-sroberta") if tech.startswith("dense") else None
    weight = int(parts[2]) if len(parts) > 2 else 1
    vis = visible_docs()

    def search_knowledge(self, query="", intents=None, order_ids=None, escalation=None, **_):
        """v14 ToolBox.search_knowledge 와 같고, 기법 부분만 바꿈 (이 프로세스 안에서만)"""
        orders = [ORDERS[i] for i in order_ids or [] if i in ORDERS and ORDERS[i]["customer_id"] == self.customer_id]
        docs = R.current_docs()
        if tech == "longctx":  # 검색 없이 고객 노출 문서 전부
            self.res.docs += [docs[d]["meta"] for d in vis]
            return [{"doc_id": d, "status": docs[d]["meta"]["status"], "title": docs[d]["meta"].get("title"), "text": docs[d]["text"]}
                    for d in vis]
        extra = []
        if dense:
            extra = [dense.rank(query)] * weight
        if tech == "fusion":
            raw = b.call([{"role": "system", "content": FUSION_PROMPT}, {"role": "user", "content": f"Q1: {query}"}],
                         items_schema("one", ["Q1"], {"queries": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}}),
                         400, res=self.res)
            subs = json.loads(raw)["items"][0]["queries"] if json.loads(raw)["items"] else []
            lists = [R.search(x, intents or [], today=self.now.date(), k=10, max_docs=10, intent_desc=INTENTS).doc_ids() for x in subs]
            extra = [{d: r for r, d in enumerate(lst)} for lst in lists]
        if tech == "hyde":  # 가상 답변만으로 검색 (오프라인에서 가장 나은 HyDE 변형)
            raw = b.call([{"role": "system", "content": HYDE_PROMPT}, {"role": "user", "content": f"Q1: {query}"}],
                         items_schema("one", ["Q1"], {"answer": {"type": "string"}}), 400, res=self.res)
            items = json.loads(raw)["items"]
            query = items[0]["answer"] if items and items[0]["answer"].strip() else query
        found = R.search(query, intents or [], today=self.now.date(), orders=orders, intent_desc=INTENTS,
                         escalation=escalation, extra_ranks=extra)
        self.last_search = found
        self.res.docs += [h.meta for h in found.hits]
        self.res.faq_seen = getattr(self.res, "faq_seen", []) + [f["faq_id"] for f in found.faqs]
        return found.as_docs()

    tools.ToolBox.search_knowledge = search_knowledge
    live.SafeCaller.__init__.__defaults__ = (30.0,) + live.SafeCaller.__init__.__defaults__[1:]  # LLM·임베딩 기법이 2초 타임아웃에 걸리지 않게
    version = dataclasses.replace(VERSIONS["v14"], id=f"v14-{tech.replace(':', '-')}", opts={**VERSIONS["v14"].opts, "tracing": True})
    before = b.cache["llm_calls"]
    cases = load_eval()
    rows = evaluate(version, cases)
    summary = summarize(rows)
    b.cache["llm_calls"] = before + sum(r["llm_calls"] for r in rows)  # 상한 관리: e2e 호출도 누적
    b.save()
    for r in rows:
        r.pop("spans", None)
    path = OUT / f"retrieval_e2e_{tech.replace(':', '-')}_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({"technique": tech, "base": "v14", "summary": summary, "rows": rows}, ensure_ascii=False,
                               indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("pass_rate", "draft_pass_rate", "include_rate", "ref_recall", "latency_avg",
                                              "latency_p95", "tokens_avg", "llm_calls_avg")}, ensure_ascii=False))
    print(f"저장: {path.relative_to(ROOT)} · LLM 누적 {b.cache['llm_calls']}회")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["devb", "offline", "latency", "tokens", "e2e", "table", "weights", "v19"])
    ap.add_argument("tech", nargs="?", help="e2e 기법: longctx · fusion · dense:<모델> (예: dense:bge-m3)")
    ap.add_argument("--models", nargs="*", help="offline 에서 쓸 임베딩 모델 (기본: 전부, 로딩 실패는 표에 기록)")
    args = ap.parse_args()
    budget = Budget()
    if args.cmd == "devb":
        build_devb(budget)
    elif args.cmd == "offline":
        offline(budget, args.models)
    elif args.cmd == "latency":
        latency(budget)
    elif args.cmd == "tokens":
        tokens(budget)
    elif args.cmd == "table":  # 마지막 offline 결과 + 캐시의 지연·토큰 측정값
        rep = json.loads(sorted(OUT.glob("retrieval_techniques_2*.json"))[-1].read_text(encoding="utf-8"))
        print_table({**rep, "latency": budget.cache.get("latency", {}), "tokens": budget.cache.get("tokens", {})})
    elif args.cmd == "v19":
        v19_path()
    elif args.cmd == "weights":
        weights(args.models or ["bge-m3", "KURE-v1", "ko-sroberta"])
    else:
        e2e(budget, args.tech)
