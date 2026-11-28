"""정책 문서 조항 단위 분할 + 조각 검색 (실험용 선택 모듈 — 기본 경로에 연결하지 않음, 01_지식검색.md 14절)

분할   : 섹션('## [DOC_ID] 제목') 하나를 조항으로 나눈다. 번호 항목('1. …')은 아래 들여쓴 하위 항목('- …')과 함께 한 조각,
         표는 행마다 한 조각(머리 행을 붙여 '열: 값' 꼴로), 그 밖의 문단은 문단마다 한 조각.
머리말 : 색인할 때 각 조각 앞에 '문서 모음 제목 › 섹션 제목'을 붙인다 (조각만 보면 무슨 정책인지 모르는 문제).
상속   : 조각은 원문 섹션의 meta(doc_id·status·effective 기간·visibility)를 그대로 가진다 → 현행 필터·internal 규칙이 그대로 적용.
검색   : core.retrieval 과 같은 신호(BM25 형태소 3목록 RRF·의도 라우팅·질의 1위 유지·데이터 연결 문서·임베딩)를 조각 단위로 계산하고,
         문서 순위는 '가장 잘 맞은 조각'으로 재집계(small-to-big). 반환은 부모 섹션 통째(parent) 또는 맞은 조각 ±이웃(chunks).
doc2query: 조각마다 오프라인으로 만든 예상 질문을 색인 텍스트에 덧붙일 수 있다 (질의 시점 LLM 0회).
"""
import re
from dataclasses import dataclass, field
from functools import lru_cache

from rank_bm25 import BM25Okapi

from core import retrieval as R
from core.data import DATA


@dataclass
class Chunk:
    chunk_id: str          # 'REF-001#2'
    doc_id: str
    meta: dict             # 원문 섹션 meta 를 그대로 (status·effective_from/to·visibility 상속)
    text: str              # 원문 조각 (답변용 — 번호·표기 그대로)
    header: str            # '문서 모음 제목 › 섹션 제목'
    index_text: str        # 색인용 (머리말 + 꾸밈 제거 본문)
    order: int             # 섹션 안 순서 (이웃 조각 찾기)
    questions: list = field(default_factory=list)  # doc2query


# ---------------------------------------------------------------- 분할


@lru_cache(maxsize=1)
def file_titles():
    """doc_id → 문서 모음 제목 ('# A사 배송 정책 문서 모음' 의 'A사 배송 정책 문서 모음')"""
    out = {}
    for f in sorted((DATA / "knowledge").glob("*.md")):
        text = f.read_text(encoding="utf-8")
        title = (re.search(r"^# (.+)$", text, re.M) or [None, f.stem])[1].strip()
        out.update({i: title for i in re.findall(r"^## \[([^\]]+)\]", text, re.M)})
    return out


def _plain(text):
    return re.sub(r"\s+", " ", re.sub(r"\*\*|`|^>\s*", "", text, flags=re.M)).strip()


def _table_rows(lines):
    """마크다운 표 → [(원문 머리+행, '열: 값 · …')]"""
    cells = [[c.strip() for c in line.strip().strip("|").split("|")] for line in lines]
    head, rows = cells[0], [r for r in cells[1:] if not all(set(c) <= set("-: ") for c in r)]
    out = []
    for r in rows:
        raw = f"{lines[0].strip()}\n| {' | '.join(r)} |"
        out.append((raw, _plain(" · ".join(f"{h}: {v}" for h, v in zip(head, r)))))
    return out


