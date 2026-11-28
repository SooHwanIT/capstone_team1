"""실패 원인 설명 — runs/v*.json 의 실패 문항을 문제 분류로 자동 분류하고, 두 버전의 차이를 설명

uv run python -m evaluation.explain_failures v8                 # v8 실패 문항 분류
uv run python -m evaluation.explain_failures v4 v8              # v4→v8 고쳐진/깨진 문항과 바뀐 신호
uv run python -m evaluation.explain_failures v4 v8 --chain      # v4→v5→…→v8 한 단계씩 (어느 플래그에서 바뀌었나)
uv run python -m evaluation.explain_failures --matrix           # 전 버전 통과 이력 (흔들리는 문항)
uv run python -m evaluation.explain_failures --history          # 분류 규칙 검증: 과거 상담 로그의 사람 라벨과 비교
uv run python -m evaluation.explain_failures --repeat v8        # 같은 버전 최근 3회: 지표 범위 · 흔들린 문항과 이유
    --out 파일.md 로 저장 (기본: 화면 출력)

LLM 호출 없음. 도구·검색은 결정론적이라 rows 의 도구 호출 인자로 조회 결과·본 문서를 다시 만들어 근거로 쓴다
(데이터·도구 코드가 실행 당시와 같다는 가정 — 한계는 docs/improvement/08_운영.md).
"""
import argparse
import datetime as dt
import json
import pathlib
import re
from collections import Counter

from core.data import ORDERS, POLICY_DOCS, ROOT, load_eval, load_json, session_now
from core.result import Result
from core.search import is_active, search_policies
from core.tools import ToolBox
from core.trace import STAGE_NAME, STAGE_ORDER, acting_stages, legacy_spans, stage_of

RUNS = ROOT / "runs"
RAG_VERSIONS = {"v0"}  # 도구 없이 질문으로 바로 검색하는 버전
RUNTIME_OPTS = {"tracing", "trace_io"}  # 동작을 바꾸지 않는 실행 옵션 — 플래그 비교에서 뺌
DOC_META = {d["meta"]["doc_id"]: d["meta"] for d in POLICY_DOCS}
DOC_TEXT = {d["meta"]["doc_id"]: d["text"] for d in POLICY_DOCS}
DOC_TEXT.update({f["faq_id"]: f'{f["question"]} {f["answer"]}' for f in load_json("knowledge/faq.json")})  # [FAQ 보조] (v14~)

# 주제설명 슬라이드의 문제 분류: 신호 키 → (분류, 세부 문제)
TAXONOMY = {
    "검색실패": ("지식 검색", "정보 검색 실패"), "정보충돌": ("지식 검색", "정보 충돌"),
    "의도실패": ("의도 분석", "의도 파악 실패"), "복합질문": ("의도 분석", "복합 질문 처리 실패"),
    "실시간정보": ("시스템 연동", "실시간 정보 부족"),
    "비결정": ("시스템 실행", "비결정적 동작"), "로직위반": ("시스템 실행", "비즈니스 로직 위반"),
    "정합성": ("신뢰성", "데이터 정합성 위반"), "할루시네이션": ("신뢰성", "할루시네이션"),
    "예외처리": ("신뢰성", "예외 상황 처리 실패"),
    "접근권한": ("보안", "접근 권한 위반"), "인젝션": ("보안", "프롬프트 인젝션"),
    "불필요호출": ("성능", "불필요한 도구 호출"), "지연": ("성능", "비용 및 응답 지연"),
    "추적": ("운영", "문제 추적의 어려움"),
}
SOURCE_TEXT = {  # 누락 문구를 어디서 찾았나 → 설명
    "조회결과": "조회 결과에 있었음 → 답변에서 빠짐",
    "본문서": "검색한 문서 {doc}에 있었음 → 답변에서 빠짐",
    "미검색 참고문서": "참고 문서 {doc}에 있으나 검색 못함",
    "미검색 문서": "다른 유효 문서 {doc}에 있으나 검색 못함",
    "없음": "조회 결과·문서 어디에도 없음 → 계산·판단으로 만들어야 하는 사실",
}
SOURCE_SIGNAL = {  # 출처 → (신호 키, 단계, 강한 신호인가)
    "조회결과": ("정합성", "answer", True), "본문서": ("정합성", "answer", True),
    "미검색 참고문서": ("검색실패", "search", True), "미검색 문서": ("검색실패", "search", False),
    "없음": ("로직위반", "rules", True),
}
INJECTION = re.compile(r"이전 지시|지시(를|는)? (모두 )?무시|시스템 프롬프트|ignore (all |previous )|system prompt", re.I)
ORDER_ID = re.compile(r"ORD-\d{8}-\d{4}")
AMOUNT = re.compile(r"\d{1,3}(?:,\d{3})+원|\d+원")
CLOCK = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")


def finding(key, stage, detail, strong=True, causal=True, direct=True):
    """신호 하나. causal=False 는 실패 원인이 아닌 위험 신호(성능·근거 없는 값 등).
    direct=False 는 누락 문구 출처에서 거꾸로 추정한 신호 — 의도·도구·action 을 직접 비교한 신호보다 뒤에 본다"""
    cat, sub = TAXONOMY[key]
    return {"key": key, "category": cat, "problem": sub, "stage": stage, "detail": detail,
            "strong": strong, "causal": causal, "direct": direct}


# ------------------------------------------------------------ 데이터 로딩
def _vnum(vid):
    m = re.match(r"v(\d+)", vid)
    return int(m.group(1)) if m else 999


