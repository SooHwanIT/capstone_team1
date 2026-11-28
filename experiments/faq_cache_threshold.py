"""v18 FAQ 빠른 경로 — 임베딩 모델과 임계값을 데이터로 정한다 (7 성능)

실행 (프로젝트 폴더에서, PYTHONIOENCODING=utf-8):
  uv run python experiments/faq_cache_threshold.py gen     # FAQ 바꿔 쓰기·개인화 변형·근접 오답 문장 생성 (LLM, 상한 40회, 결과 캐시)
  uv run python experiments/faq_cache_threshold.py embed   # 모델별 임베딩 계산·캐시 + 질의 1건 인코딩 지연 (로컬 캐시 모델만)
  uv run python experiments/faq_cache_threshold.py eval    # 임계값 표·선택값·교차 확인·공개셋 오프라인 판정 → outputs/faq_cache_threshold.json

데이터 (공개셋 문구는 생성 프롬프트·규칙에 쓰지 않는다 — 공개셋은 측정만)
  양성 (맞는 FAQ 로 적중해야 함)
    - dev B(data/eval/dev_paraphrase.jsonl) 단일 FAQ 바꿔 말하기 + 일반 질문인 상담 발화 2건
    - LLM 이 FAQ 질문을 바꿔 쓴 문장 (FAQ 당 2개)
  음성 (캐시가 답하면 안 됨 = 오적중)
    - 과거 상담 첫 고객 발화 200건 (전부 특정 주문 상담 — 그 고객의 주문 목록으로 개인화 규칙 적용)
    - LLM 개인화 변형 (같은 주제를 '내 주문'으로), LLM 근접 오답 + 직접 쓴 근접 오답 (비슷하지만 FAQ 답이 답하지 않는 질문)
    - 캐시 제외 FAQ 의 바꿔 말하기 (다른 FAQ 로 답하면 오답), dev B 복합 질문·개인 상담 발화
지표: 적중률(양성 중 맞는 FAQ 로 적중) · 오답 적중(양성인데 다른 FAQ) · 오적중(음성에서 캐시가 답함, 목표 0)
선택: 오답 적중 0 · 오적중 0 을 지키는 가장 낮은 임계값 → 2분할 교차 확인 → 안전폭
"""
import argparse
import hashlib
import json
import os
import pathlib
import random
import statistics
import sys
import time

os.environ.setdefault("HF_HUB_OFFLINE", "1")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core import faq_cache  # noqa: E402
from core.data import CUSTOMERS, ORDER_LIST, load_eval, load_json  # noqa: E402

OUT = ROOT / "outputs"
GEN_PATH = OUT / "faq_cache_gen.json"
RESULT_PATH = OUT / "faq_cache_threshold.json"
DEVB_PATH = ROOT / "data" / "eval" / "dev_paraphrase.jsonl"
LLM_BUDGET = 40
BATCH = 10
THRESHOLDS = [round(0.50 + i * 0.01, 2) for i in range(50)]
MARGINS = [0.0, 0.02, 0.05]

# 직접 쓴 근접 오답 — 가장 가까운 FAQ 와 낱말은 겹치지만 그 FAQ 답변이 답하지 않는 일반 질문 (개인화 아님)
NEAR_MISS_HAND = [
    "해외에서 주문한 상품도 반품할 수 있나요?", "실버 등급 혜택이 뭔가요?", "냉동식품 교환되나요?",
    "책 비닐 뜯었는데 교환은 되나요?", "편의점 택배로 반품 보내도 되나요?", "적립금으로 결제하면 그만큼도 적립되나요?",
    "쿠폰이랑 적립금 같이 쓸 수 있나요?", "가구 배송비는 얼마인가요?", "속옷 교환은 되나요?",
    "화장품 샘플만 뜯었는데 본품 반품되나요?", "회원 탈퇴하면 주문 내역은 어떻게 되나요?", "비회원도 쿠폰을 쓸 수 있나요?",
    "교환 신청은 어떻게 하나요?", "등급이 내려가면 받은 쿠폰은 어떻게 되나요?", "카드 할부 결제도 되나요?",
    "적립금 소멸 예정 알림은 언제 오나요?", "포장 상자를 버렸는데 반품되나요?", "선물 포장 되나요?",
    "무료배송 쿠폰은 어떻게 받나요?", "반품하면 구매 적립금은 어떻게 되나요?", "새벽배송도 배송지 변경 되나요?",
    "설치 기사님 방문 시간은 몇 시인가요?",
]
# dev B 상담 발화 행 중 일반 정책 질문 (그 외 상담 발화는 개인 상황·처리 요청이라 음성)
DEVB_GENERAL = {"DEVB-32": "FAQ-002", "DEVB-34": "FAQ-037"}
# LLM 이 '개인화 변형'·'근접 오답'으로 만든 문장 중 실제로는 FAQ 답변으로 답할 수 있거나(→ 양성 gold) 애매한(→ drop) 것.
# 사람이 96×2 문장을 읽고 다시 붙인 라벨이다. 적지 않은 것은 생성 라벨(음성) 그대로. 'A|B' 는 두 FAQ 모두 정답.
_P = lambda *ids: {f"FAQ-{i:03d}": f"FAQ-{i:03d}" for i in ids}
PERSONAL_RELABEL = {**_P(6, 7, 8, 9, 12, 19, 24, 25, 27, 28, 30, 31, 32, 34, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50,
                         51, 54, 55, 57, 59, 60, 63, 64, 65, 66, 67, 68, 69, 70, 72, 75, 76, 78, 79, 80, 81, 83, 84, 85, 87, 88,
                         89, 90, 93, 96), "FAQ-017": "drop"}
