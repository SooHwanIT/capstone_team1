"""복합 질문 실험 — Naive Agent vs 의도 체크리스트를 준 Agent

실행 (프로젝트 폴더에서): uv run python experiments/compound_experiment.py

eval_public.jsonl 중 의도가 2개 이상인 6문항으로, 답변에 must_include 가 모두 들어갔는지,
기대 도구가 모두 호출됐는지 비교한다. 에이전트·도구는 app.py 의 것을 그대로 쓴다.
"""
import json
import logging
import pathlib
import sys
import time

logging.disable(logging.CRITICAL)  # Streamlit 화면 코드가 bare mode 로 실행될 때 나오는 경고 숨김
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "experiments")]
import app  # noqa: E402
from intent_experiment import method_c  # noqa: E402

BASE_SYSTEM = app.AGENT_SYSTEM
CHECKLIST = ("\n\n이번 문의에서 답해야 할 항목: {intents}\n"
             "각 항목마다 필요한 도구를 호출해 확인하고, 최종 답변에서 항목별로 하나도 빠짐없이 답해.")


def run(case, intents=None):
    s = case["session"]
    customer = app.CUSTOMERS[s["customer_id"]]
    # 체크리스트는 고정 문자열이라 format 중괄호와 겹치지 않도록 미리 채워 넣음
    app.AGENT_SYSTEM = BASE_SYSTEM + (CHECKLIST.replace("{intents}", ", ".join(intents)) if intents else "")
    t0 = time.time()
    answer, trace = app.run_agent(case["query"], [], customer, app.DEFAULT_NOW)
    app.AGENT_SYSTEM = BASE_SYSTEM
    exp = case["expected"]
    called = [t["tool"] for t in trace["tool_calls"]]
    want = {t["tool"] for t in exp["tool_calls"]} & set(app.make_tools("x"))  # app.py 에 있는 도구만 비교
    missing = [m for m in exp["must_include"] if m not in (answer or "")]
    banned = [m for m in exp["must_not_include"] if m in (answer or "")]
    return {"pass": not missing and not banned, "missing": missing, "banned": banned,
            "tools_ok": want <= set(called), "called": called, "sec": time.time() - t0,
            "tokens": trace["prompt_tokens"] + trace["completion_tokens"], "answer": answer}


if __name__ == "__main__":
    cases = [json.loads(line) for line in (ROOT / "data/eval/eval_public.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    cases = [c for c in cases if len(c["expected"]["intents"]) > 1]
    totals = {"naive": [], "checklist": []}
    for c in cases:
        intents, _, _ = method_c(c["query"])
        a, b = run(c), run(c, intents)
        totals["naive"].append(a)
        totals["checklist"].append(b)
        print(f'\n{c["id"]} {c["query"]}\n  정답 의도 {c["expected"]["intents"]} · 분류 결과 {intents}')
        for name, r in (("naive    ", a), ("checklist", b)):
            print(f'  {name} {"✅" if r["pass"] else "❌"} 도구 {r["called"]} · 누락 {r["missing"]} · 금지어 {r["banned"]} · {r["sec"]:.1f}초 · {r["tokens"]} tokens')
    print("\n요약")
    for name, rs in totals.items():
        n = len(rs)
        print(f'- {name}: must_include 전부 포함 {sum(r["pass"] for r in rs)}/{n} · 기대 도구 모두 호출 {sum(r["tools_ok"] for r in rs)}/{n}'
              f' · 평균 {sum(r["sec"] for r in rs) / n:.1f}초 · 평균 {sum(r["tokens"] for r in rs) / n:.0f} tokens')