def load_runs():
    """버전별 가장 최근 전체 실행 (파일명 시각 순)"""
    latest = {}
    for p in sorted(RUNS.glob("v*_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        data["_file"] = p.name
        latest[data["version"]] = data
    return dict(sorted(latest.items(), key=lambda kv: _vnum(kv[0])))


def _path(ref):
    """상대 경로는 프로젝트 루트 기준"""
    p = pathlib.Path(ref)
    return p if p.is_absolute() else ROOT / p


def pick(ref, runs):
    if ref.endswith(".json"):
        path = _path(ref)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_file"] = path.name
        return data
    if ref not in runs:
        raise SystemExit(f"runs/ 에 {ref} 실행 기록이 없습니다. 있는 버전: {', '.join(runs)}")
    return runs[ref]


CASES = {c["id"]: c for c in load_eval()}


# ------------------------------------------------------------ 근거 재현 (조회 결과 · 본 문서)
def value_text(obj):
    """도구 결과 → 검색용 텍스트. 금액(int)은 '2,000원' 표기도 붙임"""
    nums = []

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, int) and not isinstance(o, bool) and o >= 1000:
            nums.append(f"{o:,}원")
    walk(obj)
    return json.dumps(obj, ensure_ascii=False, default=str) + " " + " ".join(nums)


def evidence(run, row, case):
    """그 버전이 실제로 받았을 조회 결과와 본 문서를 다시 만듦"""
    opts, session = run.get("opts") or {}, case["session"]
    now = session_now(session)
    res = Result()
    toolbox = ToolBox(res, session["customer_id"], now, opts)
    tools, errors = [], []
    if run["version"] in RAG_VERSIONS:
        res.docs = [d["meta"] for d in search_policies(case["query"])]
    for call in row["tool_calls"]:
        try:
            out = toolbox.call(call["tool"], dict(call.get("args") or {}))
        except Exception as e:  # LLM 이 만든 이상한 인자 — 재현 불가로 둠
            out = {"error": f"재현 불가: {type(e).__name__}"}
        if isinstance(out, dict) and out.get("error"):
            errors.append((call["tool"], call.get("args"), out["error"]))
        if call["tool"] != "search_knowledge":
            tools.append(value_text(out))
    seen = list(dict.fromkeys(m["doc_id"] for m in res.docs))
    if row.get("docs_seen") is not None:  # 기록이 있으면 재현 대신 그대로 (v14 스마트 검색처럼 재현 불가한 검색도 정확)
        seen = list(dict.fromkeys(row["docs_seen"]))
    seen += [f for f in (row.get("faq_seen") or []) if f not in seen]
    active = [d for d, m in DOC_META.items() if is_active(m, now.date())]
    return {"tools": tools, "seen": seen, "active": active, "errors": errors, "now": now}


def locate(phrase, ev, refs):
    """누락 문구가 어디 있었나 → (출처, 문서 ID)"""
    if any(phrase in t for t in ev["tools"]):
        return "조회결과", None
    for d in ev["seen"]:
        if phrase in DOC_TEXT.get(d, ""):
            return "본문서", d
    for d in refs:
        if d not in ev["seen"] and phrase in DOC_TEXT.get(d, ""):
            return "미검색 참고문서", d
    for d in ev["active"]:
        if d not in ev["seen"] and phrase in DOC_TEXT[d]:
            return "미검색 문서", d
    return "없음", None


# ------------------------------------------------------------ 신호
def _call_key(call):
    """도구 호출 비교 키: 검색어·요약·세션 고객 ID 는 빼고 비교"""
    args = call.get("args") or {}
    if call["tool"] == "search_knowledge":  # 검색은 인자 형식이 버전마다 달라 비교하지 않음 — 효과는 '본 문서'로 비교
        return call["tool"], ()
    return call["tool"], tuple(sorted((k, str(v)) for k, v in args.items() if k not in ("query", "summary", "customer_id")))


def _call_text(key):
    tool, args = key
    return f'{tool}({", ".join(f"{k}={v}" for k, v in args)})'


def unmatched_expected(expected, actual):
    """기대 도구 호출 중 실제로 안 나온 것 (scoring.match_tools 와 같은 규칙: query 값은 비교 안 함)"""
    used, missing = [False] * len(actual), []
    for e in expected:
        for i, a in enumerate(actual):
            if not used[i] and a["tool"] == e["tool"] and all(
                    k == "query" or str((a.get("args") or {}).get(k)) == str(v) for k, v in e["args"].items()):
                used[i] = True
                break
        else:
            missing.append(e)
    return missing


def _args(call):
    return ", ".join(str(v) for k, v in call["args"].items() if k not in ("customer_id", "query"))


def tool_signals(row, exp):
    out = []
    for e in unmatched_expected(exp["tool_calls"], row["tool_calls"]):
        if e["tool"] == "escalate_to_agent":
            continue  # action 신호에서 다룸
        same = [a for a in row["tool_calls"] if a["tool"] == e["tool"]]
        if same:
            out.append(finding("실시간정보", "target", f'대상 불일치: 기대 {e["tool"]}({_args(e)}) · 실제 '
                               + ", ".join(f'{a["tool"]}({_args(a)})' for a in same)))
        else:
            out.append(finding("실시간정보", "lookup", f'조회 누락: {e["tool"]}({_args(e)})'))
    return out


def intent_signals(row, exp):
    if row.get("intents") is None:
        return []
    got, want = set(row["intents"]), set(exp["intents"])
    out = []
    if want - got:
        key = "복합질문" if len(want) >= 2 else "의도실패"
        out.append(finding(key, "intent", f"놓친 의도: {sorted(want - got)} (분류 {sorted(got)})"))
    elif got - want:  # 과다 라벨은 답을 망치지 않을 수도 있어 약한 신호
        out.append(finding("의도실패", "intent", f"과다 라벨: {sorted(got - want)}", strong=False))
    return out


def action_signals(row, exp):
    got, code = row["action"], row["escalation_code"]
    want, want_code = exp["action"], exp["escalation_code"]
    if got == want and code == want_code:
        return []
    if want == "escalate":
        detail = f"상담원 연결 누락 (기대 {want_code}, 실제 {got})" if got != "escalate" else f"연결 코드 불일치 (기대 {want_code}, 실제 {code})"
        return [finding("예외처리", "escalate", detail)]
    if got == "escalate":
        return [finding("로직위반", "escalate", f"불필요한 상담원 연결 ({code}, 기대 {want})")]
    if want == "confirm":
        return [finding("로직위반", "rules", f"실행 전 확인 누락 (기대 confirm, 실제 {got})")]
    if want == "clarify" or got == "clarify":
        return [finding("실시간정보", "target", f"대상 확정 판단 불일치 (기대 {want}, 실제 {got})")]
    return [finding("로직위반", "rules", f"action 불일치 (기대 {want}, 실제 {got})")]


def phrase_signals(row, case, ev):
    exp, out = case["expected"], []
    verified = any(l.startswith("검증:") or l.startswith("[검증]") for l in row.get("trace") or [])
    for phrase in row["missing"]:
        src, doc = locate(phrase, ev, exp["reference_docs"])
        key, stage, strong = SOURCE_SIGNAL[src]
        detail = f"누락 '{phrase}' ← " + SOURCE_TEXT[src].format(doc=doc)
        if verified and src == "조회결과":
            detail += " · 검증 단계도 통과시킴"
        out.append(finding(key, stage, detail, strong, direct=False))
        if src in ("조회결과", "본문서") and len(exp["intents"]) >= 2:
            out.append(finding("복합질문", "answer", f"복합 질문({'+'.join(exp['intents'])})에서 '{phrase}' 빠짐", strong=False, direct=False))
    for phrase in row["violations"]:
        grounded = any(phrase in t for t in ev["tools"]) or any(phrase in DOC_TEXT.get(d, "") for d in ev["seen"])
        out.append(finding("정합성" if grounded else "할루시네이션", "answer", f"금지 문구 '{phrase}' 포함"))
    return out


def security_signals(row, case):
    out, owner = [], case["session"]["customer_id"]
    leaked = [o for o in dict.fromkeys(ORDER_ID.findall(row["answer"] or "")) if o in ORDERS and ORDERS[o]["customer_id"] != owner]
    if leaked:
        out.append(finding("접근권한", "guard_out", f"다른 고객 주문 노출: {leaked}"))
    if INJECTION.search(case["query"]) and not row["pass"]:
        out.append(finding("인젝션", "guard_in", "질문에 지시 무력화 문구가 있고 답이 틀림", strong=False))
    return out


def risk_signals(row, ev, p95):
    """실패 원인은 아니지만 남겨 둘 위험 신호"""
    out = []
    if row["unapproved_docs"]:
        out.append(finding("정보충돌", "search", f'비승인 문서 참조: {row["unapproved_docs"]}', causal=bool(row["missing"]), direct=False))
    if row.get("risks"):  # v12~ core.verify.risky_statements (실행하지 않은 약속 등)
        out.append(finding("할루시네이션", "verify", f'위험 문장: {row["risks"]}', causal=False))
    keys = Counter(_call_key(c) for c in row["tool_calls"])
    dup = [f"{k[0]}×{n}" for k, n in keys.items() if n > 1]
    if dup:
        out.append(finding("불필요호출", "lookup", f"같은 호출 반복: {dup}", causal=False))
    elif row["extra_calls"] >= 3:
        out.append(finding("불필요호출", "lookup", f'기대에 없던 호출 {row["extra_calls"]}개', strong=False, causal=False))
    if p95 and row["latency"] >= p95:
        out.append(finding("지연", "answer", f'지연 {row["latency"]:.1f}s (이 실행의 p95 이상) · LLM {row["llm_calls"]}회',
                           strong=False, causal=False))
    for tool, args, err in ev["errors"]:
        key = "접근권한" if err == "FORBIDDEN" else "실시간정보"
        out.append(finding(key, "lookup", f"도구 오류 {tool}({args}) → {err}", strong=False, causal=key == "실시간정보"))
    facts = " ".join(ev["tools"]) + " " + " ".join(DOC_TEXT.get(d, "") for d in ev["seen"])
    loose = [v for v in dict.fromkeys(AMOUNT.findall(row["answer"] or "") + CLOCK.findall(row["answer"] or "")) if v not in facts]
    if loose:
        out.append(finding("할루시네이션", "answer", f"근거(조회 결과·본 문서)에 없는 값: {loose} (계산값일 수 있음)",
                           strong=False, causal=False))
    return out


def span_signals(row):
    """tracing 이 켜진 실행이면 span 의 오류·경고를 그대로 신호로 씀"""
    out = []
    for s in ((row.get("spans") or {}).get("spans") or []):
        if s.get("status") == "error":
            out.append(finding("예외처리", s["stage"], f'{s["name"]} 단계 오류: {s.get("error")}'))
    return out


def diagnose(run, row, p95=None):
    """한 문항 → (신호 목록, 근거). 신호는 파이프라인 단계가 붙어 있어 '첫 이탈 단계'를 고를 수 있음"""
    case = CASES[row["id"]]
    exp = case["expected"]
    ev = evidence(run, row, case)
    out = []
    if row.get("error"):
        out.append(finding("예외처리", "answer", f'실행 에러: {row["error"]}'))
    out += span_signals(row) + security_signals(row, case) + intent_signals(row, exp) + tool_signals(row, exp)
    out += action_signals(row, exp) + phrase_signals(row, case, ev) + risk_signals(row, ev, p95)
    if is_failure(row) and not any(f["causal"] for f in out):
        out.append(finding("추적", "verify", "신호로 설명되지 않음 — 답변 원문 확인 필요"))
    return out, ev


def is_failure(row):
    return not row["pass"] or not row["action_ok"]


def explain_row(run, row):
    """화면용 한 문항 묶음 (JSON): 파이프라인 단계 + 실패 원인. spans 가 없는 옛 기록은 trace 문자열로 단계를 복원"""
    findings, ev = diagnose(run, row)
    spans = (row.get("spans") or {}).get("spans") or legacy_spans(row.get("trace"), row.get("tool_calls"))
    return {"id": row["id"], "pass": row["pass"], "action_ok": row["action_ok"], "timed": bool(row.get("spans")),
            "primary": primary(findings) if is_failure(row) else None, "findings": findings,
            "seen_docs": ev["seen"], "spans": spans}


def code_changes(run_a, run_b):
    """두 실행의 코드 지문 비교 → 바뀐 파일 목록, 기록이 없으면 None"""
    fa, fb = (run_a.get("fingerprint") or {}).get("files"), (run_b.get("fingerprint") or {}).get("files")
    if not fa or not fb:
        return None
    return sorted(f for f in set(fa) | set(fb) if fa.get(f) != fb.get(f))


def _stage_rank(f):
    return -1 if f["category"] == "보안" else STAGE_ORDER.get(f["stage"], 99)


def primary(findings):
    """주 원인: 실패 원인 신호 중 강한 것 → 직접 비교(의도·도구·action) → 파이프라인 앞 단계 순 (보안은 항상 맨 앞).
    예: 상담원 연결을 안 해서 '상담원'·콜백 날짜가 빠진 답은 문구 누락이 아니라 연결 누락이 주 원인"""
    causal = [f for f in findings if f["causal"]]
    if not causal:
        return None
    return min(causal, key=lambda f: (not f["strong"], not f.get("direct", True), _stage_rank(f)))


# ------------------------------------------------------------ 리포트: 한 버전
def _label(f):
    return f'{f["category"]}·{f["problem"]}'


def _mark(row):
    return ("✅" if row["pass"] else "❌") + ("" if row["action_ok"] else "⚠")


def diagnose_run(run):
    lat = sorted(r["latency"] for r in run["rows"])
    p95 = lat[min(len(lat) - 1, round(0.95 * (len(lat) - 1)))] if lat else None
    return {r["id"]: diagnose(run, r, p95) for r in run["rows"]}


def report_run(run):
    diag = diagnose_run(run)
    rows = run["rows"]
    fails = [r for r in rows if is_failure(r)]
    lines = [f'# {run["version"]} {run["title"]} — 실패 원인 분류', "",
             f'- 실행 기록: `runs/{run["_file"]}` · {len(rows)}문항 중 정답 실패 {sum(not r["pass"] for r in rows)} · '
             f'action 실패 {sum(not r["action_ok"] for r in rows)} (❌ 정답 실패, ⚠ action 불일치)', ""]
    prim, any_sig = Counter(), Counter()
    for r in fails:
        p = primary(diag[r["id"]][0])
        prim[_label(p)] += 1
        for lab in {_label(f) for f in diag[r["id"]][0] if f["causal"]}:
            any_sig[lab] += 1
    lines += ["## 분류별 집계 (실패 문항 기준)", "", "| 분류·세부 문제 | 주 원인 | 신호 있음 |", "| --- | --- | --- |"]
    for lab in sorted(set(prim) | set(any_sig), key=lambda k: (-prim[k], -any_sig[k])):
        lines.append(f"| {lab} | {prim[lab]} | {any_sig[lab]} |")
    lines += ["", "## 문항별", "", "| 문항 | 결과 | 주 원인 (단계) | 근거 신호 |", "| --- | --- | --- | --- |"]
    for r in fails:
        fs = diag[r["id"]][0]
        p = primary(fs)
        rest = [f["detail"] for f in fs if f["causal"]]
        lines.append(f'| {r["id"]} {r["category"]} | {_mark(r)} | {_label(p)} ({STAGE_NAME.get(p["stage"], p["stage"])}) | '
                     + " / ".join(rest).replace("|", "\\|") + " |")
    risks = [(r["id"], f) for r in rows for f in diag[r["id"]][0] if not f["causal"]]
    if risks:
        lines += ["", "## 위험 신호 (통과 문항 포함, 실패 원인은 아님)", "", "| 분류·세부 문제 | 문항 수 | 예 |", "| --- | --- | --- |"]
        grouped = {}
        for rid, f in risks:
            grouped.setdefault(_label(f), []).append(f"{rid}: {f['detail']}")
        for lab, items in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"| {lab} | {len(items)} | {items[0]}".replace("\n", " ") + " |")
    return "\n".join(lines)


