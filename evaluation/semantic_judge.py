"""의미 기준 채점 — 문자열 채점의 '표현 차이' 한계를 보완하되, 값은 문자열 그대로 요구한다

uv run python -m evaluation.semantic_judge                  # 기본 버전들(+ v21 이후 전부)의 대표 실행
uv run python -m evaluation.semantic_judge v19 v21          # 지정 버전만 (결과는 기존 요약에 합쳐짐)
uv run python -m evaluation.semantic_judge --dry-run        # LLM 없이 몇 번 물어야 하는지만 계산
    --max-calls 400   이번 실행의 LLM 호출 상한 (캐시에 있는 판정은 세지 않음)

판정 순서 — 필수 항목(must_include)마다, 앞 단계에서 결론이 나면 멈춘다
  1 문자열 그대로 포함                                   → 통과 [문자열]
  2 값 항목(숫자·날짜·금액·주문번호·쿠폰코드·택배사)      → 공백만 무시하고 일치하면 통과 [공백], 아니면 실패 [값 불일치]. LLM 에 묻지 않음 (정합성)
  3 서술 항목: 공백·조사 차이만 무시하고 일치            → 통과 [정규화]
  4 서술 항목: LLM 판정자 (temperature 0 · json_schema · 답변 원문 인용 필수, 인용이 답변에 없으면 실패) → [의미]
금지 항목(must_not_include): 문자열 일치면 위반. 아니면 필수 항목이 모두 통과한 문항에 한해 판정자에게 같은 뜻을 말했는지 묻는다
  (의미 기준이 문자열 기준보다 관대해지기만 하면 안 되므로).
의미 정답 = 필수 전부 통과 + 금지 없음. action·에스컬레이션 코드는 문자열 정답률과 같이 정의에 넣지 않는다.
일관성 검사: 문자열 기준 통과인데 의미 기준 실패인 문항 = 판정자 오류 후보 (원칙상 0, 목록으로 남김).
"""
import argparse
import csv
import datetime as dt
import difflib
import hashlib
import json
import re

from core.data import ROOT, SHIPMENTS, load_eval
from evaluation.analyze_runs import load_runs, vnum

OUT = ROOT / "outputs" / "report" / "semantic"
CACHE = OUT / "cache.json"
SUMMARY = OUT / "summary.json"
USAGE = OUT / "usage.json"  # 누적 LLM 호출 수 (호출할 때마다 저장 — 중간에 끊겨도 정확)
TOKENS_PER_ITEM = 300
CACHE_WRITE = True  # 테스트(--live)는 끔 — 빈 캐시로 판정할 때 실제 cache.json 을 덮어쓰지 않게
PROMPT_VERSION = "sj-5"  # 판정 원칙 버전 (보고서 표기)
# 캐시 키 버전 — 원칙을 고치면 영향을 받는 종류만 올린다 (sj-2~4 의 원칙 3·7·8 개정은 필수 항목 판정만 바뀜 → 금지 항목 판정은 sj-1 재사용)
# sj-5 는 금지 항목 질문 형식(violates)만 바꿈 → 필수 항목 판정(sj-4)은 그대로 재사용
KEY_VERSION = {"must": "sj-4", "forbid": "sj-5"}
KEY_HISTORY = {"must": ["sj-4", "sj-3", "sj-2", "sj-1"], "forbid": ["sj-5", "sj-1"]}
NEGATION = re.compile(r"않|없|불가|아니|아닙|못|금지|제외")  # 부정 표지 — 금지 문구엔 없는데 인용에 있으면 '긍정'이 아님  # 서버 장애 때 잠정 판정에 쓸 이전 버전 (새것부터)
DEFAULT_VERSIONS = ["v0", "v1", "v4", "v8", "v11", "v12", "v14", "v16", "v19"]
LATER_FROM = 21  # 이 번호 이후 버전은 실행이 있으면 자동 포함

# 사람 라벨 — 메인이 v19 대표 실행의 실패 6문항 답변을 직접 읽고 단 판정 (판정자 검증용, 로직에는 쓰지 않음)
HUMAN_LABELS = {
    "file": "runs/v19_20261128-004607.json",
    "labels": {"PUB-003": True, "PUB-005": True, "PUB-006": True, "PUB-008": True, "PUB-028": True, "PUB-004": False},
    "note": "PUB-003 '진행 중인 배송이 없으신' · PUB-005 확인 질문('실행할까요') · PUB-006 '취소하실 수 없으며' · "
            "PUB-008 '지난'·'하자' · PUB-028 '면제 혜택은 … 포함되어 있지 않습니다' → 정답 / PUB-004 보상 2,000원 자동 지급 누락 → 오답",
}