def split_doc(doc):
    """섹션 하나 → 조각 목록. 첫 줄(섹션 제목)은 머리말로만 쓴다"""
    meta, doc_id = doc["meta"], doc["meta"]["doc_id"]
    lines = R._body(doc["text"]).split("\n")
    title = meta.get("title") or lines[0].strip()
    header = f"{file_titles().get(doc_id, '')} › {title}".strip(" ›")
    pieces, buf, table = [], [], []  # (원문, 색인 본문)

    def flush():
        if buf:
            raw = "\n".join(buf).strip()
            pieces.append((raw, _plain(raw)))
            buf.clear()

    def flush_table():
        if table:
            pieces.extend(_table_rows(table))
            table.clear()

    for line in lines[1:]:
        s = line.strip()
        if s.startswith("|"):
            flush()
            table.append(line)
            continue
        flush_table()
        if not s:
            flush()
        elif re.match(r"^\d+\.\s", s):      # 새 번호 항목
            flush()
            buf.append(line.rstrip())
        elif re.match(r"^[-*]\s", s) and buf:  # 하위 항목은 앞 항목에 붙임
            buf.append(line.rstrip())
        else:
            if buf and not re.match(r"^\d+\.\s", buf[0].strip()):
                buf.append(line.rstrip())
            else:
                flush()
                buf.append(line.rstrip())
    flush()
    flush_table()
    if not pieces:  # 본문이 제목뿐인 섹션
        pieces = [(title, title)]
    return [Chunk(f"{doc_id}#{n}", doc_id, meta, raw, header, f"{header}\n{body}", n)
            for n, (raw, body) in enumerate(pieces, 1)]


def all_chunks(docs=None):
    docs = docs or R.current_docs()
    return [c for d in docs.values() for c in split_doc(d)]


# ---------------------------------------------------------------- 색인


class ChunkIndex:
    """조각 BM25 (+ 선택: 머리말 · doc2query 질문 · 임베딩 벡터)"""

    def __init__(self, chunks, use_header=True, questions=None, vectors=None, question_vectors=None):
        self.chunks = chunks
        self.by_id = {c.chunk_id: c for c in chunks}
        for c in chunks:
            c.questions = list((questions or {}).get(c.chunk_id, []))
        texts = [(c.index_text if use_header else _plain(c.text)) + ("\n" + "\n".join(c.questions) if c.questions else "")
                 for c in chunks]
        self.bm25 = BM25Okapi([R.tokenize(t) for t in texts])
        self.vectors = vectors                     # {chunk_id: 벡터} (머리말 포함 조각 임베딩)
        self.question_vectors = question_vectors   # {chunk_id: [벡터, …]} (doc2query 질문 임베딩)
        self.size_chars = sum(len(t) for t in texts)

    def bm25_scores(self, tokens):
        return dict(zip((c.chunk_id for c in self.chunks), self.bm25.get_scores(tokens)))

    def dense_scores(self, qvec):
        """조각 점수 = max(조각 임베딩, 그 조각 예상 질문 임베딩들)과 질의의 코사인"""
        out = {}
        for c in self.chunks:
            vals = []
            if self.vectors and c.chunk_id in self.vectors:
                vals.append(float(self.vectors[c.chunk_id] @ qvec))
            for v in (self.question_vectors or {}).get(c.chunk_id, []):
                vals.append(float(v @ qvec))
            if vals:
                out[c.chunk_id] = max(vals)
        return out


# ---------------------------------------------------------------- 검색 (조각 → 문서 재집계)


def _rank(scores):
    ordered = sorted((d for d, s in scores.items() if s > 0), key=lambda d: -scores[d])
    return {d: r for r, d in enumerate(ordered)}