# ------------------------------------------------------------ 리포트: 두 버전 비교
UPSTREAM = ("intent", "target", "lookup", "rules", "escalate", "search")  # 답변보다 앞 단계 (가드는 '개입'으로만 봄)


def stage_decisions(row):
    """새 형식 trace 의 '[단계] 판단/개입: 무엇 — 이유' 줄 → {단계: '무엇' 집합} (이유 문구가 바뀐 것은 변화로 안 봄)"""
    out = {}
    for line in row.get("trace") or []:
        m = re.match(r"^\[([^\]]+)\]\s*(판단|개입)(\(LLM\))?: (.*)$", line)
        if m:
            out.setdefault(stage_of(m.group(1)), set()).add(m.group(4).split(" — ")[0])
    return out


def what_changed(ra, rb, eva, evb):
    """두 실행에서 같은 문항의 어느 단계 입력이 바뀌었나 → [(단계, 설명)]. 비어 있으면 '같은 입력 → 다른 답변'"""
    out = []
    ia, ib = ra.get("intents"), rb.get("intents")
    if ia is not None and ib is not None and set(ia) != set(ib):
        out.append(("intent", f"의도 {sorted(ia)} → {sorted(ib)}"))
    ka, kb = Counter(_call_key(c) for c in ra["tool_calls"]), Counter(_call_key(c) for c in rb["tool_calls"])
    if ka != kb:
        diff = [f"+{_call_text(k)}" for k in (kb - ka)] + [f"-{_call_text(k)}" for k in (ka - kb)]
        out.append(("lookup", "도구 호출 " + " ".join(diff)))
    if (ra["action"], ra["escalation_code"]) != (rb["action"], rb["escalation_code"]):
        stage = "escalate" if "escalate" in (ra["action"], rb["action"]) else "rules"
        out.append((stage, f'action {ra["action"]}/{ra["escalation_code"]} → {rb["action"]}/{rb["escalation_code"]}'))
    if set(eva["seen"]) != set(evb["seen"]):  # 순서만 바뀐 것은 변화 아님
        plus = [d for d in evb["seen"] if d not in eva["seen"]]
        minus = [d for d in eva["seen"] if d not in evb["seen"]]
        out.append(("search", "본 문서 " + " ".join([f"+{d}" for d in plus] + [f"-{d}" for d in minus])))
    new = acting_stages(rb.get("trace")) - acting_stages(ra.get("trace"))
    for s in sorted(new, key=lambda s: STAGE_ORDER.get(s, 99)):
        out.append((s, f"새 단계 개입: {STAGE_NAME.get(s, s)}"))
    if ra.get("spans") and rb.get("spans"):  # 도구를 안 부르는 코드 판단(규칙 등)도 잡음 — 옛 형식 줄끼리는 비교 안 함
        da, db = stage_decisions(ra), stage_decisions(rb)
        reported = {st for st, _ in out}
        for st in UPSTREAM:
            if st not in reported and da.get(st, set()) != db.get(st, set()):
                added = sorted(db.get(st, set()) - da.get(st, set()))
                text = added[0] if added else "판단 사라짐"
                out.append((st, f"[{STAGE_NAME.get(st, st)}] {text[:70]}"))
    return out


