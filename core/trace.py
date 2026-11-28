"""단계(span) 기반 트레이스 — 잘못된 답변이 '어느 단계에서 · 무엇을 근거로' 나왔는지 남김

    tracer = Tracer(res, enabled=opts.get("tracing"))
    with tracer.span("의도 분석", input=query) as s:
        intents, picked = classify(res, query, history, all_orders)
        s.decide(intents, reason="json_schema 다중 라벨 분류", by="llm")
        s.output(intents)
    res.spans = tracer.export()          # Result.spans (JSON) — 채점 행에 그대로 들어감

- 기존 res.trace(문자열 리스트)는 그대로 둔다. span 안의 판단은 '[단계] 판단: ... — 이유 (근거: ...)' 한 줄로
  res.trace 에도 들어간다. span 안에서 기존 코드가 res.trace.append(...) 한 줄은 그 span 의 note 로 묶인다.
- LLM 호출 수·토큰, 도구 호출, 본 문서는 span 시작/끝의 res 값 차이로 자동 집계한다 (core/llm.py 수정 없이 동작).
  LLM 호출 한 번 단위의 토큰·지연은 core/llm.py 가 res.tracer.record_llm() 으로 남긴다.
- enabled=False 면 구조화 데이터는 모으지 않고 res.trace 한 줄만 남긴다 (답변·채점에 영향 없음).
"""
import datetime as dt
import hashlib
import json
import pathlib
import re
import time

TRACE_VERSION = 1

# (id, 이름) — 파이프라인 순서. 프론트 타임라인의 행 순서이자 '첫 이탈 단계' 판정 순서 (systems/workflow.py 의 span 경계와 같음)
STAGES = [
    ("guard_in", "입력 가드"),      # 6 보안
    ("intent", "의도 분석"),        # 2 의도
    ("target", "대상 확정"),        # 3 연동
    ("lookup", "조회"),             # 3 연동
    ("rules", "규칙 판단"),         # 4 실행
    ("escalate", "에스컬레이션"),   # 5 신뢰성 (v7 escalation_rules)
    ("search", "검색"),             # 1 지식 검색
    ("answer", "답변"),             # LLM (7 성능이 프롬프트 다듬기)
    ("verify", "검증"),             # 5 신뢰성 (v8 answer_check)
    ("guard_out", "출력 가드"),     # 6 보안 (맨 마지막, C6)
]
STAGE_NAME = dict(STAGES)
STAGE_ID = {name: sid for sid, name in STAGES} | {"가드": "guard_in", "guard": "guard_in"}  # 옛 이름
STAGE_ORDER = {sid: i for i, (sid, _) in enumerate(STAGES)}

_RECORD = re.compile(r"^(ORD-\d{8}-\d{4}|C\d{4}|P\d{3})$")         # 데이터 레코드 ID (주문·고객·상품)
_DOC = re.compile(r"^([A-Z]{2,5}-\d{2,4})(?:\s+(.+))?$")            # 정책 문서 ID (+ 조항: 'MAN-001 E06')
PREVIEW = 160  # 입력·출력 요약 길이


def stage_of(name):
    """'의도 분석' 또는 'intent' → 'intent'. 목록에 없으면 'other'"""
    if name in STAGE_NAME:
        return name
    return STAGE_ID.get(name, "other")


def brief(value, limit=PREVIEW):
    """입력·출력을 짧은 문자열로 (주문 목록은 주문번호만)"""
    if value is None:
        return None
    if isinstance(value, list) and value and all(isinstance(v, dict) and "order_id" in v for v in value):
        value = [v["order_id"] for v in value]
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def basis_item(b):
    """근거 하나를 {type, ref, value?} 로. 문서 ID → doc, 주문·상품·고객 ID → record, 'a.b=값' → field"""
    if isinstance(b, dict):
        return {"type": b.get("type", "field"), **b}
    if isinstance(b, (tuple, list)) and len(b) == 2:
        return {"type": "field", "ref": str(b[0]), "value": b[1]}
    s = str(b).strip()
    if _RECORD.match(s):
        return {"type": "record", "ref": s}
    m = _DOC.match(s)
    if m:
        return {"type": "doc", "ref": m.group(1), **({"detail": m.group(2)} if m.group(2) else {})}
    if "=" in s:
        ref, value = s.split("=", 1)
        return {"type": "field", "ref": ref.strip(), "value": value.strip()}
    return {"type": "field" if re.fullmatch(r"[\w.\[\]]+", s) else "note", "ref": s}