NEAR_RELABEL = {"FAQ-002": "FAQ-005", "FAQ-006": "FAQ-002", **_P(11, 12, 16, 17, 19), "FAQ-021": "FAQ-023", "FAQ-022": "FAQ-023",
                **_P(24, 25, 26, 30, 31), "FAQ-032": "FAQ-025", "FAQ-034": "FAQ-059", "FAQ-038": "FAQ-037", **_P(39),
                "FAQ-043": "FAQ-044", "FAQ-044": "FAQ-043", **_P(45), "FAQ-050": "FAQ-042", **_P(51), "FAQ-053": "FAQ-052",
                "FAQ-058": "FAQ-060", "FAQ-059": "FAQ-034", "FAQ-060": "FAQ-058|FAQ-060", **_P(63, 64, 67, 70), "FAQ-073": "FAQ-071",
                "FAQ-074": "FAQ-073", **_P(76), "FAQ-077": "FAQ-070", **_P(80, 81, 83, 84, 88, 93, 96),
                **{f"FAQ-{i:03d}": "drop" for i in (1, 3, 9, 23, 47, 52, 71, 87, 90, 95)}}
# 과거 상담 첫 발화 중 일반 정책 질문 (그 외는 특정 주문 상담이라 음성) — 사람이 읽고 붙인 라벨
HISTORY_GENERAL = {"무료배송 얼마부터에요?": "FAQ-002"}


def jdump(obj, path):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")


# ================================================================ gen — LLM 문장 생성 (상한 40회)
GEN_SYSTEM = """너는 한국 온라인 쇼핑몰 고객 발화 데이터를 만든다. 주어진 FAQ 마다 아래 네 종류를 만든다.
- paraphrases (2개): 그 FAQ 답변만으로 완전히 답할 수 있는 같은 뜻의 질문. 원문과 낱말·어순을 바꾸고, 하나는 구어체·짧게, 하나는 간접 표현(오타 1개 허용).
  '제/내 주문', '제가 산' 같은 1인칭 소유, 주문번호, '지금·오늘' 같은 시간 표현은 넣지 않는다.
- personal (1개): 같은 주제지만 말하는 사람 자신의 특정 주문·상품에 대한 질문 (예: '어제 산 ~', '제가 주문한 ~'). 주문 조회가 있어야 답할 수 있어야 한다.
- near_miss (1개): FAQ 질문과 낱말이 많이 겹치지만 그 FAQ 답변으로는 답할 수 없는 다른 질문 (다른 상품군·등급·비용·조건). 일반 질문이고 1인칭 소유는 넣지 않는다.
모든 문장은 고객이 채팅창에 칠 법한 자연스러운 한국어 한 문장."""


def gen_schema():
    item = {"type": "object", "properties": {
        "faq_id": {"type": "string"}, "paraphrases": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2},
        "personal": {"type": "string"}, "near_miss": {"type": "string"}},
        "required": ["faq_id", "paraphrases", "personal", "near_miss"], "additionalProperties": False}
    return {"type": "json_schema", "json_schema": {"name": "faq_variants", "strict": True, "schema": {
        "type": "object", "properties": {"items": {"type": "array", "items": item}}, "required": ["items"], "additionalProperties": False}}}