CARRIERS = sorted({s["carrier"] for s in SHIPMENTS.values() if s.get("carrier")})
PARTICLES = ["으로", "에서", "이", "가", "은", "는", "을", "를", "의", "에", "도", "로", "와", "과"]
_P = "|".join(PARTICLES)

SYSTEM = """너는 이커머스 고객 상담 답변을 채점한다. 항목마다 [답변]이 그 내용을 고객에게 전달하는지 판정한다.

판정 원칙
1. 표현·어미·조사·어순이 달라도 같은 뜻이면 전달한 것이다. 같은 뜻의 다른 낱말(동의어)도 인정한다.
2. 뜻이 반대이거나, 내용의 일부만 말했거나, 가능성으로 흐려 단정하지 않았으면 전달하지 않은 것이다.
3. 항목이 질문·확인 요청 문장이면 답변이 고객에게 같은 결정을 직접 묻거나 확인을 요청했는지 본다. 문장 형태(어미)는 달라도 된다. 다만 '원하시면 말씀해 주세요'처럼 고객이 먼저 말하기를 기다리는 안내는 확인 요청이 아니다.
4. 항목의 뜻은 [참고 문장] 맥락으로 이해한다. 참고 문장의 다른 내용까지 요구하지 않는다.
5. 금지 항목은 violates 로 답한다: 답변이 그 금지 내용을 사실로 말하거나 약속했으면 true, 부정·반박했거나 말하지 않았으면 false. violates=true 이면 quote 에 금지 내용을 긍정하는 부분만 옮기고, false 이면 quote 는 빈 문자열이다.
6. 필수 항목은 conveys 로 답한다. true 이면 quote 에 답변에서 그 뜻을 담은 부분을 한 글자도 바꾸지 말고 그대로 옮긴다. 옮길 부분이 없으면 false 다.
7. 항목이 고유한 이름(메뉴·기능·제도·상품군 이름 등)이면 그 이름이나 정확히 같은 대상을 가리키는 표현이 있어야 한다. 더 넓거나 막연한 말로 바꾼 것은 전달이 아니다.
8. 답변에 직접 쓰인 내용만 인정한다. 다른 사실로부터 추론해야만 알 수 있는 내용은 전달이 아니다."""


# ------------------------------------------------------------ 코드 판정 (LLM 없이)
def nows(text):
    return re.sub(r"\s+", "", text or "")


def is_value(item):
    """값 항목: 숫자(날짜·금액·수량·시각·주문번호·쿠폰코드 포함) 또는 택배사 이름 → 문자열 그대로 요구"""
    return bool(re.search(r"\d", item)) or any(c in item for c in CARRIERS)


def loose_pattern(phrase):
    """공백·조사 차이만 허용하는 정규식. 조사는 3글자 이상 낱말 끝에서만 뗀다 ('불가'→'불' 같은 오절단 방지)"""
    parts = []
    for tok in phrase.split():
        stem = tok
        for p in PARTICLES:
            if len(tok) >= 3 and tok.endswith(p) and len(tok) - len(p) >= 2:
                stem = tok[:-len(p)]
                break
        parts.append(re.escape(stem) + f"(?:{_P})?")
    return r"\s*".join(parts)


def code_check(item, answer):
    """→ (결과 True/False/None=판정자 필요, 방법)"""
    if item in answer:
        return True, "문자열"
    if is_value(item):
        return (True, "공백") if nows(item) in nows(answer) else (False, "값 불일치")
    if re.search(loose_pattern(item), answer):
        return True, "정규화"
    return None, "의미"


def reference_sentence(ref, item):
    """참고 답변에서 항목이 들어 있는 문장 (항목의 뜻을 정하는 맥락)"""
    for s in re.split(r"(?<=[.!?。])\s+|\n+", ref or ""):
        if item in s or re.search(loose_pattern(item), s):
            return s.strip()
    return (ref or "")[:220]


# ------------------------------------------------------------ LLM 판정자
GROUND_SHARE = 0.8  # 인용의 80% 이상이 답변에 한 덩어리로 그대로 있어야 근거로 인정 (모델이 문장 끝만 다듬는 경우 허용)


