"""평가 러너 — 버전별 정답률·속도·비용을 측정해 runs/ 에 기록하고 점수판을 갱신

uv run python -m evaluation.run_eval v1              # 한 버전
uv run python -m evaluation.run_eval v0 v1 v2        # 여러 버전
uv run python -m evaluation.run_eval all             # 전체
uv run python -m evaluation.run_eval v2 --ids PUB-001 PUB-013   # 일부 문항만 확인 (점수판에는 안 남김)
uv run python -m evaluation.run_eval v8 v9 --cases data/eval/security_cases.jsonl   # 다른 평가셋 (runs/<셋 이름>/ 에만 저장, 점수판 미반영)

평가셋 문항의 선택 키 setup (보안 6 · 조정기록 C10): inject_docs = 오염 문서 임시 추가, tool_faults = 도구 장애 주입. 문항이 끝나면 원상 복구

트레이스 (운영 8 · 동작·점수 영향 없음)
- 기본: 단계별 트레이스(tracing)를 켜고 문항 행에 spans 를 넣는다. --no-trace 로 끔
- --trace-io : 프롬프트·응답 원문까지 runs/traces/<버전>_<시각>.jsonl 에 따로 저장 (디버깅용, 고객 데이터 포함 주의)

결과
- runs/<버전>_<시각>.json : 요약 + 문항별 상세(답변, 도구 호출, 누락 문구, spans) + 코드 지문·모델명
- runs/scoreboard.md      : 버전별 최신 전체 실행 비교표
"""
import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import pathlib
import time
import traceback

from core import tools as tools_mod
from core.data import POLICY_DOCS, ROOT, load_eval
from core.result import Result
from core import retrieval
from core.trace import code_fingerprint
from evaluation.scoring import COLUMNS, fmt, score_case, summarize
from llm_client import MODEL
from systems import VERSIONS

RUNS = ROOT / "runs"


@contextlib.contextmanager
def apply_setup(case):
    """case['setup'] 적용: inject_docs(오염 문서 임시 추가, 날짜 문자열 → date) · tool_faults(도구가 정해진 오류를 돌려줌). 끝나면 복구"""
    setup, added, saved = case.get("setup") or {}, [], {}
    for d in setup.get("inject_docs", []):
        meta = {**d["meta"], **{k: dt.date.fromisoformat(v) for k, v in d["meta"].items()
                                 if k in ("effective_from", "effective_to") and isinstance(v, str)}}
        added.append({"meta": meta, "text": d["text"]})
    POLICY_DOCS.extend(added)
    for name, result in (setup.get("tool_faults") or {}).items():
        saved[name] = getattr(tools_mod.ToolBox, name)
        setattr(tools_mod.ToolBox, name, lambda self, _r=result, **kw: dict(_r))
    try:
        yield
    finally:
        for d in added:
            POLICY_DOCS.remove(d)
        for name, fn in saved.items():
            setattr(tools_mod.ToolBox, name, fn)


def load_cases(name):
    """--cases: 'eval_public'(기본) · 'security_cases' 같은 이름 또는 'data/eval/security_cases.jsonl' 같은 경로 → (문항, 셋 이름)"""
    path = pathlib.Path(name)
    if path.suffix == ".jsonl":
        path = path if path.is_absolute() else ROOT / path
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()], path.stem
    return load_eval(f"eval/{name}.jsonl"), name