def basis_text(item):
    ref = item["ref"] + (f' {item["detail"]}' if item.get("detail") else "")
    return f'{ref}={item["value"]}' if "value" in item else ref


def decision_line(stage_name, what, reason="", basis=(), by="code", intervened=False):
    """사람이 읽는 한 줄: '[대상 확정] 판단: ORD-… — 진행 중 주문 (근거: orders.status=배송중)'
    흐름을 바꾼 판단은 '판단' 대신 '개입' (예: '[검증] 개입: 재작성 — …')"""
    who = "(LLM)" if by == "llm" else ""
    shown = what if isinstance(what, str) else json.dumps(what, ensure_ascii=False, default=str)
    line = f"[{stage_name}] {'개입' if intervened else '판단'}{who}: {shown}"
    if reason:
        line += f" — {reason}"
    if basis:
        line += f' (근거: {" · ".join(basis_text(b) for b in basis)})'
    return line


class Span:
    """한 단계. with 블록으로 쓰고, 안에서 decide/note/output/warn 을 부른다"""

    def __init__(self, tracer, name, input=None, parent=None):
        self.tracer, self.name, self.stage = tracer, name, stage_of(name)
        self.stage_name = STAGE_NAME.get(self.stage, name)
        self.data = {"id": None, "stage": self.stage, "name": self.stage_name, "parent": parent,
                     "start_ms": None, "end_ms": None, "duration_ms": None, "status": "ok",
                     "input": brief(input), "output": None, "decisions": [], "notes": [],
                     "llm": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "items": []},
                     "tools": [], "docs": [], "error": None}

    # ------------------------------------------------------------ 기록 API
    def decide(self, what, reason="", basis=(), by="code", intervened=False):
        """판단 + 이유 + 근거. by: 'code'(결정론 로직) / 'llm'"""
        if isinstance(what, list) and what and all(isinstance(v, dict) and "order_id" in v for v in what):
            what = [v["order_id"] for v in what]
        items = [basis_item(b) for b in (basis or [])]
        self.data["decisions"].append({"what": what, "reason": reason, "basis": items, "by": by, "intervened": intervened})
        self.tracer._write(decision_line(self.stage_name, what, reason, items, by, intervened))
        return self

    def intervene(self, what, reason="", basis=(), by="code"):
        """흐름을 바꾼 판단 (재작성 · 차단 · 상담원 연결 · LLM 결과 덮어쓰기).
        버전 비교에서 '이 단계가 개입했다'로 잡히고, 화면에서 강조된다 (status 는 그대로: 개입은 이상이 아님)"""
        return self.decide(what, reason, basis, by, intervened=True)

    def decide_all(self, items):
        """다른 영역 모듈이 돌려준 판단 목록을 한 번에: (무엇, 이유[, 누가[, 개입 여부[, 근거]]]) 튜플들"""
        defaults = (None, "", "code", False, ())
        for item in items or []:
            what, reason, by, intervened, basis = (tuple(item) + defaults[len(item):])[:5]
            self.decide(what, reason, basis, by, intervened)
        return self

    def note(self, text):
        self.data["notes"].append(text)
        self.tracer._write(f"[{self.stage_name}] {text}")
        return self

    def warn(self, text):
        """이상 징후 (도구 실패, 재작성 발생 등). status 를 warn 으로"""
        if self.data["status"] == "ok":
            self.data["status"] = "warn"
        return self.note(f"주의: {text}")

    def output(self, value):
        self.data["output"] = brief(value)
        return self

    # ------------------------------------------------------------ with 블록
    def __enter__(self):
        self.tracer._enter(self)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.data["status"], self.data["error"] = "error", f"{exc_type.__name__}: {exc}"
        self.tracer._exit(self)
        return False  # 예외는 그대로 올려 보냄 (동작을 바꾸지 않음)