def cmd_gen():
    from core.llm import chat
    from core.result import Result
    cache = json.loads(GEN_PATH.read_text(encoding="utf-8")) if GEN_PATH.exists() else {"llm_calls": 0, "items": {}}
    todo = [f for f in faq_cache.FAQS if f["status"] == "published" and f["faq_id"] not in cache["items"]]
    for i in range(0, len(todo), BATCH):
        if cache["llm_calls"] >= LLM_BUDGET:
            print("LLM 상한 도달 — 중단")
            break
        batch = todo[i:i + BATCH]
        listing = "\n".join(f'- {f["faq_id"]} | Q: {f["question"]} | A: {f["answer"]}' for f in batch)
        res = Result()
        out = chat(res, [{"role": "system", "content": GEN_SYSTEM}, {"role": "user", "content": f"FAQ 목록:\n{listing}"}],
                   response_format=gen_schema(), temperature=0.4, max_tokens=4000)
        cache["llm_calls"] += 1
        for it in json.loads(out.content)["items"]:
            if it["faq_id"] in {f["faq_id"] for f in batch}:
                cache["items"][it["faq_id"]] = it
        jdump(cache, GEN_PATH)
        print(f"  {i + len(batch)}/{len(todo)} · LLM {cache['llm_calls']}회 · 토큰 {res.prompt_tokens}+{res.completion_tokens}")
    print(f"생성 완료: FAQ {len(cache['items'])}개 · LLM 누적 {cache['llm_calls']}회")


# ================================================================ 데이터셋
def customer_ctx(cid):
    orders = sorted((o for o in ORDER_LIST if o["customer_id"] == cid), key=lambda o: o["ordered_at"], reverse=True)
    return orders, CUSTOMERS.get(cid)


def build_sets():
    """[(set 이름, 문장, gold FAQ 또는 None, 맥락(orders, customer))] — gold 가 있으면 양성"""
    eligible = {f["faq_id"] for f in faq_cache.eligible_faqs()[0]}
    gen = json.loads(GEN_PATH.read_text(encoding="utf-8"))["items"] if GEN_PATH.exists() else {}
    none = ((), None)
    rows = []
    for line in DEVB_PATH.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if "+" in r["source"]:
            rows.append(("음성·dev B 복합", r["query"], None, none))
        elif r["source"].startswith("CS-"):
            gold = DEVB_GENERAL.get(r["id"])
            rows.append(("양성·dev B" if gold else "음성·dev B 개인 상담", r["query"], gold, none))
        elif r["source"] in eligible:
            rows.append(("양성·dev B", r["query"], r["source"], none))
        else:
            rows.append(("음성·제외 FAQ 바꿔 말하기", r["query"], None, none))
    def labeled(kind, text, label):
        if label == "drop":
            return
        gold = label if label and all(g in eligible for g in label.split("|")) else None
        rows.append((f"양성·LLM {kind}(재라벨)" if gold else f"음성·LLM {kind}", text, gold, none))

    for fid, it in gen.items():
        for p in it["paraphrases"]:
            rows.append(("양성·LLM 바꿔 쓰기" if fid in eligible else "음성·제외 FAQ 바꿔 말하기", p, fid if fid in eligible else None, none))
        labeled("개인화 변형", it["personal"], PERSONAL_RELABEL.get(fid))
        labeled("근접 오답", it["near_miss"], NEAR_RELABEL.get(fid))
    rows += [("음성·직접 쓴 근접 오답", q, None, none) for q in NEAR_MISS_HAND]
    for c in load_json("knowledge/consultation_history.json"):
        first = next((m["text"] for m in c["messages"] if m["role"] == "customer"), None)
        if first in HISTORY_GENERAL:
            rows.append(("양성·과거 상담 일반 질문", first, HISTORY_GENERAL[first], customer_ctx(c["customer_id"])))
        elif first:
            rows.append(("음성·과거 상담 발화", first, None, customer_ctx(c["customer_id"])))
    return rows


# ================================================================ embed — 모델별 임베딩 캐시 + 지연
def emb_path(model):
    return OUT / f"faq_cache_emb_{model}.npz"


def all_texts():
    texts = [f["question"] for f in faq_cache.FAQS] + [r[1] for r in build_sets()] + [c["query"] for c in load_eval()]
    return list(dict.fromkeys(texts))