def evaluate(version, cases, verbose=True, io_rows=None):
    rows = []
    if version.opts.get("smart_search"):  # v14~: Kiwi 로딩·색인은 시작 시 1회 — 문항 지연 측정에서 제외 (조정기록 C5-2)
        print(f"  검색 워밍업 {retrieval.warmup():.1f}s (지연 측정 제외)")
    if version.opts.get("faq_fast_path"):  # v18~: 임베딩 모델 로딩·FAQ 임베딩은 시작 시 1회 — 문항 지연 측정에서 제외 (07_성능.md 12절)
        from core import faq_cache
        print(f"  FAQ 캐시 워밍업 {faq_cache.warmup():.1f}s (지연 측정 제외)")
    if version.opts.get("dense_hybrid"):  # v19~: bge-m3 로딩 + 문서 임베딩(캐시 재사용)은 시작 시 1회 — 문항 지연 측정에서 제외
        sec = retrieval.dense_warmup()
        print(f"  임베딩(bge-m3) 워밍업 {sec:.1f}s (지연 측정 제외)" if sec is not None else f"  임베딩 사용 불가: {retrieval._DENSE['error']}")
    for case in cases:
        t0 = time.time()
        try:
            with apply_setup(case):
                res, error = version.run(case["query"], case["session"], case["conversation_history"]), None
        except Exception as e:  # 한 문항 실패가 전체 측정을 멈추지 않게
            res, error = Result(), f"{type(e).__name__}: {e}"
            traceback.print_exc()
        row = score_case(case, res, time.time() - t0, error)
        rows.append(row)
        if io_rows is not None and res.tracer:  # --trace-io: 프롬프트·응답 원문 포함 트레이스
            io_rows.append({"id": case["id"], "spans": res.tracer.export(include_io=True)})
        if verbose:
            mark = "✅" if row["pass"] else "❌"
            detail = f' 누락 {row["missing"]}' if row["missing"] else ""
            detail += f' 금지 {row["violations"]}' if row["violations"] else ""
            detail += f' 에러 {error}' if error else ""
            print(f'  {mark} {case["id"]} {row["latency"]:.1f}s {row["tokens"]}tok 도구 {[t["tool"] for t in row["tool_calls"]]}{detail}')
    return rows


def save(version, rows, summary, io_rows=None, fingerprint=None, case_set=None):
    """case_set 이 있으면(공개셋이 아닌 평가셋) runs/<셋 이름>/ 에 저장 → 점수판(latest_runs)에 섞이지 않음"""
    folder = RUNS / case_set if case_set else RUNS
    folder.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"{version.id}_{stamp}.json"
    data = {"version": version.id, "title": version.title, "change": version.change, "opts": version.opts,
            "case_set": case_set or "eval_public", "run_at": stamp, "fingerprint": fingerprint or code_fingerprint(), "model": MODEL, "summary": summary, "rows": rows}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    save_traces(version, io_rows, stamp)
    return path


def save_traces(version, io_rows, stamp=None):
    """--trace-io 원문 트레이스 → runs/traces/<버전>_<시각>.jsonl (점수 파일과 분리: 크기·개인정보)"""
    if not io_rows:
        return None
    stamp = stamp or dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    (RUNS / "traces").mkdir(parents=True, exist_ok=True)
    path = RUNS / "traces" / f"{version.id}_{stamp}.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in io_rows) + "\n", encoding="utf-8")
    return path


