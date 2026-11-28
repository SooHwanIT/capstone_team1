"""검색 실험 — 정책 문서 검색 방법 비교
글자 bigram 겹침(베이스라인) / BM25 / 임베딩(dense) / 하이브리드(RRF) / 하이브리드 + FAQ 확장

실행 (프로젝트 폴더에서):
  uv run python experiments/retrieval_experiment.py                         # 전체 (처음 실행 시 모델 다운로드 약 5.5GB)
  uv run python experiments/retrieval_experiment.py --models bge-m3 kure    # 일부 임베딩 모델만
  uv run python experiments/retrieval_experiment.py --models none           # 임베딩 없이 bigram·BM25 만

정답 데이터
- eval : data/eval/eval_public.jsonl 30문항의 expected.reference_docs
- faq  : 게시중(published) FAQ 질문 → related_docs 중 현행 문서. 고객 말투와 비슷한 질문으로 표본을 늘리는 용도.
         FAQ 확장 방법은 질문으로 쓴 FAQ 자신을 인덱스에서 빼고 측정 (leave-one-out)
주의: eval 문항을 보고 방법을 고치지 않음. eval 은 측정용으로만 사용.

검색 대상 (pool)
- 필터: status=approved + 적용 기간 안 (2026-11-28 기준) 정책 46개, FAQ 는 published 만.
        internal 문서(MAN-001 등)는 에스컬레이션 판단 등 시스템이 쓰므로 포함 (고객 노출 차단은 답변 단계 몫)
- 전체: 필터 없이 정책 55개 + FAQ 100개 (베이스라인 조건). 함정 문서(deprecated·draft 등)가 top-3 에 끼는 비율도 측정
"""
import argparse
import datetime as dt
import gc
import json
import os
import pathlib
import re
import sys
import time
from collections import defaultdict

import numpy as np
from rank_bm25 import BM25Okapi

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.data import DEFAULT_NOW, POLICY_DOCS, load_eval, load_json  # noqa: E402
from core.search import bigrams, is_active  # noqa: E402

try:
    from kiwipiepy import Kiwi
    KIWI = Kiwi()
except ImportError:  # 형태소 분석기가 없으면 bigram BM25 만 측정
    KIWI = None

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

TODAY = DEFAULT_NOW.date()
K_RRF = 60  # RRF 표준 상수
MODELS = {  # 이름: (Hugging Face id, 질의 접두어, 문서 접두어, 대략 크기)
    "ko-sroberta": ("jhgan/ko-sroberta-multitask", "", "", "440MB"),
    "e5-small": ("intfloat/multilingual-e5-small", "query: ", "passage: ", "470MB"),
    "bge-m3": ("BAAI/bge-m3", "", "", "2.3GB"),
    "kure": ("nlpai-lab/KURE-v1", "", "", "2.3GB"),
}

# ---------------------------------------------------------------- 데이터


def clean(text):
    """'## [SHIP-001] 기본 배송 정책' 헤더 → '기본 배송 정책' (문서 ID 는 검색 신호가 아니므로 제거)"""
    return re.sub(r"^## \[[^\]]+\]\s*", "", text).strip()


DOC_IDS = [d["meta"]["doc_id"] for d in POLICY_DOCS]
RAW_TEXT = {d["meta"]["doc_id"]: d["text"] for d in POLICY_DOCS}  # 베이스라인은 원문 그대로
DOC_TEXT = {i: clean(t) for i, t in RAW_TEXT.items()}
ACTIVE = {d["meta"]["doc_id"] for d in POLICY_DOCS if is_active(d["meta"], TODAY)}
STATUS = {d["meta"]["doc_id"]: d["meta"]["status"] for d in POLICY_DOCS}
FAQS = load_json("knowledge/faq.json")
FAQ_INDEX = {f["faq_id"]: n for n, f in enumerate(FAQS)}


def make_pools():
    active_faqs = [f for f in FAQS if f["status"] == "published"]
    return {
        "필터": {
            "docs": [i for i in DOC_IDS if i in ACTIVE],
            "faqs": [(f["faq_id"], [r for r in f["related_docs"] if r in ACTIVE]) for f in active_faqs],
        },
        "전체": {
            "docs": DOC_IDS,
            "faqs": [(f["faq_id"], f["related_docs"]) for f in FAQS],
        },
    }