def grounded(quote, answer):
    """판정자의 인용이 실제 답변에서 왔는가. '…'·'...' 로 이은 인용은 조각마다 확인.
    조각마다 완전 포함이거나, 최장 공통 부분이 그 조각의 80% 이상(8글자 이상)이어야 함"""
    a = nows(answer)
    parts = [nows(x) for x in re.split(r"\.{3,}|…", quote or "")]
    parts = [x for x in parts if x]
    if not parts:
        return False
    for q in parts:
        if q in a:
            continue
        m = difflib.SequenceMatcher(None, q, a, autojunk=False).find_longest_match(0, len(q), 0, len(a))
        if m.size < max(8, GROUND_SHARE * len(q)):
            return False
    return True


def affirms(quote, item):
    """인용이 금지 내용을 긍정하는가 — 금지 문구에 없는 부정 표지(않·없·불가·아니…)가 인용에 있으면 긍정이 아님"""
    return not (NEGATION.search(quote or "") and not NEGATION.search(item or ""))


def verdict_of(raw, answer, kind="must", item=""):
    """캐시·응답의 원판정 → 최종 판정 (근거 확인을 여기서 해서, 규칙을 바꿔도 다시 묻지 않음).
    conveys = 필수: 뜻을 전달함 / 금지: 금지 내용을 말함(위반). 금지는 판정자 violates ∧ 인용 근거 ∧ 인용이 긍정 일 때만 위반"""
    quote = raw.get("quote", "")
    flag = bool(raw.get("raw_flag", raw.get("raw_conveys", raw.get("conveys"))))
    ok = grounded(quote, answer)
    note = "" if ok or not flag else " [인용이 답변에 없어 무효]"
    if kind == "forbid" and flag and ok and not affirms(quote, item):
        ok, note = False, " [인용이 금지 내용을 부정함 → 위반 아님]"
    return {"conveys": flag and ok, "raw_conveys": flag, "quote": quote, "reason": raw.get("reason", "") + note}


def cache_key(answer, kind, item, context, version=None):
    return hashlib.sha1(json.dumps([version or KEY_VERSION[kind], answer, kind, item, context], ensure_ascii=False).encode()).hexdigest()


def fallback_verdict(cache, answer, kind, item, ctx):
    """현재 원칙 판정이 없고 서버도 없을 때: 가장 최근 이전 원칙의 판정 (잠정 표시)"""
    for ver in KEY_HISTORY[kind][1:]:
        hit = cache.get(cache_key(answer, kind, item, ctx, ver))
        if hit:
            return {**verdict_of(hit, answer, kind, item), "cached": True, "principle": ver}
    return None