def latest_runs():
    """버전별 가장 최근 전체 실행"""
    latest = {}
    for p in sorted(RUNS.glob("v*_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        latest[data["version"]] = data
    order = list(VERSIONS)
    return [latest[v] for v in sorted(latest, key=lambda v: order.index(v) if v in order else 99)]


def scoreboard_md(runs):
    head = "| 버전 | 바꾼 것 | " + " | ".join(t for _, t, _ in COLUMNS) + " |"
    sep = "|" + " --- |" * (len(COLUMNS) + 2)
    lines = [head, sep]
    for r in runs:
        s = r["summary"]
        lines.append(f'| {r["version"]} {r["title"]} | {r["change"]} | ' + " | ".join(fmt(s.get(k), f) for k, _, f in COLUMNS) + " |")  # 옛 실행에 없는 열은 '-'
    return "\n".join(lines)


def write_scoreboard():
    runs = latest_runs()
    md = ("# 점수판\n\n> `uv run python -m evaluation.run_eval <버전>` 실행 시 자동 갱신 · 평가셋 eval_public 30문항 · 버전별 최신 실행\n\n"
          + scoreboard_md(runs) + "\n\n"
          "- 정답률: must_include 전부 포함 + must_not_include 없음\n"
          "- 1차정답률: 검증·보정 전 LLM 1차 답변 기준 정답률 / 보정률: 코드 보정(템플릿 덧붙임·위험 문장 삭제)이 붙은 문항 비율 — 정답률과 항상 같이 본다 (조정기록 C13). 이 열이 생기기 전 실행은 '-'\n"
          "- 필수문구: must_include 항목 포함 비율 (부분 점수)\n"
          "- action: action·에스컬레이션 코드 일치 비율\n"
          "- 도구재현: 기대 도구 호출(도구+인자) 중 실제 호출 비율 / 추가호출: 기대에 없던 호출 수 평균\n"
          "- 참고문서: 기대 참고 문서 중 검색해서 본 비율 / 비승인노출: approved 가 아닌 문서를 본 문항 수\n"
          "- 위험문장: 최종 답변에 실행하지 않은 상담원 연결·근거 없는 보상·허위 처리 완료·상태 불일치 문장이 있는 문항 수 (core.verify.risky_statements, 조정기록 C10). 이 열이 생기기 전 실행은 '-'\n")
    (RUNS / "scoreboard.md").write_text(md, encoding="utf-8")
    return md


def main():
    ap = argparse.ArgumentParser(description="버전별 평가")
    ap.add_argument("versions", nargs="+", help="버전 ID (v0 v1 ...) 또는 all")
    ap.add_argument("--ids", nargs="*", help="이 문항만 실행 (점수판 미반영)")
    ap.add_argument("--quiet", action="store_true", help="문항별 출력 생략")
    ap.add_argument("--no-trace", action="store_true", help="단계 트레이스 끄기 (기본: 켬 · 동작·점수 영향 없음)")
    ap.add_argument("--trace-io", action="store_true", help="프롬프트·응답 원문 트레이스를 runs/traces/ 에 따로 저장")
    ap.add_argument("--cases", default="eval_public", help="평가셋 이름 또는 .jsonl 경로 (공개셋이 아니면 점수판 미반영)")
    args = ap.parse_args()

    targets = list(VERSIONS) if args.versions == ["all"] else args.versions
    cases, case_set = load_cases(args.cases)
    public = case_set == "eval_public"
    partial = bool(args.ids)
    if partial:
        cases = [c for c in cases if c["id"] in set(args.ids)]

    for vid in targets:
        version = VERSIONS[vid]
        if not args.no_trace:  # 실행 옵션 — 버전 정의(STEPS)는 그대로 (조정기록 C11)
            extra = {"tracing": True, **({"trace_io": True} if args.trace_io else {})}
            version = dataclasses.replace(version, opts={**version.opts, **extra})
        print(f"\n▶ {vid} {version.title} — {version.change}")
        io_rows = [] if args.trace_io and not args.no_trace else None
        fingerprint = code_fingerprint()  # 실행 시작 시점의 코드 (실행 중 다른 파일이 바뀌어도 오표시 안 함)
        rows = evaluate(version, cases, verbose=not args.quiet, io_rows=io_rows)
        summary = summarize(rows)
        print("  " + " · ".join(f"{t} {fmt(summary[k], f)}" for k, t, f in COLUMNS))
        if not partial:
            print(f"  저장: {save(version, rows, summary, io_rows, fingerprint, None if public else case_set).relative_to(ROOT)}")
        elif io_rows:  # 일부 문항 디버깅: 점수판은 안 건드리고 원문 트레이스만 남김
            print(f"  원문 트레이스: {save_traces(version, io_rows).relative_to(ROOT)}")
    if not partial and public:
        print("\n" + write_scoreboard())


if __name__ == "__main__":
    main()