def query_sets():
    ev = [(e["id"], e["query"], e["expected"]["reference_docs"]) for e in load_eval()]
    fq = [(f["faq_id"], f["question"], [r for r in f["related_docs"] if r in ACTIVE])
          for f in FAQS if f["status"] == "published"]
    return {"eval": ev, "faq": [q for q in fq if q[2]]}


# ---------------------------------------------------------------- 토크나이저 · 순위 결합


def tok_bigram(text):
    """어절 안에서 글자 2개씩 (한 글자 어절은 그대로)"""
    out = []
    for w in re.findall(r"\w+", text):
        out += [w[i:i + 2] for i in range(len(w) - 1)] or [w]
    return out


KIWI_TAGS = ("NNG", "NNP", "NR", "SL", "SN", "SH", "XR", "VV", "VA", "MAG")


def tok_kiwi(text):
    """Kiwi 형태소 분석 → 내용어(명사·동사·형용사 어간·외국어·숫자 등)만"""
    return [t.form for t in KIWI.tokenize(text) if t.tag.split("-")[0] in KIWI_TAGS]


def order(ids, scores):
    """점수 내림차순 (동점은 원래 순서 유지 — 베이스라인 sorted(reverse=True) 와 동일)"""
    return [ids[i] for i in np.argsort(-np.asarray(scores, dtype=float), kind="stable")]


def rrf(*rank_maps):
    """Reciprocal Rank Fusion. rank_map = {doc_id: 0부터 시작하는 순위}"""
    score = defaultdict(float)
    for m in rank_maps:
        for d, r in m.items():
            score[d] += 1 / (K_RRF + r + 1)
    return sorted(score, key=score.get, reverse=True)


def as_rank_map(ranking):
    return {d: r for r, d in enumerate(ranking)}


def faq_rank_map(faq_order, faqs, exclude):
    """FAQ 순위 → 연결 문서 순위. 문서는 가장 위에 있는 FAQ 의 순위를 받음. exclude: leave-one-out 용 faq_id"""
    out, r = {}, 0
    for i in faq_order:
        fid, docs = faqs[i]
        if fid == exclude or not docs:
            continue
        for d in docs:
            out.setdefault(d, r)
        r += 1
    return out


# ---------------------------------------------------------------- 측정


def metrics(rows):
    """rows: [(정답 문서 목록, 검색 순위 목록)]"""
    n = len(rows)

    def recall(k):
        return sum(len(set(g) & set(r[:k])) / len(g) for g, r in rows) / n

    return {
        "R@1": recall(1), "R@3": recall(3), "R@5": recall(5),
        "MRR": sum(next((1 / (i + 1) for i, d in enumerate(r) if d in g), 0) for g, r in rows) / n,
        "Hit@3": sum(bool(set(g) & set(r[:3])) for g, r in rows) / n,
        "함정@3": sum(any(d not in ACTIVE for d in r[:3]) for g, r in rows) / n,
    }


def timed(fn, queries):
    """질의마다 순위를 계산하고 질의당 평균 ms 를 함께 돌려줌"""
    t0 = time.perf_counter()
    out = {qid: fn(qid, q) for qid, q in queries}
    return out, (time.perf_counter() - t0) * 1000 / len(queries)