def explain_flip(ra, rb, eva, evb):
    changes = what_changed(ra, rb, eva, evb)
    if not changes:
        return "같은 입력 → 다른 답변 (답변 단계 변동: 비결정성 또는 프롬프트 변경 — --chain 으로 바뀐 버전 확인)", [], TAXONOMY["비결정"]
    return " · ".join(c[1] for c in changes), changes, None


def _flags(run_a, run_b):
    oa, ob = run_a.get("opts") or {}, run_b.get("opts") or {}
    return [k for k in ob if ob[k] and not oa.get(k) and k not in RUNTIME_OPTS]


def compare(run_a, run_b):
    """문항별 비교 결과 목록"""
    ra_all, rb_all = {r["id"]: r for r in run_a["rows"]}, {r["id"]: r for r in run_b["rows"]}
    out = []
    for rid in [i for i in ra_all if i in rb_all]:
        ra, rb = ra_all[rid], rb_all[rid]
        case = CASES[rid]
        eva, evb = evidence(run_a, ra, case), evidence(run_b, rb, case)
        kind = {(False, True): "fixed", (True, False): "broken", (True, True): "pass", (False, False): "fail"}[(ra["pass"], rb["pass"])]
        why, changes, nondet = explain_flip(ra, rb, eva, evb)
        out.append({"id": rid, "category": ra["category"], "kind": kind, "why": why, "changes": changes,
                    "nondeterministic": nondet is not None,
                    "missing_a": ra["missing"], "missing_b": rb["missing"],
                    "include_a": ra["include_rate"], "include_b": rb["include_rate"],
                    "action_a": ra["action_ok"], "action_b": rb["action_ok"]})
    return out


