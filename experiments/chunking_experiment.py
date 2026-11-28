"""정책 문서 분할·doc2query 실험 (v24 후보) — 기준선 v19 검색(섹션 55개 · BM25 형태소 + 의도 라우팅 + bge-m3 ×2)

목적: ① dev B(바꿔 말하기) 강건성 ② 답변에 관련 조항만 보여 주면 정책 문구를 그대로 쓰는가(1차정답률) ③ 프롬프트 토큰
실행 (PYTHONIOENCODING=utf-8):
  uv run python experiments/chunking_experiment.py chunks      # 분할 결과 저장 (outputs/chunking_chunks.json, 사람이 읽는 용)
  uv run python experiments/chunking_experiment.py doc2query   # 조각별 예상 질문 생성 (LLM 오프라인 1회 → outputs/chunking_doc2query.json)
  uv run python experiments/chunking_experiment.py embed       # 조각·예상 질문 bge-m3 임베딩 (outputs/chunking_emb.npz 캐시)
  uv run python experiments/chunking_experiment.py offline     # dev A·dev B·공개셋(측정용) 문서 단위 재현율 + 조각 반환 손실
  uv run python experiments/chunking_experiment.py e2e <설정>  # 공개셋 end-to-end → outputs/ (점수판 미반영)
공유 파일은 수정하지 않는다 (e2e 는 이 프로세스 안에서만 ToolBox.search_knowledge 를 바꿔 끼움). LLM 상한 200회.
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
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import chunking as C  # noqa: E402
from core import retrieval as R  # noqa: E402
from core.data import DEFAULT_NOW, ORDERS, load_eval  # noqa: E402
from core.intent import INTENTS  # noqa: E402
from core.llm import chat  # noqa: E402
from core.result import Result  # noqa: E402
from core.search import bigrams  # noqa: E402

TODAY = DEFAULT_NOW.date()
OUT = ROOT / "outputs"
D2Q_PATH = OUT / "chunking_doc2query.json"
EMB_PATH = OUT / "chunking_emb.npz"
QEMB_PATH = OUT / "emb_bge-m3.npz"      # 12절 실험이 저장한 질의·섹션 벡터 (같은 bge-m3)
STATE_PATH = OUT / "chunking_state.json"  # LLM 호출 누적
LLM_BUDGET = 200
BASE_VERSION = "v21"                    # e2e 기준 (지금 통합된 마지막 버전 — 검색은 v19 와 같음)


# ================================================================ 공통


def state():
    return json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {"llm_calls": 0}


def save_state(st):
    OUT.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def sets():
    from tests.test_retrieval import _dev_set, _eval_set
    devb = [json.loads(line) for line in (ROOT / "data/eval/dev_paraphrase.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    return {"devA": [{**q, "orders": [], "esc": None} for q in _dev_set()],
            "devB": [{"id": r["id"], "query": r["query"], "gold": r["gold"], "intents": r["intents"], "orders": [], "esc": None} for r in devb],
            "public": _eval_set()}


def load_qvecs():
    import numpy as np
    saved = np.load(QEMB_PATH, allow_pickle=True)
    return dict(zip(saved["q_texts"], saved["q_mat"])), dict(zip(saved["doc_texts"], saved["doc_mat"]))


# ================================================================ 분할 · doc2query · 임베딩


def cmd_chunks():
    ch = C.all_chunks()
    docs = R.current_docs()
    active = R.active_ids(TODAY, docs)
    out = [{"chunk_id": c.chunk_id, "doc_id": c.doc_id, "status": c.meta.get("status"), "visibility": c.meta.get("visibility"),
            "effective_from": str(c.meta.get("effective_from")), "effective_to": str(c.meta.get("effective_to")),
            "active": c.doc_id in active, "header": c.header, "text": c.text} for c in ch]
    path = OUT / "chunking_chunks.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    lens = [len(c.text) for c in ch]
    print(f"조각 {len(ch)}개 (현행 문서 {sum(o['active'] for o in out)}개) · 평균 {statistics.mean(lens):.0f}자 · 최대 {max(lens)}자 → {path.relative_to(ROOT)}")


D2Q_PROMPT = """너는 쇼핑몰 고객센터 검색 색인을 만든다. 각 정책 조각마다, 이 조각이 답이 되는 고객 질문을 4개 만든다.
- 실제 고객 채팅 말투로 (반말·구어체·상황 설명·간접 표현을 섞어서). 정책 용어를 그대로 베끼지 말고 고객이 쓰는 말로.
- 조각에 없는 사실·숫자·상품명·문서 번호를 지어내지 않는다. 한 질문은 한 문장."""


def cmd_doc2query():
    st = state()
    store = json.loads(D2Q_PATH.read_text(encoding="utf-8")) if D2Q_PATH.exists() else {}
    docs = R.current_docs()
    active = R.active_ids(TODAY, docs)
    todo = [c for c in C.all_chunks() if c.doc_id in active and c.chunk_id not in store]  # 현행 문서 조각만 (구버전·초안은 생성 안 함)
    eval_q = [e["query"] for e in load_eval()]
    res = Result()
    for i in range(0, len(todo), 10):
        if st["llm_calls"] >= LLM_BUDGET:
            raise SystemExit("LLM 상한")
        batch = todo[i:i + 10]
        schema = {"type": "json_schema", "json_schema": {"name": "d2q", "strict": True, "schema": {
            "type": "object", "properties": {"items": {"type": "array", "items": {
                "type": "object", "properties": {"id": {"type": "string", "enum": [c.chunk_id for c in batch]},
                                                 "questions": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 5}},
                "required": ["id", "questions"], "additionalProperties": False}}},
            "required": ["items"], "additionalProperties": False}}}
        listing = "\n\n".join(f"{c.chunk_id} [{c.header}]\n{C._plain(c.text)}" for c in batch)
        out = json.loads(chat(res, [{"role": "system", "content": D2Q_PROMPT}, {"role": "user", "content": listing}],
                              response_format=schema, max_tokens=2500, timeout=180).content)  # 공용 서버가 바쁠 때 무한 대기 방지
        st["llm_calls"] += 1
        for it in out["items"]:
            c = next(x for x in batch if x.chunk_id == it["id"])
            qs, dropped = [], []
            for q in it["questions"]:  # 공개셋 문장과 비슷하면 버림 (과적합 방지)
                sim = max(len(bigrams(q) & bigrams(e)) / max(1, len(bigrams(q) | bigrams(e))) for e in eval_q)
                (dropped if sim >= 0.5 or re.search(r"[A-Z]{2,4}-\d{3}", q) else qs).append(q)
            store[c.chunk_id] = {"doc_id": c.doc_id, "header": c.header, "text": c.text, "questions": qs, "dropped": dropped}
        D2Q_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
        save_state(st)
        print(f"{i + len(batch)}/{len(todo)} · LLM 누적 {st['llm_calls']}회", flush=True)
    st["d2q_tokens"] = st.get("d2q_tokens", 0) + res.prompt_tokens + res.completion_tokens
    save_state(st)
    n_q = sum(len(v["questions"]) for v in store.values())
    print(f"예상 질문 {n_q}개 · 버림 {sum(len(v['dropped']) for v in store.values())}개 · 토큰 {st['d2q_tokens']:,}")


def cmd_embed():
    import numpy as np
    from sentence_transformers import SentenceTransformer
    t0 = time.perf_counter()
    model = SentenceTransformer(R.DENSE_MODEL, device="cpu", local_files_only=True)
    model.max_seq_length = 512
    load_s = time.perf_counter() - t0
    saved = dict(np.load(EMB_PATH, allow_pickle=True)) if EMB_PATH.exists() else {}
    have = dict(zip(saved.get("texts", []), saved.get("mat", [])))
    d2q = json.loads(D2Q_PATH.read_text(encoding="utf-8")) if D2Q_PATH.exists() else {}
    texts = [c.index_text for c in C.all_chunks()] + [q for v in d2q.values() for q in v["questions"]]
    new = [t for t in dict.fromkeys(texts) if t not in have]
    t0 = time.perf_counter()
    if new:
        have.update(zip(new, model.encode(new, normalize_embeddings=True, batch_size=16)))
    enc_s = time.perf_counter() - t0
    keys = list(have)
    np.savez(EMB_PATH, texts=np.array(keys, dtype=object), mat=np.stack([have[k] for k in keys]))
    st = state()
    st["embed"] = {"load_s": round(load_s, 1), "encode_s": round(enc_s, 1), "new_texts": len(new), "total_texts": len(keys)}
    save_state(st)
    print(st["embed"])


# ================================================================ 측정


def build_index(use_header=True, d2q=False, dense=False):
    import numpy as np
    chunks = C.all_chunks()
    store = json.loads(D2Q_PATH.read_text(encoding="utf-8")) if d2q and D2Q_PATH.exists() else {}
    questions = {k: v["questions"] for k, v in store.items()}
    vectors = qvectors = None
    if dense:
        saved = np.load(EMB_PATH, allow_pickle=True)
        emb = dict(zip(saved["texts"], saved["mat"]))
        vectors = {c.chunk_id: emb[c.index_text] for c in chunks if c.index_text in emb}
        if d2q:
            qvectors = {cid: [emb[q] for q in qs if q in emb] for cid, qs in questions.items()}
    return C.ChunkIndex(chunks, use_header=use_header, questions=questions, vectors=vectors, question_vectors=qvectors)


def doc_dense_rank(qvec, doc_vecs):
    docs = R.current_docs()
    ids = sorted(R.active_ids(TODAY, docs))
    sims = {d: float(doc_vecs[R.dense_text(docs[d])] @ qvec) for d in ids if R.dense_text(docs[d]) in doc_vecs}
    return {d: r for r, d in enumerate(sorted(sims, key=lambda d: -sims[d]))}


def metrics(rows):
    n, active = len(rows), R.active_ids(TODAY)

    def rec(g, r):
        return len(set(g) & set(r)) / len(g)
    return {"R@3": sum(rec(g, a) for g, a, _, _ in rows) / n, "R@5": sum(rec(g, b) for g, _, b, _ in rows) / n,
            "MRR": sum(next((1 / (i + 1) for i, d in enumerate(c) if d in g), 0) for g, _, _, c in rows) / n,
            "Hit@3": sum(bool(set(g) & set(a)) for g, a, _, _ in rows) / n,
            "trap@5": sum(any(d not in active for d in b) for _, _, b, _ in rows)}


def cmd_offline():
    qvecs, doc_vecs = load_qvecs()
    data = sets()
    R.warmup()
    t0 = time.perf_counter()
    indexes = {"plain": build_index(use_header=False), "header": build_index(),
               "header+dense": build_index(dense=True), "d2q": build_index(d2q=True),
               "d2q+dense": build_index(d2q=True, dense=True)}
    build_s = time.perf_counter() - t0

    def v19(q, k, dense=True):
        dr = doc_dense_rank(qvecs[q["query"]], doc_vecs) if dense else None
        return R.search(q["query"], q["intents"], today=TODAY, k=k, max_docs=max(k, R.MAX_DOCS), orders=q["orders"],
                        intent_desc=INTENTS, escalation=q.get("esc"), dense_rank=dr).doc_ids()

    def chunked(name, dense):
        idx = indexes[name]

        def fn(q, k):
            return C.search(idx, q["query"], q["intents"], today=TODAY, k=k, max_docs=max(k, R.MAX_DOCS), orders=q["orders"],
                            intent_desc=INTENTS, escalation=q.get("esc"), qvec=qvecs[q["query"]] if dense else None).doc_ids()
        return fn

    methods = {
        "v14 섹션 단위 (임베딩 없음)": lambda q, k: v19(q, k, dense=False),
        "v19 섹션 단위 + bge-m3 ×2 (기준선)": v19,
        "① 조항 단위 (머리말 없음, 임베딩 없음)": chunked("plain", False),
        "① 조항 단위 + 머리말 (임베딩 없음)": chunked("header", False),
        "①② 조항+머리말 → 섹션 재집계 + bge-m3 ×2": chunked("header+dense", True),
        "④ doc2query (조항+머리말+예상 질문, 임베딩 없음)": chunked("d2q", False),
        "①②④ 조합 + bge-m3 ×2 (조각·예상 질문 임베딩)": chunked("d2q+dense", True),
    }
    table = {}
    for name, fn in methods.items():
        table[name] = {}
        for sname, qs in data.items():
            t0 = time.perf_counter()
            rows = [(q["gold"], fn(q, 3), fn(q, 5), fn(q, 10)) for q in qs]
            table[name][sname] = {**metrics(rows), "ms": (time.perf_counter() - t0) * 1000 / (3 * len(qs))}
        print(name, {s: f'R@3 {v["R@3"]:.0%} R@5 {v["R@5"]:.0%}' for s, v in table[name].items()}, flush=True)

    loss = chunk_loss(indexes["d2q+dense"], qvecs, data["public"])
    st = state()
    report = {"run_at": dt.datetime.now().isoformat(timespec="seconds"), "n": {s: len(v) for s, v in data.items()},
              "chunks": len(indexes["header"].chunks), "index_chars": {k: v.size_chars for k, v in indexes.items()},
              "section_chars": sum(len(R._body(d["text"])) for d in R.current_docs().values()), "build_s": round(build_s, 2),
              "table": table, "chunk_return": loss, "state": st}
    path = OUT / f"chunking_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print_table(report)
    print(f"\n저장: {path.relative_to(ROOT)}")


def chunk_loss(idx, qvecs, public):
    """조각 반환(±1 이웃)이 섹션 통째 반환보다 잃는 것: 정책 문서 블록 글자 수, 공개셋 필수문구 중 섹션엔 있는데 조각엔 없는 것 (측정용)"""
    cases = {e["id"]: e for e in load_eval()}
    full_chars = chunk_chars = 0
    in_full = in_chunk = 0
    lost = []
    for q in public:
        kw = dict(today=TODAY, orders=q["orders"], intent_desc=INTENTS, escalation=q.get("esc"), qvec=qvecs[q["query"]])
        full = C.search(idx, q["query"], q["intents"], return_mode="parent", **kw)
        part = C.search(idx, q["query"], q["intents"], return_mode="chunks", **kw)
        ft, pt = "\n".join(h.text for h in full.hits), "\n".join(h.text for h in part.hits)
        full_chars, chunk_chars = full_chars + len(ft), chunk_chars + len(pt)
        for s in cases[q["id"]]["expected"]["must_include"]:
            if s in ft:
                in_full += 1
                if s in pt:
                    in_chunk += 1
                else:
                    lost.append((q["id"], s))
    return {"avg_chars_parent": full_chars / len(public), "avg_chars_chunks": chunk_chars / len(public),
            "must_in_parent": in_full, "must_in_chunks": in_chunk, "lost": lost}


def print_table(rep):
    print("\n| 설정 | dev A R@3 | dev A R@5 | dev A MRR | dev B R@3 | dev B R@5 | dev B MRR | dev B Hit@3 | 공개셋 R@3 | 함정@5 | ms/질의 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, r in rep["table"].items():
        a, b, p = r["devA"], r["devB"], r["public"]
        print(f"| {name} | {a['R@3']:.0%} | {a['R@5']:.0%} | {a['MRR']:.2f} | {b['R@3']:.0%} | {b['R@5']:.0%} | {b['MRR']:.2f} | "
              f"{b['Hit@3']:.0%} | {p['R@3']:.0%} | {a['trap@5'] + b['trap@5'] + p['trap@5']} | {b['ms']:.1f} |")
    print("\n조각 반환:", {k: v for k, v in rep["chunk_return"].items() if k != "lost"}, "잃은 필수문구:", rep["chunk_return"]["lost"])


def cmd_returns():
    """조각 반환 설정별: 정책 문서 블록 글자 수 · 공개셋 필수문구 손실 (섹션 통째 대비, 측정용) — LLM 0회"""
    qvecs, _ = load_qvecs()
    idx = build_index(d2q=True, dense=True)
    public = sets()["public"]
    cases = {e["id"]: e for e in load_eval()}
    R.warmup()
    rows = {}
    for nb, hits in [(1, 2), (1, 1), (0, 2), (0, 1)]:
        tot_p = tot_c = inp = inc = 0
        lost = []
        for q in public:
            kw = dict(today=TODAY, orders=q["orders"], intent_desc=INTENTS, escalation=q.get("esc"), qvec=qvecs[q["query"]])
            full = C.search(idx, q["query"], q["intents"], return_mode="parent", **kw)
            ft = "\n".join(h.text for h in full.hits)
            matched_by_doc = {}
            part = C.search(idx, q["query"], q["intents"], return_mode="parent", **kw)  # 같은 순위로 조각만 다시 잘라 냄
            texts = []
            for h in part.hits:
                own = [c for c in idx.chunks if c.doc_id == h.doc_id]
                cid = next((r.split()[1] for r in h.reasons if r.startswith("조각 ")), None)
                matched = [cid] if cid else []
                if cid and hits > 1:  # 같은 문서의 다음으로 잘 맞은 조각 (BM25+임베딩 결합 순위 근사: 질의 BM25)
                    sc = idx.bm25_scores(R.tokenize(q["query"]))
                    extra = sorted((c.chunk_id for c in own if c.chunk_id != cid), key=lambda c: -sc[c])[:hits - 1]
                    matched += extra
                texts.append(C.chunk_text(idx, h.doc_id, matched, nb, max_hits=hits) or h.text)
                matched_by_doc[h.doc_id] = matched
            pt = "\n".join(texts)
            tot_p, tot_c = tot_p + len(ft), tot_c + len(pt)
            for s in cases[q["id"]]["expected"]["must_include"]:
                if s in ft:
                    inp += 1
                    if s in pt:
                        inc += 1
                    else:
                        lost.append(f'{q["id"]}:{s}')
        rows[f"이웃 ±{nb} · 맞은 조각 {hits}개"] = {"chars_parent": tot_p / len(public), "chars_chunks": tot_c / len(public),
                                              "saving": 1 - tot_c / tot_p, "must_in_parent": inp, "must_in_chunks": inc, "lost": lost}
        print(f"이웃 ±{nb} · 조각 {hits}개: {tot_p / len(public):.0f} → {tot_c / len(public):.0f}자 (−{1 - tot_c / tot_p:.0%}) · 필수문구 {inc}/{inp} · 잃음 {lost}", flush=True)
    path = OUT / f"chunking_returns_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장: {path.relative_to(ROOT)}")


# ================================================================ end-to-end (공개셋, 점수판 미반영)


def cmd_e2e(config):
    """config: parent(①②④+임베딩, 섹션 통째) · chunks(같은 순위, 맞은 조각 ±1만)"""
    from core import live, tools
    from evaluation.run_eval import evaluate
    from evaluation.scoring import summarize
    from systems import VERSIONS
    idx = build_index(d2q=True, dense=True)
    mode = {"parent": "parent", "chunks": "chunks"}[config]

    def search_knowledge(self, query="", intents=None, order_ids=None, escalation=None, **_):
        orders = [ORDERS[i] for i in order_ids or [] if i in ORDERS and ORDERS[i]["customer_id"] == self.customer_id]
        index = R._DENSE["index"]
        qvec = index.query_vec.get(query) if index is not None else None  # 워크플로가 dense_prepare 로 미리 인코딩한 질의 벡터
        found = C.search(idx, query, intents or [], today=self.now.date(), orders=orders, intent_desc=INTENTS,
                         escalation=escalation, qvec=qvec, return_mode=mode)
        self.last_search = found
        self.res.docs += [h.meta for h in found.hits]
        self.res.faq_seen = getattr(self.res, "faq_seen", []) + [f["faq_id"] for f in found.faqs]
        return found.as_docs()

    tools.ToolBox.search_knowledge = search_knowledge
    live.SafeCaller.__init__.__defaults__ = (30.0,) + live.SafeCaller.__init__.__defaults__[1:]
    base = VERSIONS[BASE_VERSION]
    version = dataclasses.replace(base, id=f"{BASE_VERSION}-chunk-{config}", opts={**base.opts, "tracing": True})
    rows = evaluate(version, load_eval())
    summary = summarize(rows)
    st = state()
    st["llm_calls"] += sum(r["llm_calls"] for r in rows)
    save_state(st)
    for r in rows:
        r.pop("spans", None)
    path = OUT / f"chunking_e2e_{config}_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({"config": config, "base": BASE_VERSION, "summary": summary, "rows": rows}, ensure_ascii=False,
                               indent=1, default=str), encoding="utf-8")
    keys = ("pass_rate", "draft_pass_rate", "include_rate", "ref_recall", "latency_avg", "latency_p95", "tokens_avg", "llm_calls_avg")
    print(json.dumps({k: summary.get(k) for k in keys}, ensure_ascii=False))
    print(f"저장: {path.relative_to(ROOT)} · LLM 누적 {st['llm_calls']}회")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["chunks", "doc2query", "embed", "offline", "returns", "e2e"])
    ap.add_argument("config", nargs="?", choices=["parent", "chunks"])
    a = ap.parse_args()
    {"chunks": cmd_chunks, "doc2query": cmd_doc2query, "embed": cmd_embed, "offline": cmd_offline, "returns": cmd_returns}.get(a.cmd, lambda: cmd_e2e(a.config))()