def run(model_names):
    sets = query_sets()
    queries = [(qid, q) for s in sets.values() for qid, q, _ in s]
    pools = make_pools()
    tokenizers = {"bigram": tok_bigram} | ({"Kiwi": tok_kiwi} if KIWI else {})
    hybrid_tok = "Kiwi" if KIWI else "bigram"
    rankings = {p: {} for p in pools}  # pool → 방법 → qid → 순위 목록
    latency = {}  # 방법 → 질의당 ms (필터 pool 기준)
    lex = {p: {} for p in pools}  # 하이브리드에 쓸 BM25 순위

    print(f"질의: eval {len(sets['eval'])}개 · faq {len(sets['faq'])}개 | "
          f"pool: 필터 {len(pools['필터']['docs'])}개 · 전체 {len(pools['전체']['docs'])}개 | 기준일 {TODAY}")
    if not KIWI:
        print("※ kiwipiepy 가 없어 Kiwi BM25 는 건너뜀 (하이브리드는 bigram BM25 사용)")

    # 1) 어휘 기반 (bigram 겹침 · BM25)
    for pname, pool in pools.items():
        docs = pool["docs"]
        doc_bigrams = [bigrams(RAW_TEXT[d]) for d in docs]
        name = "bigram 겹침 (현재 베이스라인)"
        rankings[pname][name], ms = timed(lambda _, q: order(docs, [len(bigrams(q) & b) for b in doc_bigrams]), queries)
        latency.setdefault(name, ms)
        for tname, tok in tokenizers.items():
            bm = BM25Okapi([tok(DOC_TEXT[d]) for d in docs])
            name = f"BM25 · {tname}"
            rankings[pname][name], ms = timed(lambda _, q: order(docs, bm.get_scores(tok(q))), queries)
            latency.setdefault(name, ms)
            if tname == hybrid_tok:
                lex[pname] = rankings[pname][name]
    bm25_ms = latency[f"BM25 · {hybrid_tok}"]

    # 2) 임베딩 · 하이브리드 · FAQ 확장
    build_info = {}
    for mname in model_names:
        from sentence_transformers import SentenceTransformer  # 무거우므로 필요할 때만

        hf_id, qp, dp, size = MODELS[mname]
        print(f"\n[{mname}] {hf_id} 불러오는 중 (처음이면 {size} 다운로드)...", flush=True)
        t0 = time.perf_counter()
        model = SentenceTransformer(hf_id, device="cpu")
        model.max_seq_length = min(model.max_seq_length or 512, 512)
        load_s = time.perf_counter() - t0

        def enc(texts, prefix):
            return model.encode([prefix + t for t in texts], batch_size=16, normalize_embeddings=True,
                                show_progress_bar=False)

        t0 = time.perf_counter()
        doc_vec = dict(zip(DOC_IDS, enc([DOC_TEXT[d] for d in DOC_IDS], dp)))
        faq_vec = enc([f["question"] for f in FAQS], qp)  # FAQ 질문 ↔ 고객 질문은 대칭 비교라 질의 접두어 사용
        index_s = time.perf_counter() - t0
        q_vec = dict(zip([qid for qid, _ in queries], enc([q for _, q in queries], qp)))

        enc([queries[0][1]], qp)  # 워밍업 후 실제 서비스처럼 한 개씩 인코딩한 시간을 잼
        t0 = time.perf_counter()
        for _, q in queries[:20]:
            enc([q], qp)
        enc_ms = (time.perf_counter() - t0) * 1000 / 20
        build_info[mname] = {"dim": len(next(iter(doc_vec.values()))), "load_s": load_s,
                             "index_s": index_s, "query_ms": enc_ms, "max_seq": model.max_seq_length}
        print(f"  차원 {build_info[mname]['dim']} · 로딩 {load_s:.1f}s · 문서·FAQ {len(DOC_IDS) + len(FAQS)}개 인코딩 "
              f"{index_s:.1f}s · 질의 1개 인코딩 {enc_ms:.0f}ms · max_seq {model.max_seq_length}")

        for pname, pool in pools.items():
            docs, faqs = pool["docs"], pool["faqs"]
            dmat = np.stack([doc_vec[d] for d in docs])
            fmat = faq_vec[[FAQ_INDEX[fid] for fid, _ in faqs]]

            def dense(qid, _):
                return order(docs, dmat @ q_vec[qid])

            def hybrid(qid, q):
                return rrf(as_rank_map(dense(qid, q)), as_rank_map(lex[pname][qid]))

            def hybrid_faq(qid, q):
                faq_order = np.argsort(-(fmat @ q_vec[qid]), kind="stable")
                return rrf(as_rank_map(dense(qid, q)), as_rank_map(lex[pname][qid]),
                           faq_rank_map(faq_order, faqs, exclude=qid))

            for name, fn, extra_ms in [(f"임베딩 · {mname}", dense, 0),
                                       (f"하이브리드 · {mname} + BM25", hybrid, bm25_ms),
                                       (f"하이브리드 + FAQ 확장 · {mname}", hybrid_faq, bm25_ms)]:
                rankings[pname][name], ms = timed(fn, queries)
                latency.setdefault(name, ms + enc_ms + extra_ms)

        del model
        gc.collect()

    return sets, rankings, latency, build_info