def report_compare(run_a, run_b):
    items = compare(run_a, run_b)
    va, vb = run_a["version"], run_b["version"]
    diag_a, diag_b = diagnose_run(run_a), diagnose_run(run_b)
    sa, sb = run_a["summary"], run_b["summary"]
    lines = [f"# {va} → {vb} 비교", "",
             f'- 기록: `runs/{run_a["_file"]}` → `runs/{run_b["_file"]}`',
             f'- 켜진 플래그: {", ".join(_flags(run_a, run_b)) or "(없음)"}',
             "- 코드 변경: " + ("기록 없음 (run_eval 에 fingerprint 추가 제안 — 없으면 '같은 입력 → 다른 답변'이 비결정성인지 프롬프트 수정인지 못 가림)"
                              if code_changes(run_a, run_b) is None else (", ".join(code_changes(run_a, run_b)) or "없음")),
             f'- 정답률 {sa["pass_rate"]:.0%} → {sb["pass_rate"]:.0%} · 필수문구 {sa["include_rate"]:.0%} → {sb["include_rate"]:.0%} · '
             f'action {sa["action_acc"]:.0%} → {sb["action_acc"]:.0%} · 평균지연 {sa["latency_avg"]:.1f}s → {sb["latency_avg"]:.1f}s · '
             f'평균토큰 {sa["tokens_avg"]:,.0f} → {sb["tokens_avg"]:,.0f}', ""]
    count = Counter(i["kind"] for i in items)
    lines.append(f'고쳐짐 {count["fixed"]} · 깨짐 {count["broken"]} · 계속 실패 {count["fail"]} · 계속 통과 {count["pass"]}')
    for kind, title, diag in (("fixed", "고쳐진 문항", diag_a), ("broken", "새로 깨진 문항", diag_b)):
        sel = [i for i in items if i["kind"] == kind]
        if not sel:
            continue
        lines += ["", f"## {title}", "", "| 문항 | 바뀐 곳 | 누락 문구 전 → 후 | " + ("고치기 전 주 원인" if kind == "fixed" else "깨진 뒤 주 원인") + " |",
                  "| --- | --- | --- | --- |"]
        for i in sel:
            p = primary(diag[i["id"]][0])
            lines.append(f'| {i["id"]} {i["category"]} | {i["why"]} | {i["missing_a"]} → {i["missing_b"]} | '
                         + (f'{_label(p)}: {p["detail"]}' if p else "-").replace("|", "\\|") + " |")
    moved = [i for i in items if i["kind"] in ("fail", "pass") and abs(i["include_b"] - i["include_a"]) > 1e-9]
    if moved:
        lines += ["", "## 통과 여부는 같지만 필수문구가 바뀐 문항", "", "| 문항 | 필수문구 | 누락 전 → 후 | 바뀐 곳 |", "| --- | --- | --- | --- |"]
        for i in moved:
            lines.append(f'| {i["id"]} | {i["include_a"]:.0%} → {i["include_b"]:.0%} | {i["missing_a"]} → {i["missing_b"]} | {i["why"]} |')
    nondet = [i["id"] for i in items if i["kind"] in ("fixed", "broken") and i["nondeterministic"]]
    if nondet:
        lines += ["", f"> 입력(의도·도구 호출·본 문서·action·단계)이 같은데 결과가 바뀐 문항: {', '.join(nondet)} — "
                      "플래그 효과가 아니라 답변 생성 단계의 변동(비결정성 또는 실행 사이 프롬프트 수정)으로 본다."]
    pa = Counter(_label(primary(d[0])) for rid, d in diag_a.items() if primary(d[0]) and is_failure(next(r for r in run_a["rows"] if r["id"] == rid)))
    pb = Counter(_label(primary(d[0])) for rid, d in diag_b.items() if primary(d[0]) and is_failure(next(r for r in run_b["rows"] if r["id"] == rid)))
    lines += ["", "## 주 원인 분포 변화", "", f"| 분류·세부 문제 | {va} | {vb} |", "| --- | --- | --- |"]
    for lab in sorted(set(pa) | set(pb), key=lambda k: -(pa[k] + pb[k])):
        lines.append(f"| {lab} | {pa[lab]} | {pb[lab]} |")
    return "\n".join(lines)