class NullSpan(Span):
    """tracing 이 꺼졌을 때: res.trace 한 줄만 남기고 나머지는 버림"""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class Tracer:
    def __init__(self, res=None, enabled=True, clock=time.perf_counter, capture_io=False):
        self.res, self.enabled, self.clock, self.capture_io = res, bool(enabled), clock, capture_io
        self.spans, self._stack, self._owned = [], [], set()
        self._t0 = clock()
        self.started_at = dt.datetime.now().astimezone().isoformat(timespec="milliseconds")
        if res is not None:
            res.tracer = self  # core/llm.py 가 getattr(res, "tracer") 로 찾음 (제안서 diff)

    def span(self, name, input=None):
        if not self.enabled:
            return NullSpan(self, name, input)
        parent = self._stack[-1].data["id"] if self._stack else None
        return Span(self, name, input, parent)

    @property
    def current(self):
        return self._stack[-1] if self._stack else None

    def _ms(self):
        return round((self.clock() - self._t0) * 1000, 1)

    def _write(self, line):
        """res.trace 에 한 줄 (기존 형식 호환). span 이 쓴 줄은 note 중복 수집에서 제외"""
        if self.res is None:
            return
        self._owned.add(len(self.res.trace))
        self.res.trace.append(line)

    def _snapshot(self):
        r = self.res
        if r is None:
            return None
        return (r.llm_calls, r.prompt_tokens, r.completion_tokens, len(r.tool_calls), len(r.docs), len(r.trace))

    def _enter(self, span):
        span.data["id"] = f"s{len(self.spans) + 1}"
        span.data["start_ms"] = self._ms()
        span._snap = self._snapshot()
        self.spans.append(span.data)
        self._stack.append(span)

    def _exit(self, span):
        d = span.data
        d["end_ms"] = self._ms()
        d["duration_ms"] = round(d["end_ms"] - d["start_ms"], 1)
        if self._stack and self._stack[-1] is span:
            self._stack.pop()
        if span._snap is None:
            return
        calls, pt, ct, n_tools, n_docs, n_trace = span._snap
        r = self.res
        d["llm"].update(calls=r.llm_calls - calls, prompt_tokens=r.prompt_tokens - pt,
                        completion_tokens=r.completion_tokens - ct)
        d["tools"] = [tool_summary(t) for t in r.tool_calls[n_tools:]]
        if any(not t["ok"] for t in d["tools"]) and d["status"] == "ok":
            d["status"] = "warn"
        d["docs"] = list(dict.fromkeys(m.get("doc_id") for m in r.docs[n_docs:] if m.get("doc_id")))
        legacy = [i for i in range(n_trace, len(r.trace)) if i not in self._owned]
        d["notes"] += [r.trace[i] for i in legacy]  # 기존 코드가 span 안에서 남긴 줄
        self._owned.update(legacy)

    # ------------------------------------------------------------ LLM 호출 단위 기록 (core/llm.py 에서 호출)
    def record_llm(self, prompt_tokens=0, completion_tokens=0, ms=None, purpose=None, model=None,
                   messages=None, output=None):
        span = self.current
        if not self.enabled or span is None:
            return
        item = {"purpose": purpose or span.stage_name, "model": model, "prompt_tokens": prompt_tokens or 0,
                "completion_tokens": completion_tokens or 0, "ms": None if ms is None else round(ms, 1)}
        if self.capture_io:  # 전체 프롬프트·응답은 runs/traces/*.jsonl 용 (행에는 넣지 않음)
            item["messages"], item["output"] = messages, output
        span.data["llm"]["items"].append(item)

    # ------------------------------------------------------------ 내보내기
    def export(self, include_io=False):
        """JSON 직렬화 가능한 dict. tracing 이 꺼져 있으면 None"""
        if not self.enabled:
            return None
        spans = json.loads(json.dumps(self.spans, ensure_ascii=False, default=str))
        if not include_io:
            for s in spans:
                for item in s["llm"]["items"]:
                    item.pop("messages", None), item.pop("output", None)
        top = [s for s in spans if s["parent"] is None]
        out = {"trace_version": TRACE_VERSION, "started_at": self.started_at, "total_ms": self._ms(),
               "spans": spans,
               "totals": {"spans_ms": round(sum(s["duration_ms"] or 0 for s in top), 1),
                          "llm_calls": sum(s["llm"]["calls"] for s in top),
                          "prompt_tokens": sum(s["llm"]["prompt_tokens"] for s in top),
                          "completion_tokens": sum(s["llm"]["completion_tokens"] for s in top)}}
        if self.res is not None:  # span 밖에서 일어난 LLM 호출이 있으면 드러나게
            out["totals"]["llm_calls_outside_spans"] = self.res.llm_calls - out["totals"]["llm_calls"]
        return out

    def lines(self):
        """사람이 읽는 요약 (CLI·로그용): 단계 · 소요 · LLM · 판단"""
        out = []
        for s in self.spans:
            indent = "  " if s["parent"] else ""
            llm = f' · LLM {s["llm"]["calls"]}회 {s["llm"]["prompt_tokens"]}+{s["llm"]["completion_tokens"]}tok' if s["llm"]["calls"] else ""
            mark = {"ok": "", "warn": " ⚠", "error": " ✖"}[s["status"]]
            out.append(f'{indent}{s["name"]} {s["duration_ms"]}ms{llm}{mark}')
            for d in s["decisions"]:
                line = decision_line(s["name"], d["what"], d["reason"], d["basis"], d["by"], d.get("intervened"))
                out.append(indent + "  └ " + line.split("] ", 1)[1])
        return out