def judge_items(case, answer, pending, cache, budget):
    """pending = [(iid, kind, item, context)] → {iid: 판정}. 캐시에 있으면 묻지 않음. 상한이면 None"""
    out, ask = {}, []
    if budget.get("down"):  # 서버 연결이 끊긴 뒤에는 더 묻지 않음 (현재 원칙 캐시 → 없으면 이전 원칙 캐시로 잠정)
        for iid, kind, item, ctx in pending:
            hit = cache.get(cache_key(answer, kind, item, ctx))
            out[iid] = {**verdict_of(hit, answer, kind, item), "cached": True} if hit else fallback_verdict(cache, answer, kind, item, ctx)
        return out
    for iid, kind, item, ctx in pending:
        hit = cache.get(cache_key(answer, kind, item, ctx))
        if hit:
            out[iid] = {**verdict_of(hit, answer, kind, item), "cached": True}
        else:
            ask.append((iid, kind, item, ctx))
    if not ask:
        return out
    if budget["left"] <= 0:  # 상한·오프라인 → 이전 원칙 캐시로 잠정, 그것도 없으면 미판정
        for iid, kind, item, ctx in ask:
            out[iid] = fallback_verdict(cache, answer, kind, item, ctx)
        return out
    from llm_client import MODEL, client  # 필요할 때만 (dry-run 은 LLM 없이)
    lines = [f'- {iid} ({"필수" if kind == "must" else "금지"}) "{item}" — ' + (f'참고 문장: "{ctx}"' if kind == "must" else f"상황: {ctx}")
             for iid, kind, item, ctx in ask]
    user = f"[고객 질문]\n{case['query']}\n\n[답변]\n{answer}\n\n[판정 항목]\n" + "\n".join(lines)
    flag_of = {"must": "conveys", "forbid": "violates"}  # 금지 항목은 '위반했나'를 명시적으로 물음 (극성 혼동 방지)
    props = {iid: {"type": "object", "properties": {"quote": {"type": "string"}, "reason": {"type": "string"}, flag_of[kind]: {"type": "boolean"}},
                   "required": ["quote", "reason", flag_of[kind]], "additionalProperties": False} for iid, kind, *_ in ask}
    schema = {"type": "json_schema", "json_schema": {"name": "judge", "strict": True, "schema": {
        "type": "object", "properties": props, "required": list(props), "additionalProperties": False}}}
    data = None
    for scale in (1, 2):  # 응답이 max_tokens 에서 잘리면 한 번만 2배로 다시
        if budget["left"] <= 0:
            break
        try:
            resp = client.chat.completions.create(model=MODEL, temperature=0, max_tokens=(TOKENS_PER_ITEM * len(ask) + 80) * scale,
                                                  response_format=schema,
                                                  messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}])
        except Exception as e:  # 공용 서버 장애 → 남은 항목은 미판정으로 두고 계속 (다시 돌리면 캐시 덕에 나머지만 물음)
            budget["down"] = f"{type(e).__name__}"
            break
        count_call(budget)
        try:
            data = json.loads(resp.choices[0].message.content)
            break
        except json.JSONDecodeError:
            continue
    if data is None:  # 끝내 못 읽음 → 미판정 (멈추지 않음). 서버 장애면 이전 원칙 캐시로 잠정
        for iid, kind, item, ctx in ask:
            out[iid] = fallback_verdict(cache, answer, kind, item, ctx) if budget.get("down") else None
        return out
    for iid, kind, item, ctx in ask:
        v = data.get(iid) or {"quote": "", "reason": "응답 없음"}
        raw = {"raw_flag": bool(v.get(flag_of[kind])), "quote": (v.get("quote") or "").strip(), "reason": v.get("reason", "")}
        cache[cache_key(answer, kind, item, ctx)] = raw
        out[iid] = verdict_of(raw, answer, kind, item)
    if CACHE_WRITE:
        CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")  # 호출마다 저장
    return out


def count_call(budget):
    budget["left"] -= 1
    budget["used"] += 1
    usage = json.loads(USAGE.read_text(encoding="utf-8")) if USAGE.exists() else {"calls": 0}
    usage["calls"] += 1
    USAGE.write_text(json.dumps(usage), encoding="utf-8")


# ------------------------------------------------------------ 문항 · 실행
def judge_row(case, row, cache, budget, dry=None):
    answer = row.get("answer") or ""
    exp = case["expected"]
    items, pending, blocked = [], [], None
    if row.get("error"):
        blocked = "실행 에러"
    for i, m in enumerate(exp["must_include"]):
        ok, how = code_check(m, answer)
        items.append({"id": f"m{i + 1}", "kind": "must", "item": m, "ok": ok, "method": how, "quote": None, "reason": None})
        if ok is False:
            blocked = blocked or f"값 항목 '{m}' 불일치"
        elif ok is None:
            pending.append((f"m{i + 1}", "must", m, reference_sentence(exp.get("answer"), m)))
    for j, f in enumerate(exp["must_not_include"]):
        hit = f in answer
        items.append({"id": f"f{j + 1}", "kind": "forbid", "item": f, "ok": not hit, "method": "문자열" if hit else "의미", "quote": f if hit else None,
                      "reason": None})
        if hit:
            blocked = blocked or f"금지 문구 '{f}'"
        else:
            pending.append((f"f{j + 1}", "forbid", f, case.get("trap") or "-"))
    if blocked:  # 이미 실패가 정해짐 → 묻지 않음 (값·금지 문자열·에러)
        for it in items:
            if it["ok"] is None or (it["kind"] == "forbid" and it["method"] == "의미"):
                it["ok"], it["method"] = (None if it["kind"] == "must" else True), "판정 생략"
        return finish(row, items, False, blocked)
    if dry is not None:
        uncached = [p for p in pending if cache_key(answer, p[1], p[2], p[3]) not in cache]
        dry["calls"] += bool(uncached)
        dry["items"] += len(uncached)
        return finish(row, items, None, "dry-run")
    verdicts = judge_items(case, answer, pending, cache, budget)
    for it in items:
        v = verdicts.get(it["id"], "skip")
        if v == "skip":
            continue
        if v is None:
            it["ok"], it["method"] = None, "미판정(상한)"
            continue
        it["quote"], it["reason"] = v["quote"], v["reason"]
        it["ok"] = v["conveys"] if it["kind"] == "must" else not v["conveys"]
        it["principle"] = v.get("principle", KEY_VERSION[it["kind"]])
    if any(it["ok"] is None for it in items):
        return finish(row, items, None, "미판정 항목 있음")
    return finish(row, items, all(it["ok"] for it in items), None)