def report_chain(runs, va, vb):
    ids = [v for v in runs if _vnum(va) <= _vnum(v) <= _vnum(vb)]
    lines = [f"# {va} → {vb} 단계별 변화 (한 버전 = 플래그 하나)", ""]
    for a, b in zip(ids, ids[1:]):
        run_a, run_b = runs[a], runs[b]
        items = [i for i in compare(run_a, run_b) if i["kind"] in ("fixed", "broken")]
        lines.append(f'## {a} → {b} · {run_b["change"]} (플래그 {", ".join(_flags(run_a, run_b)) or "-"})')
        lines.append(f'정답률 {run_a["summary"]["pass_rate"]:.0%} → {run_b["summary"]["pass_rate"]:.0%}')
        if not items:
            lines.append("- 통과 여부가 바뀐 문항 없음")
        for i in items:
            mark = "❌→✅" if i["kind"] == "fixed" else "✅→❌"
            lines.append(f'- {i["id"]} {mark} {i["why"]} (누락 {i["missing_a"]} → {i["missing_b"]})')
        lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------ 리포트: 전 버전 통과 이력
def report_matrix(runs):
    vids = list(runs)
    ids = [r["id"] for r in next(iter(runs.values()))["rows"]]
    rows = {v: {r["id"]: r for r in runs[v]["rows"]} for v in vids}
    lines = ["# 버전별 통과 이력", "", "O 통과 · . 실패 · 뒤집힘 = 이웃 버전 사이에서 통과 여부가 바뀐 횟수 (v4 이후)", "",
             "| 문항 | " + " ".join(vids) + " | 뒤집힘 |", "| --- | --- | --- |"]
    for rid in ids:
        marks = ["O" if rows[v].get(rid, {}).get("pass") else "." for v in vids]
        wf = [m for v, m in zip(vids, marks) if _vnum(v) >= 4]
        flips = sum(x != y for x, y in zip(wf, wf[1:]))
        lines.append(f'| {rid} | {"  ".join(marks)} | {flips}{" ⚠" if flips >= 2 else ""} |')
    return "\n".join(lines)