def code_fingerprint(root=None, patterns=("systems/*.py", "core/*.py")):
    """실행 당시 코드 지문 (파일별 sha1 앞 10자리). runs/*.json 에 남기면
    '같은 입력 → 다른 답변'이 비결정성인지, 실행 사이 프롬프트·코드 수정인지 가를 수 있다"""
    root = pathlib.Path(root) if root else pathlib.Path(__file__).resolve().parents[1]
    files = {p.relative_to(root).as_posix(): hashlib.sha1(p.read_bytes()).hexdigest()[:10]
             for pat in patterns for p in sorted(root.glob(pat))}
    return {"code": hashlib.sha1(json.dumps(files, sort_keys=True).encode()).hexdigest()[:10], "files": files}


def tool_summary(call):
    """도구 호출 기록 → {tool, args, ok, error?} (결과 본문은 넣지 않음: 크기)"""
    result = call.get("result")
    err = result.get("error") if isinstance(result, dict) else None
    args = {k: v for k, v in call.get("args", {}).items() if k != "summary"}
    return {"tool": call["tool"], "args": args, "ok": err is None, **({"error": err} if err else {})}


# ------------------------------------------------------------ 기존 runs/*.json 의 trace 문자열 → span (시각 없음)
# 지금 workflow 가 남기는 줄의 머리말 → 단계. 새 형식 '[단계] ...' 줄은 그대로 그 단계로 감
LEGACY_PREFIX = [
    ("가리킨 대상:", "intent"), ("재매칭:", "intent"), ("의도:", "intent"),
    ("대상 주문:", "target"), ("에스컬레이션:", "escalate"),
    ("검증", "verify"), ("재작성 후 누락:", "verify"),
    # 1단계 영역 모듈이 남기는 줄 (span 밖에서 남겼을 때도 단계로 묶이게)
    ("의도v2", "intent"), ("보안·출력", "guard_out"), ("보안·", "guard_in"), ("검색 ", "search"), ("보조 FAQ:", "search"),
]
# 이 머리말 줄이 있으면 그 단계가 흐름을 바꾼 것 (= 새 형식의 '개입'). '검증: … 누락 []' 처럼 통과만 한 줄은 아님
LEGACY_ACTING = [("재매칭:", "intent"), ("에스컬레이션:", "escalate"), ("재작성 후 누락:", "verify")]


def acting_stages(trace_lines):
    """흐름을 바꾼 단계 집합 — 옛 형식 머리말 + 새 형식 '[단계] 개입' 줄"""
    found = set()
    for line in trace_lines or []:
        m = re.match(r"^\[([^\]]+)\]\s*개입", line)
        if m:
            found.add(stage_of(m.group(1)))
        else:
            found |= {s for p, s in LEGACY_ACTING if line.startswith(p)}
    return found
TOOL_STAGE = {"list_orders": "target", "search_knowledge": "search", "escalate_to_agent": "escalate"}


def legacy_spans(trace_lines, tool_calls=()):
    """시각 정보가 없는 옛 기록으로도 파이프라인 뷰를 그릴 수 있게 단계별로 묶음 (start_ms 등은 None)"""
    by_stage = {}
    for line in trace_lines or []:
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", line)
        if m:
            sid, text = stage_of(m.group(1)), m.group(2)
        else:
            sid = next((s for p, s in LEGACY_PREFIX if line.startswith(p)), "other")
            text = line
        by_stage.setdefault(sid, {"notes": [], "tools": []})["notes"].append(text)
    for call in tool_calls or []:
        sid = TOOL_STAGE.get(call["tool"], "lookup")
        by_stage.setdefault(sid, {"notes": [], "tools": []})["tools"].append(tool_summary(call))
    order = [sid for sid, _ in STAGES] + ["other"]
    return [{"id": f"s{i + 1}", "stage": sid, "name": STAGE_NAME.get(sid, "기타"), "parent": None,
             "start_ms": None, "end_ms": None, "duration_ms": None, "status": "ok", "input": None, "output": None,
             "decisions": [], "notes": by_stage[sid]["notes"], "tools": by_stage[sid]["tools"], "docs": [],
             "llm": {"calls": None, "prompt_tokens": None, "completion_tokens": None, "items": []}, "error": None}
            for i, sid in enumerate(s for s in order if s in by_stage)]