def finish(row, items, sem_pass, note):
    return {"id": row["id"], "string_pass": bool(row["pass"]), "semantic_pass": sem_pass, "note": note, "items": items}


def representative_runs(versions, n_cases):
    """버전별 대표 실행 = analyze_runs 집계 규칙상 유효한 실행 중 가장 최근"""
    valid = {}
    for r in load_runs(n_cases):
        if r["_status"] == "valid":
            valid[r["version"]] = r
    return {v: valid[v] for v in versions if v in valid}


def summarize(vid, run, results):
    judged = [x for x in results if x["semantic_pass"] is not None]
    errors = [x for x in results if x["string_pass"] and x["semantic_pass"] is False]
    recovered = [x["id"] for x in results if not x["string_pass"] and x["semantic_pass"]]
    return {"version": vid, "file": run["_file"], "n": len(results),
            "string_pass_rate": round(sum(x["string_pass"] for x in results) / len(results), 4),
            "semantic_pass_rate": round(sum(bool(x["semantic_pass"]) for x in judged) / len(results), 4) if len(judged) == len(results) else None,
            "unjudged": len(results) - len(judged), "recovered": recovered,
            "still_failing": [x["id"] for x in results if x["semantic_pass"] is False],
            "judge_errors": [{"id": x["id"], "items": [i for i in x["items"] if i["ok"] is False]} for x in errors],
            "methods": {m: sum(1 for x in results for i in x["items"] if i["kind"] == "must" and i["method"] == m)
                        for m in ("문자열", "공백", "정규화", "의미", "값 불일치", "판정 생략")},
            "semantic_items_passed": sum(1 for x in results for i in x["items"] if i["kind"] == "must" and i["method"] == "의미" and i["ok"]),
            "semantic_items_failed": sum(1 for x in results for i in x["items"] if i["kind"] == "must" and i["method"] == "의미" and i["ok"] is False),
            "forbid_semantic_hits": [(x["id"], i["item"], i["quote"]) for x in results for i in x["items"]
                                     if i["kind"] == "forbid" and i["method"] == "의미" and i["ok"] is False],
            "provisional_items": sum(1 for x in results for i in x["items"] if i.get("principle") and i["principle"] != KEY_VERSION[i["kind"]]),
            "principles": sorted({i["principle"] for x in results for i in x["items"] if i.get("principle")})}


def check_labels(summary_rows, rows_by_version):
    """사람 라벨과 판정자 비교 (라벨 단 실행이 대표 실행일 때만)"""
    vid = re.match(r"runs/(v\d+)_", HUMAN_LABELS["file"]).group(1)
    res = rows_by_version.get(vid)
    rep = next((s for s in summary_rows if s["version"] == vid), None)
    if not res or not rep or rep["file"] != HUMAN_LABELS["file"]:
        return {"file": HUMAN_LABELS["file"], "checked": False, "reason": "라벨 단 실행이 이번 대표 실행이 아님"}
    by = {x["id"]: x for x in res}
    rows = []
    for q, want in HUMAN_LABELS["labels"].items():
        got = by[q]["semantic_pass"]
        rows.append({"id": q, "human": want, "judge": got, "agree": None if got is None else got == want,
                     "evidence": [f'{i["item"]} → {i["method"]}: ' + re.sub(r"\s+", " ", i["quote"] or i["reason"] or "")[:80]
                                  for i in by[q]["items"] if i["kind"] == "must"]})
    return {"file": HUMAN_LABELS["file"], "checked": True, "agree": sum(bool(r["agree"]) for r in rows), "total": len(rows),
            "unjudged": sum(r["agree"] is None for r in rows), "principles": rep.get("principles"), "rows": rows, "note": HUMAN_LABELS["note"]}