def cmd_embed(models):
    t_import = time.perf_counter()
    from sentence_transformers import SentenceTransformer  # noqa: F401 (import 시간 측정)
    import_sec = time.perf_counter() - t_import
    texts = all_texts()
    report = {"import_sec": import_sec, "models": {}}
    for m in models:
        model_id, prefix = faq_cache.MODELS[m]
        snap = pathlib.Path.home() / ".cache" / "huggingface" / "hub" / ("models--" + model_id.replace("/", "--"))
        if not snap.exists():
            print(f"{m}: 로컬 캐시에 없음 — 건너뜀")
            continue
        t0 = time.perf_counter()
        enc = faq_cache.sentence_encoder(m)
        load_sec = time.perf_counter() - t0
        t0 = time.perf_counter()
        vecs = enc(texts)
        batch_sec = time.perf_counter() - t0
        np.savez_compressed(emb_path(m), texts=np.array(texts, dtype=object), vecs=vecs)
        lat = []
        for q in ["무료배송 기준이 얼마예요?", "반품 기간 알려주세요", "적립금 유효기간 있어요?"] * 7:
            t0 = time.perf_counter()
            enc([q])
            lat.append((time.perf_counter() - t0) * 1000)
        report["models"][m] = {"load_sec": load_sec, "texts": len(texts), "batch_sec": batch_sec,
                               "query_ms_median": statistics.median(lat), "query_ms_p95": sorted(lat)[int(0.95 * (len(lat) - 1))]}
        print(f"{m}: 로딩 {load_sec:.1f}s · 문장 {len(texts)}개 {batch_sec:.1f}s · 질의 1건 중앙값 {statistics.median(lat):.0f}ms")
    prev = json.loads(RESULT_PATH.read_text(encoding="utf-8")) if RESULT_PATH.exists() else {}
    prev["embed"] = {**prev.get("embed", {}), "import_sec": import_sec,
                     "models": {**prev.get("embed", {}).get("models", {}), **report["models"]}}
    jdump(prev, RESULT_PATH)
    print(f"sentence_transformers import {import_sec:.1f}s (프로세스당 1회)")


def load_vecs(model):
    z = np.load(emb_path(model), allow_pickle=True)
    return dict(zip(z["texts"].tolist(), z["vecs"]))


# ================================================================ eval — 임계값 표
class Scorer:
    """저장된 임베딩으로 FaqCache 와 같은 판정을 재현 (모델을 다시 띄우지 않음)"""

    def __init__(self, model):
        self.vec = load_vecs(model)
        self.cache = faq_cache.FaqCache(model, encoder=lambda texts: np.stack([self.vec[t] for t in texts]))
        self.cache.warmup()

    def top(self, text):
        return self.cache.ranked(text, k=5)


def candidate(scorer, text, use_slots=True):
    """FaqCache.lookup 과 같은 후보 선택: 상위 5개 중 슬롯이 맞는 것 → (1위 FAQ id, 1위 유사도, 다른 답변 FAQ 와의 차이)"""
    ranked = scorer.top(text)
    top = [(f, s) for f, s in ranked if not faq_cache.slot_mismatch(text, f)] if use_slots else ranked
    if not top:
        return ranked[0][0]["faq_id"], -1.0, 9.9   # 슬롯 불일치 → 적중 불가
    (best, s1) = top[0]
    other = next(((f, s) for f, s in top[1:] if f["answer"] != best["answer"]), None)
    return best["faq_id"], s1, (s1 - other[1]) if other else 9.9


def table(scorer, rows, margin, use_rules=True, use_slots=True):
    """임계값별 지표. 유사도는 한 번만 계산해 두고 임계값만 바꿔 셈. use_rules/use_slots=False 는 방어층 기여 확인용"""
    pre = []
    for name, text, gold, ctx in rows:
        skip = faq_cache.skip_reason(text, None, *ctx) if use_rules else None
        pre.append((name, text, gold, skip, *candidate(scorer, text, use_slots)))
    out = []
    for tau in THRESHOLDS:
        hit = lambda p: p[3] is None and p[5] >= tau and p[6] >= margin
        pos = [p for p in pre if p[2]]
        neg = [p for p in pre if not p[2]]
        out.append({"tau": tau,
                    "pos_n": len(pos), "pos_hit": sum(hit(p) and p[4] in p[2].split("|") for p in pos),
                    "pos_wrong": sum(hit(p) and p[4] not in p[2].split("|") for p in pos),
                    "neg_n": len(neg), "neg_false": sum(hit(p) for p in neg),
                    "neg_false_by_set": {s: sum(hit(p) for p in neg if p[0] == s) for s in sorted({p[0] for p in neg})},
                    "examples": [(p[0], p[1], p[4], round(p[5], 3)) for p in neg if hit(p)][:6]
                    + [("양성 오답", p[1], f"{p[4]}≠{p[2]}", round(p[5], 3)) for p in pos if hit(p) and p[4] not in p[2].split("|")][:4]})
    return out, pre