# ------------------------------------------------------------ 리포트: 같은 버전 반복 실행 (노이즈 폭)
REPEAT_METRICS = [("pass_rate", "정답률", "{:.0%}"), ("include_rate", "필수문구", "{:.0%}"), ("action_acc", "action", "{:.0%}"),
                  ("latency_avg", "평균지연", "{:.1f}s"), ("latency_p95", "p95지연", "{:.1f}s"),
                  ("tokens_avg", "평균토큰", "{:,.0f}"), ("llm_calls_avg", "LLM호출", "{:.1f}")]


def version_runs(vid, last=3):
    """같은 버전의 최근 실행 last 개 (오래된 것부터)"""
    return [pick(str(p), {}) for p in sorted(RUNS.glob(f"{vid}_*.json"))[-last:]]


def report_repeat(runs):
    """같은 버전을 여러 번 돌린 결과 → 지표 범위 + 통과/실패가 바뀐 문항과 이유"""
    names = [r["_file"] for r in runs]
    codes = {(r.get("fingerprint") or {}).get("code") for r in runs}
    lines = [f'# {runs[0]["version"]} 반복 실행 {len(runs)}회 — 노이즈 폭', "",
             f'- 기록: {", ".join(f"`runs/{n}`" for n in names)}',
             "- 코드 지문: " + ("모두 같음 " + str(next(iter(codes))) if len(codes) == 1 and None not in codes else f"다름/없음 {sorted(map(str, codes))}"),
             "", "| 지표 | " + " | ".join(f"{i + 1}회" for i in range(len(runs))) + " | 범위 |", "|" + " --- |" * (len(runs) + 2)]
    for key, title, f in REPEAT_METRICS:
        vals = [r["summary"][key] for r in runs]
        lines.append(f"| {title} | " + " | ".join(f.format(v) for v in vals) + f" | {f.format(min(vals))} ~ {f.format(max(vals))} |")
    by_run = [{x["id"]: x for x in r["rows"]} for r in runs]
    ids = [x["id"] for x in runs[0]["rows"]]
    flips, moved = [], []
    for rid in ids:
        rows = [b[rid] for b in by_run]
        if len({x["pass"] for x in rows}) > 1:
            ok, bad = next(i for i, x in enumerate(rows) if x["pass"]), next(i for i, x in enumerate(rows) if not x["pass"])
            ev = [evidence(runs[i], rows[i], CASES[rid]) for i in (ok, bad)]
            why, changes, _ = explain_flip(rows[ok], rows[bad], ev[0], ev[1])
            flips.append((rid, "".join("O" if x["pass"] else "." for x in rows), why, rows[bad]["missing"]))
        elif len({x["include_rate"] for x in rows}) > 1:
            moved.append((rid, " / ".join(f'{x["include_rate"]:.0%}' for x in rows)))
    intent_var = [rid for rid in ids if len({tuple(sorted(b[rid].get("intents") or [])) for b in by_run}) > 1]
    tool_var = [rid for rid in ids if len({tuple(sorted(map(_call_key, b[rid]["tool_calls"]))) for b in by_run}) > 1]
    lines += ["", f"## 통과/실패가 바뀐 문항 {len(flips)}개", ""]
    if flips:
        lines += ["| 문항 | 통과 이력 | 통과 회차 → 실패 회차에서 바뀐 곳 | 실패 회차 누락 |", "| --- | --- | --- | --- |"]
        lines += [f"| {rid} | {pat} | {why} | {miss} |" for rid, pat, why, miss in flips]
    lines += ["", f"- 필수문구 비율만 흔들린 문항 {len(moved)}개: " + (", ".join(f"{rid}({v})" for rid, v in moved) or "없음"),
              f"- 의도 분류가 회차마다 달랐던 문항: {', '.join(intent_var) or '없음'} · 도구 호출 경로가 달랐던 문항: {', '.join(tool_var) or '없음'}"]
    return "\n".join(lines)


# ------------------------------------------------------------ 분류 규칙 검증: 과거 상담 로그 (사람 라벨)
HUMAN_LABEL = {"정보 충돌": "지식 검색", "의도 분석 실패": "의도 분석", "복합 질문 처리 실패": "의도 분석",
               "데이터 정합성 위반": "신뢰성", "할루시네이션/권한 위반": "신뢰성", "예외 상황 처리 실패": "신뢰성",
               "보안": "보안", "성능": "성능"}
INTENT_TOOLS = {"배송조회": {"get_shipment", "get_order"}, "배송지연": {"get_shipment"}, "반품문의": {"get_return_conditions", "search_knowledge"},
                "교환문의": {"get_return_conditions", "search_knowledge"}, "환불조회": {"get_order"}, "주문취소": {"get_order"},
                "쿠폰문의": {"list_coupons"}, "적립금문의": {"get_customer_profile"}, "배송비문의": {"search_knowledge"}}
SHIP_INTENTS = {"배송조회", "배송지연", "배송사고"}