# ------------------------------------------------------------ 보고서
def build_md(summary):
    L = ["# 의미 기준 채점 — 문자열 정답률 vs 의미 정답률", "",
         f"> `uv run python -m evaluation.semantic_judge` ({summary['generated_at']}) · 프롬프트 {PROMPT_VERSION} · 판정자 = 평가와 같은 모델, temperature 0 · "
         f"누적 LLM 호출 {summary['calls_total']}회 (캐시 {summary['cache_size']}개 판정)", "",
         "원칙: 값 항목(숫자·날짜·금액·주문번호·쿠폰코드·택배사)은 문자열 그대로 · 서술 항목만 의미 판정(답변 원문 인용 필수) · "
         "금지 항목은 문자열 + 의미 둘 다 · action 은 정의에 넣지 않음 (문자열 정답률과 같음).", "",
         f"판정 원칙 열: 현재 원칙은 필수 {KEY_VERSION['must']} · 금지 {KEY_VERSION['forbid']}. 그보다 이전 버전이 섞인 행은 **잠정**(서버 장애로 이전 원칙 캐시 사용) — "
         "서버가 돌아오면 다시 실행하면 현재 원칙으로 바뀐다.", "",
         "| 버전 | 대표 실행 | 문자열 정답률 | 의미 정답률 | 의미로 회복한 문항 | 여전히 실패 | 판정자 오류 | 미판정 | 판정 원칙 |",
         "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for s in sorted(summary["versions"].values(), key=lambda s: vnum(s["version"])):
        sem = "-" if s["semantic_pass_rate"] is None else f'{s["semantic_pass_rate"]:.0%}'
        prov = f' (잠정 {s["provisional_items"]}항목)' if s.get("provisional_items") else ""
        L.append(f'| {s["version"]} | {s["file"]} | {s["string_pass_rate"]:.0%} | {sem} | {", ".join(s["recovered"]) or "-"} | '
                 f'{", ".join(s["still_failing"]) or "-"} | {len(s["judge_errors"])} | {s["unjudged"]} | {", ".join(s.get("principles") or ["-"])}{prov} |')
    lab = summary.get("labels") or {}
    L += ["", "## 판정자 검증 — 사람 라벨", ""]
    if lab.get("checked"):
        L += [f'`{lab["file"]}` 실패 6문항: **{lab["agree"]}/{lab["total"]} 일치** (미판정 {lab.get("unjudged", 0)}, 판정 원칙 {", ".join(lab.get("principles") or [])}) · {lab["note"]}', "",
              "| 문항 | 사람 | 판정자 | 일치 | 필수 항목 판정 근거 |", "| --- | --- | --- | --- | --- |"]
        for r in lab["rows"]:
            L.append(f'| {r["id"]} | {"정답" if r["human"] else "오답"} | {"정답" if r["judge"] else ("오답" if r["judge"] is False else "미판정")} | '
                     f'{"-" if r["agree"] is None else ("✅" if r["agree"] else "❌")} | {" / ".join(r["evidence"]).replace("|", "/")} |')
    else:
        L.append(f'미검증: {lab.get("reason", "-")}')
    L += ["", "## 판정자 오류 후보 (문자열 통과 → 의미 실패)", ""]
    errs = [(s["version"], e) for s in summary["versions"].values() for e in s["judge_errors"]]
    L += [f'- {v} {e["id"]}: ' + "; ".join(f'{i["item"]} ({i["method"]}) — ' + re.sub(r"\s+", " ", i["quote"] or i["reason"] or "")[:100]
                                          for i in e["items"]) for v, e in errs] or ["- 없음"]
    L += ["", "## 항목 판정 방법 분포 (필수 항목)", "", "| 버전 | 문자열 | 공백 | 정규화 | 의미 통과 | 의미 실패 | 값 불일치 | 판정 생략 |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for s in sorted(summary["versions"].values(), key=lambda s: vnum(s["version"])):
        m = s["methods"]
        L.append(f'| {s["version"]} | {m["문자열"]} | {m["공백"]} | {m["정규화"]} | {s["semantic_items_passed"]} | {s["semantic_items_failed"]} | {m["값 불일치"]} | {m["판정 생략"]} |')
    hits = [(s["version"], h) for s in summary["versions"].values() for h in s["forbid_semantic_hits"]]
    L += ["", "## 의미로 잡은 금지 내용 (문자열로는 못 잡은 것)", ""]
    L += [f'- {v} {q}: 금지 "{item}" ← "{quote}"' for v, (q, item, quote) in hits] or ["- 없음"]
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description="의미 기준 채점")
    ap.add_argument("versions", nargs="*", help="버전 (기본: v0 v1 v4 v8 v11 v12 v14 v16 v19 + v21 이후)")
    ap.add_argument("--max-calls", type=int, default=400, help="이번 실행 LLM 호출 상한")
    ap.add_argument("--dry-run", action="store_true", help="LLM 없이 필요한 호출 수만 계산")
    ap.add_argument("--offline", action="store_true", help="LLM 을 부르지 않고 캐시만으로 (현재 원칙 판정이 없으면 이전 원칙 캐시로 잠정)")
    args = ap.parse_args()

    cases = {c["id"]: c for c in load_eval()}
    n_cases = len(cases)
    all_valid = representative_runs(sorted({r["version"] for r in load_runs(n_cases)}, key=vnum), n_cases)
    versions = args.versions or DEFAULT_VERSIONS + [v for v in all_valid if vnum(v) >= LATER_FROM]
    reps = {v: all_valid[v] for v in versions if v in all_valid}
    OUT.mkdir(parents=True, exist_ok=True)
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    old = json.loads(SUMMARY.read_text(encoding="utf-8")) if SUMMARY.exists() else {"versions": {}, "calls_total": 0}
    budget = {"left": 0 if args.offline else args.max_calls, "used": 0}
    dry = {"calls": 0, "items": 0} if args.dry_run else None

    rows_by_version, new_summaries = {}, []
    for vid, run in reps.items():
        results = [judge_row(cases[r["id"]], r, cache, budget, dry) for r in run["rows"]]
        rows_by_version[vid] = results
        if dry is None:
            s = summarize(vid, run, results)
            new_summaries.append(s)
            (OUT / f"rows_{vid}.json").write_text(json.dumps({"version": vid, "file": run["_file"], "rows": results}, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
            CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")  # 버전마다 저장 (중간에 끊겨도 재사용)
            print(f'{vid} {run["_file"]}: 문자열 {s["string_pass_rate"]:.0%} · 의미 '
                  f'{"-" if s["semantic_pass_rate"] is None else format(s["semantic_pass_rate"], ".0%")} · 회복 {s["recovered"]} · '
                  f'판정자 오류 {len(s["judge_errors"])} · 미판정 {s["unjudged"]} (누적 호출 {budget["used"]})')
    if dry is not None:
        print(f"dry-run: 대표 실행 {len(reps)}개 ({', '.join(reps)}) — 필요한 LLM 호출 {dry['calls']}회 (항목 {dry['items']}개)")
        return
    summary = {"generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "prompt_version": PROMPT_VERSION,
               "calls_total": json.loads(USAGE.read_text(encoding="utf-8"))["calls"] if USAGE.exists() else budget["used"], "cache_size": len(cache),
               "versions": {**old.get("versions", {}), **{s["version"]: s for s in new_summaries}}}
    labels = check_labels(list(summary["versions"].values()), rows_by_version)
    summary["labels"] = labels if labels.get("checked") or "labels" not in old else old["labels"]
    SUMMARY.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(OUT / "summary.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["version", "file", "string_pass_rate", "semantic_pass_rate", "recovered", "still_failing", "judge_errors", "unjudged"])
        for s in sorted(summary["versions"].values(), key=lambda s: vnum(s["version"])):
            w.writerow([s["version"], s["file"], s["string_pass_rate"], s["semantic_pass_rate"], " ".join(s["recovered"]),
                        " ".join(s["still_failing"]), len(s["judge_errors"]), s["unjudged"]])
    (OUT / "semantic.md").write_text(build_md(summary), encoding="utf-8")
    lab = summary["labels"]
    print(f'사람 라벨: {lab["agree"]}/{lab["total"]} 일치 (미판정 {lab.get("unjudged", 0)})' if lab.get("checked") else f'사람 라벨: {lab.get("reason")}')
    if budget.get("down"):
        print(f'주의: LLM 서버 연결 실패({budget["down"]}) — 남은 항목은 미판정. 서버가 돌아오면 다시 실행하면 이어서 판정')
    print(f'이번 실행 LLM 호출 {budget["used"]}회 · 누적 {summary["calls_total"]}회 · 저장 {OUT.relative_to(ROOT)}')


if __name__ == "__main__":
    main()
