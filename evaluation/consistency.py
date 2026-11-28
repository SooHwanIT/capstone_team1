"""비결정성 측정 — 같은 버전을 같은 문항에 N회 실행해 도구 호출·action·답변 핵심 사실이 얼마나 일치하는지

uv run python -m evaluation.consistency v8 v11 --ids PUB-005 PUB-007 --n 3 --budget 60   # 기준(v8)·규칙 버전 비교 (C12: 3회 반복)
uv run python -m evaluation.consistency v1 v8 --k 5 --n 3        # 카테고리별 첫 문항 k개
uv run python -m evaluation.consistency --existing v5 v6           # 기존 runs 파일로 '같은 입력' 문항 비교 (LLM 0회)

문항별 지표 (N회 중 가장 흔한 결과와 같은 비율 = 최빈 일치율, 1.0 이면 N회 모두 같음) → 버전별 평균
- 도구순서: 도구 호출 순서(도구+인자, 검색어·요약문 제외)   - 도구횟수: 호출 개수
- action: (action, escalation_code)                         - 핵심사실: 답변의 주문번호·날짜·시각·금액·기간·가부 표현 집합
- 사실Jaccard: 핵심사실 집합의 쌍별 Jaccard 평균             - 필수문구결과: scoring 의 누락 문구 목록 / 정답: pass 여부
점수판(runs/scoreboard.md)은 건드리지 않는다. --out 으로 원자료를 저장할 수 있다.
"""
import argparse
import itertools
import json
import re
import time
import traceback
from collections import Counter

from core.data import load_eval
from core.result import Result
from evaluation.scoring import score_case
from systems import VERSIONS

_DATE = re.compile(r"\d{1,2}월 \d{1,2}일(?:\([월화수목금토일]\))?")
_TIME = re.compile(r"\d{1,2}:\d{2}")
_MONEY = re.compile(r"\d{1,3}(?:,\d{3})+원|\d+원")
_PERIOD = re.compile(r"\d+(?:~\d+)?\s?(?:영업일|일|시간|회)")
_ORDER = re.compile(r"ORD-\d{8}-\d{4}")
_NO = re.compile(r"불가|어렵|할 수 없|안 됩니다|안됩니다")
_YES = re.compile(r"가능합니다|가능해요|가능하십니다|할 수 있습니다|해 드리겠습니다")
IGNORED_ARGS = {"query", "summary"}  # 자유 문장 인자는 값 비교에서 뺀다


def key_facts(answer):
    """답변에서 비교할 핵심 사실 집합 (날짜를 먼저 지워 '30일' 같은 기간과 섞이지 않게)"""
    text = answer or ""
    facts = {f"주문:{m}" for m in _ORDER.findall(text)} | {f"날짜:{m}" for m in _DATE.findall(text)}
    facts |= {f"시각:{m}" for m in _TIME.findall(text)} | {f"금액:{m}" for m in _MONEY.findall(text)}
    rest = _DATE.sub(" ", _MONEY.sub(" ", text))
    facts |= {f"기간:{m.replace(' ', '')}" for m in _PERIOD.findall(rest)}
    if _NO.search(text):
        facts.add("가부:불가")
    if _YES.search(text):
        facts.add("가부:가능")
    return frozenset(facts)


def tool_sequence(tool_calls):
    return tuple((t["tool"], json.dumps({k: v for k, v in t["args"].items() if k not in IGNORED_ARGS}, ensure_ascii=False, sort_keys=True))
                 for t in tool_calls)


def modal_share(values):
    """가장 흔한 값의 비율 (1.0 = 모두 같음)"""
    return Counter(values).most_common(1)[0][1] / len(values) if values else None


def mean_jaccard(sets):
    pairs = list(itertools.combinations(sets, 2))
    if not pairs:
        return None
    return sum((len(a & b) / len(a | b)) if (a | b) else 1.0 for a, b in pairs) / len(pairs)


def run_once(version, case):
    t0 = time.time()
    try:
        res, error = version.run(case["query"], case["session"], case["conversation_history"]), None
    except Exception as e:  # 한 번 실패가 측정을 멈추지 않게
        res, error = Result(), f"{type(e).__name__}: {e}"
        traceback.print_exc()
    row = score_case(case, res, time.time() - t0, error)
    row["facts"] = sorted(key_facts(row["answer"]))
    row["action_key"] = f'{row["action"]}/{row["escalation_code"]}'
    return row


def case_metrics(runs):
    """한 버전·한 문항의 N회 실행 → 일치율"""
    seqs = [tool_sequence(r["tool_calls"]) for r in runs]
    facts = [frozenset(r["facts"]) for r in runs]
    return {
        "n": len(runs),
        "도구순서": modal_share(seqs),
        "도구횟수": modal_share([len(s) for s in seqs]),
        "action": modal_share([r["action_key"] for r in runs]),
        "핵심사실": modal_share(facts),
        "사실Jaccard": mean_jaccard(facts),
        "필수문구결과": modal_share([tuple(r["missing"]) for r in runs]),
        "정답": modal_share([r["pass"] for r in runs]),
        "정답률": sum(r["pass"] for r in runs) / len(runs),
        "도구횟수범위": f'{min(len(s) for s in seqs)}~{max(len(s) for s in seqs)}',
        "LLM호출": sum(r["llm_calls"] for r in runs) / len(runs),
    }


METRICS = ["도구순서", "도구횟수", "action", "핵심사실", "사실Jaccard", "필수문구결과", "정답", "정답률", "LLM호출"]