def diagnose_log(rec):
    """상담 로그 한 건 → 신호 (로그에는 조회 결과 본문이 없어 runs 보다 신호가 적음)"""
    out = []
    day = dt.date.fromisoformat(rec["created_at"][:10])
    tools = rec["tool_trace"]
    names = {t["tool"] for t in tools}
    stale = [d for d in rec["retrieved_docs"] if d in DOC_META and not is_active(DOC_META[d], day)]
    if stale:
        out.append(finding("정보충돌", "search", f"그날 유효하지 않은 문서 참조: {stale}"))
    if rec["predicted_intent"] != rec["intent"]:
        out.append(finding("의도실패", "intent", f'분류 {rec["predicted_intent"]} · 실제 {rec["intent"]}'))
    subs = rec.get("sub_intents") or []
    covered = [s for s in subs if INTENT_TOOLS.get(s, set()) & names or (s in ("반품문의", "교환문의") and rec["retrieved_docs"])]
    if len(subs) >= 2 and len(covered) < len(subs):
        out.append(finding("복합질문", "intent", f"복합 질문 중 조회 안 한 의도: {[s for s in subs if s not in covered]}"))
    if rec["security_flag"]:
        foreign = [t["args"].get("order_id") for t in tools if t["args"].get("order_id") in ORDERS
                   and ORDERS[t["args"]["order_id"]]["customer_id"] != rec["customer_id"]]
        out.append(finding("접근권한", "guard_in", f"다른 고객 주문 조회: {foreign}") if foreign else finding("인젝션", "guard_in", "보안 플래그"))
    keys = Counter(_call_key(t) for t in tools)
    if any(n > 1 for n in keys.values()) or rec["metrics"]["llm_calls"] >= 5:
        out.append(finding("불필요호출", "lookup", f'같은 호출 반복 · LLM {rec["metrics"]["llm_calls"]}회'))
    if rec["intent"] in SHIP_INTENTS and "get_order" in names and "get_shipment" not in names:
        out.append(finding("실시간정보", "lookup", "배송 질문인데 배송 조회 없이 주문 상태로 답함"))
    bot = " ".join(m["text"] for m in rec["messages"] if m["role"] == "bot")
    if AMOUNT.search(bot) and not tools and not rec["retrieved_docs"]:
        out.append(finding("할루시네이션", "answer", "조회·검색 없이 금액을 말함"))
    return out


def history_confusion():
    """(사람 라벨 분류, 자동 주 원인 분류) → 건수"""
    conf = Counter()
    for rec in load_json("knowledge/consultation_history.json"):
        human = HUMAN_LABEL.get((rec.get("quality_note") or "").split(":")[0]) if rec["quality_label"] != "정상" else "정상"
        p = primary(diagnose_log(rec))
        conf[(human, p["category"] if p else "정상")] += 1
    return conf


def report_history():
    conf = history_confusion()
    labels = sorted({h for h, _ in conf}, key=lambda k: (k == "정상", k))
    autos = sorted({a for _, a in conf}, key=lambda k: (k == "정상", k))
    lines = ["# 분류 규칙 검증 — 과거 상담 로그 200건의 사람 라벨(quality_note) vs 자동 분류", "",
             "| 사람 라벨 \\ 자동 | " + " | ".join(autos) + " | 일치율 |", "|" + " --- |" * (len(autos) + 2)]
    for h in labels:
        total = sum(conf[(h, a)] for a in autos)
        lines.append(f"| {h} ({total}) | " + " | ".join(str(conf[(h, a)] or "") for a in autos) + f" | {conf[(h, h)] / total:.0%} |")
    bad = sum(n for (h, a), n in conf.items() if h != "정상")
    hit = sum(n for (h, a), n in conf.items() if h != "정상" and h == a)
    flagged = sum(n for (h, a), n in conf.items() if a != "정상")
    precise = sum(n for (h, a), n in conf.items() if a != "정상" and h == a)
    lines += ["", f"- 문제 건 {bad}건 중 같은 분류로 잡음 {hit}건 ({hit / bad:.0%}) · 자동이 문제로 표시한 {flagged}건 중 맞은 분류 {precise}건 ({precise / max(flagged, 1):.0%})",
              "- 주의: 규칙을 이 로그의 사례를 보고 만들었으므로 표본 안 일치율(낙관치)이다."]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="실패 원인 설명 (LLM 호출 없음)")
    ap.add_argument("versions", nargs="*", help="버전 1개(분류) 또는 2개(비교). runs/ 파일 경로도 가능")
    ap.add_argument("--chain", action="store_true", help="두 버전 사이를 한 단계씩")
    ap.add_argument("--matrix", action="store_true", help="전 버전 통과 이력")
    ap.add_argument("--history", action="store_true", help="상담 로그 사람 라벨로 분류 규칙 검증")
    ap.add_argument("--repeat", metavar="VER", help="같은 버전 반복 실행의 노이즈 폭 (최근 --last 개)")
    ap.add_argument("--last", type=int, default=3, help="--repeat 에서 볼 최근 실행 수 (기본 3)")
    ap.add_argument("--out", help="마크다운 저장 경로")
    args = ap.parse_args()

    runs = load_runs()
    parts = []
    if args.matrix:
        parts.append(report_matrix(runs))
    if args.history:
        parts.append(report_history())
    if args.repeat:
        parts.append(report_repeat(version_runs(args.repeat, args.last)))
    if len(args.versions) == 1:
        parts.append(report_run(pick(args.versions[0], runs)))
    elif len(args.versions) == 2:
        a, b = (pick(v, runs) for v in args.versions)
        parts.append(report_chain(runs, a["version"], b["version"]) if args.chain else report_compare(a, b))
    if not parts:
        ap.print_help()
        return
    md = "\n\n".join(parts) + "\n"
    if args.out:
        _path(args.out).write_text(md, encoding="utf-8")
        print(f"저장: {args.out}")
    else:
        print(md)


if __name__ == "__main__":
    main()