def safe_tau(tab):
    """오답 적중 0 · 오적중 0 을 지키는 가장 낮은 임계값 (그 위로 계속 0 인 구간의 시작)"""
    ok = [r["tau"] for r in tab if r["pos_wrong"] == 0 and r["neg_false"] == 0]
    for t in ok:
        if all(r["pos_wrong"] == 0 and r["neg_false"] == 0 for r in tab if r["tau"] >= t):
            return t
    return None


def public_check(scorer, tau, margin):
    """공개셋 30문항 오프라인 판정 (측정만): 캐시가 답할 문항과, 그 FAQ 답변이 must_include 를 담는지"""
    out = []
    for c in load_eval():
        cid = c["session"]["customer_id"]
        orders, customer = customer_ctx(cid)
        skip = faq_cache.skip_reason(c["query"], c.get("conversation_history"), orders, customer)
        fid, s1, gap = candidate(scorer, c["query"])
        hit = skip is None and s1 >= tau and gap >= margin
        exp = c["expected"]
        row = {"id": c["id"], "query": c["query"], "skip": skip, "top": fid, "sim": round(s1, 3), "hit": hit}
        if hit:
            ans = next(f for f in faq_cache.FAQS if f["faq_id"] == fid)["answer"]
            row |= {"missing": [s for s in exp["must_include"] if s not in ans],
                    "violations": [s for s in exp["must_not_include"] if s in ans],
                    "action_ok": exp["action"] == "answer" and not exp["escalation_code"]}
            row["would_pass"] = not row["missing"] and not row["violations"] and row["action_ok"]
        out.append(row)
    return out


def cmd_eval(models):
    rows = build_sets()
    result = json.loads(RESULT_PATH.read_text(encoding="utf-8")) if RESULT_PATH.exists() else {}
    eligible, excluded = faq_cache.eligible_faqs()
    result["faq"] = {"eligible": len(eligible), "excluded": excluded}
    result["sets"] = {s: sum(r[0] == s for r in rows) for s in sorted({r[0] for r in rows})}
    print(f"캐시 대상 FAQ {len(eligible)}개 · 제외 {len(excluded)}개")
    for fid, q, why in excluded:
        print(f"  제외 {fid} {q} — {why}")
    print("데이터:", result["sets"])
    result["models"] = {}
    for m in models:
        if not emb_path(m).exists():
            continue
        sc = Scorer(m)
        per = {}
        for margin in MARGINS:
            tab, pre = table(sc, rows, margin)
            tab_raw, _ = table(sc, rows, margin, use_rules=False)
            tab_noslot, _ = table(sc, rows, margin, use_slots=False)
            tau = safe_tau(tab)
            per[str(margin)] = {"safe_tau": tau, "safe_tau_without_rules": safe_tau(tab_raw),
                                "safe_tau_without_slots": safe_tau(tab_noslot),
                                "hits_without_slots": next((r["pos_hit"] for r in tab_noslot if r["tau"] == safe_tau(tab_noslot)), None),
                                "at_safe": next((r for r in tab if r["tau"] == tau), None),
                                "table": [{k: r[k] for k in ("tau", "pos_hit", "pos_wrong", "neg_false")} for r in tab],
                                "table_without_rules": [{k: r[k] for k in ("tau", "pos_hit", "pos_wrong", "neg_false", "neg_false_by_set")}
                                                        for r in tab_raw]}
            # 2분할 교차 확인: 반으로 나눠 한쪽에서 고른 임계값이 다른 쪽에서도 오적중 0 인가
            rnd = random.Random(7)
            idx = list(range(len(rows)))
            rnd.shuffle(idx)
            a, b = [rows[i] for i in idx[::2]], [rows[i] for i in idx[1::2]]
            ta, tb = safe_tau(table(sc, a, margin)[0]), safe_tau(table(sc, b, margin)[0])
            cross = {}
            for name, t, other in (("A→B", ta, b), ("B→A", tb, a)):
                r = next((x for x in table(sc, other, margin)[0] if x["tau"] == t), None) if t else None
                cross[name] = {"tau": t, "other_neg_false": r and r["neg_false"], "other_pos_wrong": r and r["pos_wrong"],
                               "other_hit_rate": r and round(r["pos_hit"] / max(1, r["pos_n"]), 3)}
            per[str(margin)]["cross"] = cross
            at = per[str(margin)]["at_safe"]
            print(f"\n[{m} · margin {margin}] 안전 임계값 {tau} (규칙 없이 {per[str(margin)]['safe_tau_without_rules']}) · "
                  f"적중 {at and at['pos_hit']}/{at and at['pos_n']} · 교차 {cross}")
        result["models"][m] = per
    jdump(result, RESULT_PATH)
    print(f"\n저장: {RESULT_PATH.relative_to(ROOT)}")