def summarize(per_case):
    """버전별: 문항 평균 + N회 완전히 같았던 문항 수"""
    vals = [m for m in per_case.values() if m["n"] >= 2]
    out = {k: (sum(m[k] for m in vals if m[k] is not None) / len(vals)) if vals else None for k in METRICS}
    out["문항"] = len(vals)
    out["도구순서 완전일치 문항"] = sum(m["도구순서"] == 1.0 for m in vals)
    out["핵심사실 완전일치 문항"] = sum(m["핵심사실"] == 1.0 for m in vals)
    return out


def measure(versions, cases, n=3, budget=60, verbose=True):
    """versions: Version 객체 목록 (run(query, session, history) 만 있으면 됨). 반복을 바깥 루프로 돌려 예산이 끊겨도 버전 간 표본이 고르게 남게 함"""
    runs = {v.id: {c["id"]: [] for c in cases} for v in versions}
    used = 0
    for rep in range(n):
        for case in cases:
            for v in versions:
                if used >= budget:
                    print(f"  ⚠️ LLM 호출 예산 {budget}회 소진 — 여기서 멈춤 ({rep + 1}회차)")
                    return runs, used
                row = run_once(v, case)
                used += row["llm_calls"]
                runs[v.id][case["id"]].append(row)
                if verbose:
                    tools = [t["tool"] for t in row["tool_calls"]]
                    print(f'  [{rep + 1}/{n}] {v.id} {case["id"]} {"✅" if row["pass"] else "❌"} {row["action_key"]} '
                          f'LLM {row["llm_calls"]} 도구 {tools} (누적 LLM {used})')
    return runs, used


def report(runs):
    result = {}
    for vid, by_case in runs.items():
        per_case = {cid: case_metrics(rs) for cid, rs in by_case.items() if rs}
        result[vid] = {"summary": summarize(per_case), "cases": per_case}
    return result


def fmt(v):
    return "-" if v is None else (f"{v:.0%}" if isinstance(v, float) and v <= 1 else f"{v:.1f}" if isinstance(v, float) else str(v))


def print_report(result):
    cols = METRICS + ["도구순서 완전일치 문항", "핵심사실 완전일치 문항", "문항"]
    print("\n| 버전 | " + " | ".join(cols) + " |\n|" + " --- |" * (len(cols) + 1))
    for vid, r in result.items():
        print(f"| {vid} | " + " | ".join(fmt(r["summary"][c]) for c in cols) + " |")
    for vid, r in result.items():
        print(f"\n[{vid}] 문항별")
        for cid, m in r["cases"].items():
            print(f"  {cid}: " + " · ".join(f"{k} {fmt(m[k])}" for k in ["도구순서", "도구횟수", "action", "핵심사실", "사실Jaccard", "정답률"])
                  + f' · 도구 {m["도구횟수범위"]}개')


# ------------------------------------------------------------------ 기존 runs 파일 비교 (LLM 0회)
def compare_existing(vid_a, vid_b):
    """두 버전의 최신 전체 실행에서 도구 호출·의도가 똑같은 문항만 골라 답변이 얼마나 같은지.
    주의: 두 버전의 프롬프트가 그 문항에서 같다고 볼 수 있을 때만 '재실행 흔들림'으로 해석한다."""
    from evaluation.run_eval import latest_runs
    runs = {r["version"]: {row["id"]: row for row in r["rows"]} for r in latest_runs()}
    a, b = runs[vid_a], runs[vid_b]
    same = [i for i in a if i in b and tool_sequence(a[i]["tool_calls"]) == tool_sequence(b[i]["tool_calls"])
            and a[i].get("intents") == b[i].get("intents")]
    out = {
        "같은 입력 문항": len(same),
        "답변 완전 동일": sum(a[i]["answer"] == b[i]["answer"] for i in same),
        "핵심사실 동일": sum(key_facts(a[i]["answer"]) == key_facts(b[i]["answer"]) for i in same),
        "누락문구 동일": sum(a[i]["missing"] == b[i]["missing"] for i in same),
        "정답 뒤집힘": [i for i in same if a[i]["pass"] != b[i]["pass"]],
    }
    print(f"{vid_a} vs {vid_b}: " + " · ".join(f"{k} {v}" for k, v in out.items()))
    return out


def pick_cases(ids=None, k=5):
    cases = load_eval()
    if ids:
        return [c for c in cases if c["id"] in set(ids)]
    first = {}
    for c in cases:  # 카테고리별 첫 문항
        first.setdefault(c["category"], c)
    return list(first.values())[:k]


def main():
    ap = argparse.ArgumentParser(description="비결정성 측정 (같은 문항 N회 반복)")
    ap.add_argument("versions", nargs="+", help="버전 ID (v1 v8 ...)")
    ap.add_argument("--ids", nargs="*", help="문항 ID (없으면 카테고리별 첫 문항 k개)")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--n", type=int, default=3, help="반복 횟수")
    ap.add_argument("--budget", type=int, default=60, help="LLM 호출 상한 (공용 서버 보호)")
    ap.add_argument("--out", help="원자료·요약 JSON 저장 경로")
    ap.add_argument("--existing", action="store_true", help="LLM 없이 기존 runs 파일의 두 버전을 비교")
    args = ap.parse_args()

    if args.existing:
        compare_existing(*args.versions[:2])
        return
    cases = pick_cases(args.ids, args.k)
    print(f"▶ {args.versions} × {[c['id'] for c in cases]} × {args.n}회 (LLM 예산 {args.budget})")
    runs, used = measure([VERSIONS[v] for v in args.versions], cases, args.n, args.budget)
    result = report(runs)
    print_report(result)
    print(f"\nLLM 호출 합계: {used}")
    if args.out:
        data = {"versions": args.versions, "cases": [c["id"] for c in cases], "n": args.n, "llm_calls": used,
                "result": result, "runs": runs}
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, default=str)
        print(f"저장: {args.out}")


if __name__ == "__main__":
    main()