# ---------------------------------------------------------------- 출력


def report(sets, rankings, latency, build_info):
    gold = {qid: g for s in sets.values() for qid, _, g in s}
    scores = {p: {m: {s: metrics([(gold[qid], r[qid]) for qid, _, _ in sets[s]]) for s in sets}
                  for m, r in methods.items()} for p, methods in rankings.items()}
    pct = "{:.0%}".format

    print("\n## 1. 필터 pool (approved + 기간 내 46개) — 실제 서비스 조건\n")
    print("| 방법 | eval R@1 | eval R@3 | eval R@5 | eval MRR | faq R@1 | faq R@3 | faq R@5 | faq MRR | 질의당 ms |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for m, s in scores["필터"].items():
        e, f = s["eval"], s["faq"]
        print(f"| {m} | {pct(e['R@1'])} | {pct(e['R@3'])} | {pct(e['R@5'])} | {e['MRR']:.2f} "
              f"| {pct(f['R@1'])} | {pct(f['R@3'])} | {pct(f['R@5'])} | {f['MRR']:.2f} | {latency[m]:.0f} |")

    print("\n## 2. 필터 없음 (정책 55개 + FAQ 100개) — 베이스라인 조건\n")
    print("| 방법 | eval R@3 | eval 함정@3 | faq R@3 | faq 함정@3 |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for m, s in scores["전체"].items():
        e, f = s["eval"], s["faq"]
        print(f"| {m} | {pct(e['R@3'])} | {pct(e['함정@3'])} | {pct(f['R@3'])} | {pct(f['함정@3'])} |")
    print("\n함정@3 = top-3 안에 현행이 아닌 문서(deprecated·draft·rejected·unverified·expired)가 하나라도 낀 질의 비율")

    base = "bigram 겹침 (현재 베이스라인)"
    best = max(scores["필터"], key=lambda m: scores["필터"][m]["eval"]["MRR"] + scores["필터"][m]["faq"]["MRR"])
    print(f"\n## 3. eval 문항별 top-3 — 베이스라인(전체 pool) vs 최고 방법(필터 pool: {best})\n")
    print("`*` = 정답 문서, `!` = 현행이 아닌 문서\n")
    print("| ID | 질문 | 정답 | 베이스라인 top-3 | 최고 top-3 |")
    print("| --- | --- | --- | --- | --- |")

    def mark(ids, g):
        return ", ".join(d + ("*" if d in g else "") + ("" if d in ACTIVE else "!") for d in ids)

    for qid, q, g in sets["eval"]:
        b, t = rankings["전체"][base][qid][:3], rankings["필터"][best][qid][:3]
        print(f"| {qid} | {q} | {', '.join(g)} | {mark(b, g)} | {mark(t, g)} |")

    if build_info:
        print("\n## 4. 임베딩 모델 비용 (CPU)\n")
        print("| 모델 | 차원 | 로딩 s | 문서+FAQ 인코딩 s | 질의 1개 ms | max_seq |")
        print("| --- | ---: | ---: | ---: | ---: | ---: |")
        for m, b in build_info.items():
            print(f"| {MODELS[m][0]} | {b['dim']} | {b['load_s']:.1f} | {b['index_s']:.1f} | {b['query_ms']:.0f} | {b['max_seq']} |")

    out = ROOT / "outputs"
    out.mkdir(exist_ok=True)
    path = out / f"retrieval_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({
        "today": str(TODAY), "scores": scores, "latency_ms": latency, "models": build_info,
        "top5": {p: {m: {qid: r[:5] for qid, r in rs.items()} for m, rs in ms.items()} for p, ms in rankings.items()},
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n상세 결과 저장: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", nargs="+", default=list(MODELS), choices=[*MODELS, "none"],
                    help="비교할 임베딩 모델 (none = 임베딩 생략)")
    args = ap.parse_args()
    report(*run([m for m in args.models if m != "none"]))