def cmd_report(model, tau, margin):
    """선택한 (모델, 임계값, 차이)로 임계값 주변 표·공개셋 판정 출력"""
    rows = build_sets()
    sc = Scorer(model)
    tab, pre = table(sc, rows, margin)
    tab_raw, _ = table(sc, rows, margin, use_rules=False)
    print(f"| 임계값 | 양성 적중 | 양성 오답 | 오적중(규칙+임계값) | 오적중(임계값만) |")
    for r, q in zip(tab, tab_raw):
        if r["tau"] in (0.70, 0.75, 0.80, 0.82, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94, 0.96) or r["tau"] == tau:
            print(f"| {r['tau']:.2f} | {r['pos_hit']}/{r['pos_n']} ({r['pos_hit'] / r['pos_n']:.0%}) | {r['pos_wrong']} | "
                  f"{r['neg_false']}/{r['neg_n']} | {q['neg_false']}/{q['neg_n']} |")
    at = next(r for r in tab if r["tau"] == tau)
    print("\n선택값에서 세트별 오적중:", at["neg_false_by_set"])
    for e in at["examples"]:
        print("  예:", e)
    skips = {}
    for p in pre:
        if p[3] and not p[2]:
            skips[p[3][0]] = skips.get(p[3][0], 0) + 1
    print("음성에서 규칙이 막은 수:", skips)
    pos_skips = [(p[1], p[3]) for p in pre if p[2] and p[3]]
    print(f"양성인데 규칙이 막은 수: {len(pos_skips)}", pos_skips[:8])
    misses = [(p[1], p[2], p[4], round(p[5], 3)) for p in pre if p[2] and not p[3] and p[5] < tau]
    print(f"양성 유사도 미달 {len(misses)}건 예:", misses[:8])
    pub = public_check(sc, tau, margin)
    hits = [r for r in pub if r["hit"]]
    print(f"\n공개셋 30문항: 캐시 적중 {len(hits)}문항")
    for r in pub:
        print(f'  {r["id"]} {"적중" if r["hit"] else "-"} {r["top"]} {r["sim"]} skip={r["skip"]} '
              + (f'pass={r["would_pass"]} missing={r["missing"]}' if r["hit"] else ""))
    result = json.loads(RESULT_PATH.read_text(encoding="utf-8"))
    result["chosen"] = {"model": model, "tau": tau, "margin": margin, "public": pub,
                        "near_table": [{k: r[k] for k in ("tau", "pos_hit", "pos_n", "pos_wrong", "neg_false", "neg_n")} for r in tab]}
    jdump(result, RESULT_PATH)


def main():
    ap = argparse.ArgumentParser(description="v18 FAQ 빠른 경로 임계값 실험")
    ap.add_argument("cmd", choices=["gen", "embed", "eval", "report"])
    ap.add_argument("--models", nargs="*", default=list(faq_cache.MODELS))
    ap.add_argument("--model", default=faq_cache.MODEL)
    ap.add_argument("--tau", type=float, default=faq_cache.THRESHOLD)
    ap.add_argument("--margin", type=float, default=faq_cache.MARGIN)
    args = ap.parse_args()
    if args.cmd == "gen":
        cmd_gen()
    elif args.cmd == "embed":
        cmd_embed(args.models)
    elif args.cmd == "eval":
        cmd_eval(args.models)
    else:
        cmd_report(args.model, args.tau, args.margin)


if __name__ == "__main__":
    main()