def search(index, query, intents=(), today=None, k=R.K, orders=(), *, intent_desc=None, escalation=None,
           max_docs=R.MAX_DOCS, qvec=None, dense_weight=R.DENSE_WEIGHT, return_mode="parent", neighbors=1,
           use_routes=True, keep_top=True):
    """조각 단위로 점수를 내고 문서 순위로 재집계. return_mode: 'parent'(섹션 통째) · 'chunks'(맞은 조각 ±neighbors)"""
    docs = R.current_docs()
    active = R.active_ids(today, docs)
    owner = {}  # 조각 → 집계할 현행 문서 (구버전 섹션 조각은 superseded_by 후속 문서로 — v14 이월과 같음)
    for c in index.chunks:
        d = c.doc_id if c.doc_id in active else R.successor(c.doc_id, active, docs)
        if d:
            owner[c.chunk_id] = d
    routes = R.routes_for(intents) if use_routes else []
    q_tokens = R.tokenize(query)
    hint = R.tokenize(R.intent_hint(intents, intent_desc))
    plain = {c: s for c, s in index.bm25_scores(q_tokens).items() if c in owner}
    hinted = {c: s for c, s in index.bm25_scores(q_tokens + hint).items() if c in owner} if hint else plain
    plain_rank = _rank(plain)
    route_rank = _rank({c: s for c, s in hinted.items() if owner[c].split("-")[0] in routes})
    dense = _rank({c: s + 2 for c, s in index.dense_scores(qvec).items() if c in owner}) if qvec is not None else {}
    fused = R.rrf(plain_rank, route_rank, *([_rank(hinted)] if hint else []), *([dense] * dense_weight if dense else []))
    chunk_order = sorted(fused, key=lambda c: -fused[c])
    doc_order, best = [], {}
    for c in chunk_order:  # small-to-big: 문서 순위 = 가장 잘 맞은 조각의 순위
        d = owner[c]
        best.setdefault(d, []).append(c)
        if d not in doc_order:
            doc_order.append(d)

    links = R.linked_docs(orders, intents, active, escalation, docs)
    chosen = list(links)[:max_docs - 1]
    ranked = [d for d in doc_order if d not in chosen]
    picked = ranked[:max(1, min(k, max_docs - len(chosen)))]
    top_chunk = min(plain_rank, key=plain_rank.get) if plain_rank else None
    top = owner.get(top_chunk)
    kept = keep_top and top is not None and top not in chosen + picked and len(picked) >= 2
    if kept:
        picked = picked[:-1] + [top]
    chosen += picked

    hits = []
    for d in chosen:
        m = docs[d]["meta"]
        matched = [c for c in best.get(d, []) if index.by_id[c].doc_id == d]  # 이 문서 자신의 조각 (이월 조각 제외)
        why = [f"연결: {links[d]}"] if d in links else []
        if matched:
            mc = index.by_id[matched[0]]
            why.append(f"조각 {mc.chunk_id} {chunk_order.index(matched[0]) + 1}위")
            if matched[0] in dense:
                why.append(f"임베딩 {dense[matched[0]] + 1}위")
        if route_rank and any(owner[c] == d for c in route_rank):
            why.append(f'의도→{d.split("-")[0]}')
        if kept and d == top:
            why.append("질의 1위 유지")
        text = docs[d]["text"] if return_mode == "parent" else chunk_text(index, d, matched, neighbors) or docs[d]["text"]
        hits.append(R.Hit(d, m.get("title") or "", m["status"], text, m, round(fused.get(matched[0], 0.0), 4) if matched else 0.0, why))
    return R.SearchResult(hits, R.pick_faqs(q_tokens, set(chosen)), routes)


def chunk_text(index, doc_id, matched, neighbors=1, max_hits=2):
    """'## [ID] 제목' + 맞은 조각(최대 max_hits개)과 앞뒤 neighbors 조각 (원문 표기, 섹션 안 순서대로). 맞은 조각이 없으면 None"""
    own = sorted((c for c in index.chunks if c.doc_id == doc_id), key=lambda c: c.order)
    if not matched or not own:
        return None
    keep = set()
    for cid in matched[:max_hits]:
        n = index.by_id[cid].order
        keep |= {o for o in range(n - neighbors, n + neighbors + 1)}
    parts = [c.text for c in own if c.order in keep]
    title = own[0].meta.get("title") or ""
    omitted = len(own) - len(parts)
    return f"## [{doc_id}] {title}\n" + "\n".join(parts) + (f"\n(이 문서의 다른 조항 {omitted}개 생략)" if omitted else "")
