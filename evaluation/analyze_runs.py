"""실행 기록 분석 — 최종 보고서용 통계·CSV·표 (LLM 호출 0)

uv run python -m evaluation.analyze_runs                 # runs/ 전체 → outputs/report/
uv run python -m evaluation.analyze_runs --out 폴더      # 다른 곳에 저장

버전이 추가되면 다시 돌리기만 하면 갱신된다.
- 버전 목록·기각 여부: systems/__init__.py 의 STEPS (제목에 '기각' 또는 플래그 값 False → 기각 버전)
- 실행 기록의 제외/별도 표시: 자동 규칙(에러·부분 실행·다른 평가셋) + 아래 RUN_NOTES(근거 문서 인용)
- 결과: stats.json (전부) · *.csv (차트용) · analysis.md (발표용 표)
"""
import argparse
import ast
import csv
import datetime as dt
import json
import math
import re
import statistics
from collections import Counter, defaultdict

from core.data import ROOT, load_eval
from core.trace import STAGE_NAME, STAGES
from evaluation.explain_failures import (CASES, TAXONOMY, UPSTREAM, diagnose, evidence, explain_flip, is_failure, primary,
                                         stage_decisions)

RUNS = ROOT / "runs"
SECURITY = RUNS / "security_cases"
SEMANTIC = ROOT / "outputs" / "report" / "semantic" / "summary.json"  # evaluation/semantic_judge.py 결과 (있을 때만)


def load_semantic():
    """버전 → 의미 기준 채점 요약 (대표 실행 1개 기준). 파일이 없으면 빈 dict"""
    if not SEMANTIC.exists():
        return {}
    return json.loads(SEMANTIC.read_text(encoding="utf-8")).get("versions", {})
OUT = ROOT / "outputs" / "report"
RUN_FILE = re.compile(r"^(v\d+)_(\d{8}-\d{6})\.json$")

# 점수판 밖에 있는 실행 기록 (버전, 설명)
EXTRA_RUNS = [("outputs/intent_mode_labels_*.json", "v13", "labels 모드 1회차 — 점수판 밖 기록 (02_의도분석.md 통합 결과)")]

# 실행 기록 주석: 파일 → (종류, 이유, 근거). superseded = 수정 전 설정(집계 제외) · variant = 기각된 대안 설정(집계 제외, 기각 표에 표시)
# info = 집계에 넣되 메모만. 새 버전의 재측정·기각 설정은 여기에 한 줄 추가하면 된다.
RUN_NOTES = {
    "v8_20261127-155117.json": ("info", "통합 0단계 전 실행(트레이스 없음) — 동작 동일 확인", "08_운영.md 12절"),
    "v9_20261127-173645.json": ("variant", "clean_doc 압축 + '조회 결과에 없는 정보 금지' 규칙을 함께 넣은 1차 설정 — 필수문구 59%(−11%p)로 2차에서 뺌",
                                "06_보안.md 통합 결과"),
    "v10_20261127-180014.json": ("superseded", "수정 전 1차 — 취소 문항 배송 원문이 검증 대상이 돼 재작성 증가 (11-3 ①②)", "03_시스템연동.md 11-3"),
    "v10_20261127-180715.json": ("superseded", "수정 전 2차 — PUB-006 금지위반 (11-3 ③ 수정 전)", "03_시스템연동.md 11-3"),
    "v11_20261127-194959.json": ("superseded", "수정 전 1차 — RULES_PROMPT 일반화·원자 표기 문제 (11-3 ①②③)", "04_시스템실행.md 11-3"),
    "v13_20261127-204607.json": ("variant", "intent_mode=routed (라우터 + 근거·요청/맥락) — p95 12.2s 상한 초과로 기각", "02_의도분석.md 통합 결과 · 조정기록 C8"),
    "v14_20261127-211310.json": ("info", "v15 코드가 들어오기 전 지문 — 동작 같음, 3회 반복으로 집계", "00_메인_조정기록.md C16"),
    "v15_20261127-213943.json": ("info", "문서 압축(clean_doc)을 뺀 재측정 — 결과 같음", "07_성능.md 11-2"),
    "v16_20261127-224046.json": ("superseded", "수정 전 1차 — '결론 문장을 그대로 쓰라' 지시 때문에 답변이 가능·불가 판정을 빠뜨림(PUB-007·019 깨짐) → "
                                 "'판정을 먼저 말하고 근거로 결론 문장을 덧붙인다'로 고친 2차가 유효", "04_시스템실행.md 12절"),
    "v18_20261127-233359.json": ("superseded", "FAQ 캐시 미작동(get_cache lru_cache 키 불일치 → 30문항 모두 '준비 안 됨') — 프롬프트가 v17 과 같은 사실상 v17 재실행(노이즈 표본 83%↔80%)",
                                 "07_성능.md 13절"),
    "v19_20261128-001851.json": ("variant", "질의 임베딩을 검색 단계에서 동기 인코딩(평균 +1.0s) — 최종본은 의도 분석과 겹쳐 미리 계산(prefetch). 순위·프롬프트는 같아 정답 표본으로는 유효",
                                 "01_지식검색.md 13절"),
    "v19_20261128-002423.json": ("superseded", "실행 도중 workflow.py 에 prefetch 를 넣어 모듈 불일치(dense_prefetch 없음) → 29문항 에러. 무효", "01_지식검색.md 13절"),
    "v20_20261128-010729.json": ("variant", "faq_style 1차 설정(예시 최대 2개·표기 우선 지시 없음) — 정답률 70%(−3)·1차정답률 60%: 예시 말투가 상태 표기·정책 절차를 덮어씀 → 2차 설정으로 재측정",
                                 "02_의도분석.md 13절"),
    "v20_20261128-012031.json": ("info", "faq_style 2차 설정(예시 1개·표기·조건 우선 지시) — 정답률 77%·1차정답률 60%(v19 63%)·필수문구 90%(92%)·p95 13.0s → 측정 후 기각, 플래그 끔",
                                 "02_의도분석.md 13절"),
    "v21_20261128-014617.json": ("superseded", "수정 전 설정 — 환불조회도 기본 대상 규칙(환불 기록 최근 주문)으로 템플릿 적용 → 보안셋 SEC-010(일반 방법 질문) 오분기. "
                                 "'고객이 대상을 가리킨 경우만'(pointed) 조건 추가 전. 공개셋 결과는 80%·템플릿 8문항으로 같음", "04_시스템실행.md 14절"),
    "v21_20261128-015214.json": ("superseded", "(보안셋) 수정 전 설정 — SEC-010 '환불 신청하면 제일 빨리 처리되는 방법'에 환불 현황 템플릿 답변(오분기 발견 실행). "
                                 "pointed 조건 추가 후 02:11 재실행이 유효", "04_시스템실행.md 14절"),
    "v22_20261128-054905.json": ("info", "정확도 지표는 유효. 지연은 측정 중 다른 실험(chunking_experiment doc2query, 05:42 시작)이 같은 LLM 서버를 써서 오염 — "
                                 "토큰·LLM 호출 수는 v21 과 같고(3,244 · 1.7) 문항 지연 중앙값 차이 +0.19s, PUB-013·020 만 완성 토큰 같은데 +5~8s. "
                                 "뒤이은 보안셋 실행은 터널 장애(000)로 중단·파일 없음", "05_신뢰성.md 13절"),
}

# 실행 기록이 없는 설계 단계 기각 (수치는 근거 문서 인용)
DESIGN_REJECTED = [
    {"실험": "임베딩 검색 (1 지식 검색)", "단계": "설계·개발 세트", "수치": "이득이 의도·데이터 신호에 흡수 · 모델 로딩 53~297s",
     "기각 사유": "정확도 이득 없음 대비 로딩 비용", "근거": "00_메인_조정기록.md 1절 · 01_지식검색.md"},
    {"실험": "의도 분석 always 모드 (라우터 끔, 2 의도)", "단계": "개발 세트 200건", "수치": "분류 지연 0.87→1.91s, 정확도 197/200 (라우터와 같음)",
     "기각 사유": "같은 정확도에 지연 2배", "근거": "02_의도분석.md F안"},
    {"실험": "get_product 도구 노출 (3 연동)", "단계": "설계", "수치": "-", "기각 사유": "규칙 코드가 상품 데이터를 직접 읽으면 충분, LLM 도구가 늘면 추가호출만 증가",
     "근거": "00_메인_조정기록.md C9"},
]

# 버전별 지표 (summary 키, 제목, 형식)
METRICS = [
    ("pass_rate", "정답률", "pct"), ("draft_pass_rate", "1차정답률", "pct"), ("patched_rate", "보정률", "pct"),
    ("include_rate", "필수문구", "pct"), ("action_acc", "action", "pct"), ("tool_recall", "도구재현", "pct"),
    ("intent_acc", "의도", "pct"), ("ref_recall", "참고문서", "pct"), ("unapproved_cases", "비승인노출", "int"),
    ("risk_cases", "위험문장", "int"), ("latency_avg", "평균지연", "sec"), ("latency_p95", "p95지연", "sec"),
    ("tokens_avg", "평균토큰", "int"), ("llm_calls_avg", "LLM호출", "f1"),
]
UPSTREAM_STAGES = {"입력 가드", "대상 확정", "조회", "규칙 판단", "에스컬레이션", "검색"}


# ------------------------------------------------------------ 표기
def fmt(v, kind):
    if v is None:
        return "-"
    return {"pct": f"{v:.0%}", "int": f"{v:,.0f}", "f1": f"{v:.1f}", "sec": f"{v:.1f}s", "pp": f"{v:+.0f}%p",
            "q": f"{v:+.1f}".rstrip("0").rstrip(".") if v != int(v) else f"{v:+.0f}", "dsec": f"{v:+.1f}s", "dpct": f"{v:+.0%}"}[kind]


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def cell(st, key, kind):
    """평균 (회차가 여럿이면 [최소~최대])"""
    m = st["mean"].get(key)
    if m is None:
        return "-"
    lo, hi = st["min"][key], st["max"][key]
    if st["n_runs"] > 1 and fmt(lo, kind) != fmt(hi, kind):
        return f"{fmt(m, kind)} [{fmt(lo, kind)}~{fmt(hi, kind)}]"
    return fmt(m, kind)


def sem_cell(x):
    return "-" if not x or x.get("semantic_pass_rate") is None else f'{x["semantic_pass_rate"]:.0%}'


def short(text, n=200):
    t = re.sub(r"\s+", " ", text or "").strip()
    return t if len(t) <= n else t[:n] + "…"


def md_table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in r) + " |" for r in rows]
    return "\n".join(out)


def write_csv(path, rows, fields=None):
    fields = fields or (list(rows[0]) if rows else [])
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


# ------------------------------------------------------------ 버전 · 실행 기록
def vnum(vid):
    m = re.match(r"v(\d+)", vid)
    return int(m.group(1)) if m else 999


def load_versions(runs):
    """STEPS 를 코드 실행 없이 읽음 (systems 를 import 하면 LLM 클라이언트가 같이 올라옴)"""
    tree = ast.parse((ROOT / "systems" / "__init__.py").read_text(encoding="utf-8"))
    steps = next(ast.literal_eval(n.value) for n in tree.body
                 if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "STEPS" for t in n.targets))
    v0 = next((r for r in runs if r["version"] == "v0"), {})
    out = [{"id": "v0", "title": v0.get("title", "Naive RAG"), "change": v0.get("change", "베이스라인 A"), "flags": {},
            "rejected": False, "baseline_kind": "베이스라인 A"}]
    for vid, title, change, flags in steps:
        rejected = "기각" in title or any(v is False for v in flags.values())
        out.append({"id": vid, "title": title, "change": change, "flags": flags, "rejected": rejected,
                    "baseline_kind": "베이스라인 B" if vid == "v1" else None})
    return out


def load_runs(n_cases):
    runs = []
    for p in sorted(RUNS.glob("v*_*.json")):
        if RUN_FILE.match(p.name):
            d = json.loads(p.read_text(encoding="utf-8"))
            d["_name"], d["_file"] = p.name, f"runs/{p.name}"
            runs.append(d)
    for pattern, vid, note in EXTRA_RUNS:
        for p in sorted(ROOT.glob(pattern)):
            d = json.loads(p.read_text(encoding="utf-8"))
            d["version"], d["_name"], d["_file"], d["_extra"] = vid, p.name, p.relative_to(ROOT).as_posix(), note
            d.setdefault("title", "")
            runs.append(d)
    for d in runs:
        d["_status"], d["_reason"], d["_source"] = classify_run(d, n_cases)
    return sorted(runs, key=lambda d: (vnum(d["version"]), d.get("run_at") or d["_name"]))


def classify_run(d, n_cases):
    """(상태, 이유, 근거) — valid 만 버전 통계에 들어감"""
    s = d["summary"]
    if d.get("case_set") not in (None, "eval_public"):
        return "other_set", f'다른 평가셋 ({d.get("case_set")})', "case_set"
    if s.get("n") != n_cases:
        return "excluded", f'부분 실행 ({s.get("n")}/{n_cases}문항)', "자동 규칙"
    if s.get("errors"):
        return "excluded", f'에러 {s["errors"]}건', "자동 규칙"
    if d["_name"] in RUN_NOTES:
        kind, reason, src = RUN_NOTES[d["_name"]]
        return {"superseded": "excluded", "variant": "variant", "info": "valid"}[kind], reason, src
    if d.get("_extra"):
        return "valid", d["_extra"], d["_file"]
    return "valid", "", ""


def version_stats(vruns):
    st = {"n_runs": len(vruns), "files": [r["_file"] for r in vruns], "mean": {}, "min": {}, "max": {}}
    for key, _, _ in METRICS + [("patch_only", "", "")]:
        vals = [r["summary"].get(key) if key != "patch_only" else patch_only(r) for r in vruns]
        vals = [v for v in vals if v is not None]
        st["mean"][key] = statistics.mean(vals) if vals else None
        st["min"][key] = min(vals) if vals else None
        st["max"][key] = max(vals) if vals else None
    return st


def patch_only(run):
    """1차 답변은 실패했는데 코드 보정으로 통과한 문항 수 (C13). 1차 기록이 없는 실행은 None"""
    rows = run["rows"]
    if all(r.get("draft_pass") is None for r in rows):
        return None
    return sum(bool(r["pass"]) and r.get("draft_pass") is False for r in rows)


# ------------------------------------------------------------ 노이즈 · 유의미한 변화
def ceil_to(x, step):
    return math.ceil(x / step - 1e-9) * step


def noise_and_thresholds(by_version, n_cases):
    """같은 설정을 3회 이상 돌린 버전에서 흔들림 폭을 재고, 그보다 큰 변화만 '유의미'로 본다"""
    rows = []
    for vid, vruns in by_version.items():
        if len(vruns) < 3:
            continue
        passes = [round(r["summary"]["pass_rate"] * n_cases) for r in vruns]
        lat = [r["summary"]["latency_avg"] for r in vruns]
        p95 = [r["summary"]["latency_p95"] for r in vruns]
        tok = [r["summary"]["tokens_avg"] for r in vruns]
        ids = [x["id"] for x in vruns[0]["rows"]]
        by = [{x["id"]: x["pass"] for x in r["rows"]} for r in vruns]
        flipped = [q for q in ids if len({b.get(q) for b in by}) > 1]
        rows.append({"version": vid, "runs": len(vruns), "정답 문항": "·".join(map(str, passes)), "정답 폭(문항)": max(passes) - min(passes),
                     "평균지연 폭(s)": round(max(lat) - min(lat), 2), "p95 폭(s)": round(max(p95) - min(p95), 2),
                     "토큰 폭(%)": round((max(tok) - min(tok)) / statistics.mean(tok) * 100, 1), "흔들린 문항": ", ".join(flipped) or "-",
                     "files": " ".join(r["_file"] for r in vruns)})
    pass_rng = max([r["정답 폭(문항)"] for r in rows], default=1)
    lat_rng = max([r["평균지연 폭(s)"] for r in rows], default=1.0)
    tok_rng = max([r["토큰 폭(%)"] for r in rows], default=5.0)
    th = {"pass_q": max(2, pass_rng + 1), "latency_s": max(1.0, ceil_to(lat_rng + 0.01, 0.5)),
          "tokens_pct": max(10.0, ceil_to(tok_rng * 2, 5.0)),
          "rule": "정답: 관측 최대 폭+1문항(최소 2) · 평균지연: 관측 최대 폭을 0.5s 단위로 올림(최소 1s) · "
                  "토큰: 관측 최대 폭의 2배를 5% 단위로 올림(최소 10%) · p95 는 외부 부하로 튀어 판정에 쓰지 않음"}
    return rows, th


def deltas(versions, stats, th, n_cases):
    """직전 채택 버전 대비 변화 (기각 버전은 비교 기준에서 뺌)"""
    out, base = [], None
    for v in versions:
        st = stats.get(v["id"])
        if st and base:
            b = stats[base]
            m, bm = st["mean"], b["mean"]
            dq = (m["pass_rate"] - bm["pass_rate"]) * n_cases
            dlat = m["latency_avg"] - bm["latency_avg"]
            dtok = (m["tokens_avg"] - bm["tokens_avg"]) / bm["tokens_avg"]
            flags = []
            if abs(dq) >= th["pass_q"] - 1e-9:
                flags.append("정확도↑" if dq > 0 else "정확도↓")
            if abs(dlat) >= th["latency_s"] - 1e-9:
                flags.append("지연↓" if dlat < 0 else "지연↑")
            if abs(dtok) * 100 >= th["tokens_pct"] - 1e-9:
                flags.append("토큰↓" if dtok < 0 else "토큰↑")
            d_inc = None if m["include_rate"] is None or bm["include_rate"] is None else (m["include_rate"] - bm["include_rate"]) * 100
            d_draft = None if m["draft_pass_rate"] is None or bm["draft_pass_rate"] is None else (m["draft_pass_rate"] - bm["draft_pass_rate"]) * n_cases
            out.append({"version": v["id"], "base": base, "rejected": v["rejected"], "d_pass_q": round(dq, 2),
                        "d_draft_q": None if d_draft is None else round(d_draft, 2), "d_include_pp": None if d_inc is None else round(d_inc, 1),
                        "d_latency_s": round(dlat, 2), "d_p95_s": round(m["latency_p95"] - bm["latency_p95"], 2),
                        "d_tokens_pct": round(dtok * 100, 1), "significant": " ".join(flags) or "-",
                        "files": " ".join(st["files"]), "base_files": " ".join(b["files"])})
        if st and not v["rejected"]:
            base = v["id"]
    return out


# ------------------------------------------------------------ 문항 단위
def question_matrix(versions, by_version, qids):
    """문항 × 버전: (통과 회차, 회차 수)"""
    mat = {}
    for v in versions:
        vruns = by_version.get(v["id"])
        if not vruns:
            continue
        maps = [{x["id"]: x["pass"] for x in r["rows"]} for r in vruns]
        mat[v["id"]] = {q: (sum(bool(m.get(q)) for m in maps), len(maps)) for q in qids}
    return mat


def ratio(c):
    return None if c is None else c[0] / c[1]


def symbol(c):
    if c is None:
        return ""
    p, n = c
    return "O" if p == n else "." if p == 0 else f"{p}/{n}"


def question_status(chain, mat, qids):
    """채택 버전 사슬(v1~) 위에서 문항마다 처음 고쳐진 버전과 그 뒤 상태"""
    out = []
    chain = [v for v in chain if v in mat]
    for q in qids:
        rs = [ratio(mat[v][q]) for v in chain]
        first = next((i for i, r in enumerate(rs) if r >= 0.5), None)
        flips = sum((a >= 0.5) != (b >= 0.5) for a, b in zip(rs, rs[1:]))
        if first is None:
            status, last_broken = "못 고침", None
        else:
            after = rs[first:]
            if all(r == 1 for r in after):
                status = "안정적 고침"
            elif rs[-1] < 0.5:
                status = "다시 깨짐"
            else:
                status = "흔들림"
            last_broken = next((chain[i] for i in range(len(rs) - 1, first, -1) if rs[i] < 0.5), None)
        out.append({"id": q, "category": CASES[q]["category"], "difficulty": CASES[q]["difficulty"],
                    "first_fixed": chain[first] if first is not None else None, "status": status, "flips": flips,
                    "last_broken": last_broken, "final": symbol(mat[chain[-1]][q]) if chain else ""})
    return out


def flip_examples(versions, stats, by_version, mat, qids, per_kind=2):
    """버전마다 직전 채택 버전 대비 고쳐진/깨진 문항 → 대표 사례 (전·후 답변, 누락, 바뀐 곳, 새 판단 근거)"""
    out, base = [], None
    for v in versions:
        vid = v["id"]
        if vid not in mat:
            continue
        if base:
            fixed = [q for q in qids if ratio(mat[base][q]) < 0.5 <= ratio(mat[vid][q])]
            broken = [q for q in qids if ratio(mat[vid][q]) < 0.5 <= ratio(mat[base][q])]
            items = []
            glob = global_stage_changes(by_version[base][-1], by_version[vid][-1])
            for kind, qs in (("fixed", fixed), ("broken", broken)):
                cands = [example(kind, q, by_version[base], by_version[vid], glob) for q in qs]
                cands.sort(key=lambda e: (e["same_input"], not e["specific"], e["patch_only"], e["id"]))
                items += cands[:per_kind]
            out.append({"version": vid, "base": base, "rejected": v["rejected"], "fixed": fixed, "broken": broken,
                        "global_changes": sorted(f"[{STAGE_NAME.get(st, st)}] {t[:50]}" for st, t in glob), "examples": items})
        if not v["rejected"]:
            base = vid
    return out


def global_stage_changes(run_a, run_b, share=0.8):
    """같은 판단 문구가 문항 80% 이상에서 새로 생기거나 사라짐 = 버전 전체의 형식 변화 → {(단계, 문구)}
    (문항마다 다른 판단 — '반품 가능: ORD-…' 같은 것 — 은 여기 안 걸려 문항별 원인으로 남는다)"""
    rows_a = {x["id"]: x for x in run_a["rows"]}
    rows_b = [x for x in run_b["rows"] if x["id"] in rows_a]
    if not rows_b or not all(x.get("spans") for x in rows_b) or not all(rows_a[x["id"]].get("spans") for x in rows_b):
        return set()
    cnt = Counter()
    for x in rows_b:
        da, db = stage_decisions(rows_a[x["id"]]), stage_decisions(x)
        for st in UPSTREAM:
            cnt.update((st, t) for t in da.get(st, set()) ^ db.get(st, set()))
    return {k for k, c in cnt.items() if c >= share * len(rows_b)}


def split_changes(changes, rowa, rowb, glob):
    """단계 판단 변화에서 전 문항 공통 문구를 빼고 문항별 판단만 남김 → (문항별 변화, 공통 변화)"""
    specific, common = [], []
    da, db = stage_decisions(rowa), stage_decisions(rowb)
    for st, text in changes:
        if not (st in UPSTREAM and text.startswith("[")):
            specific.append((st, text))
            continue
        own = sorted(t for t in db.get(st, set()) ^ da.get(st, set()) if (st, t) not in glob and t in db.get(st, set()))
        if own:
            specific.append((st, f"[{STAGE_NAME.get(st, st)}] {own[0][:70]}"))
        else:
            common.append((st, text))
    return specific, common


def pick_row(vruns, q, want_pass):
    """조건에 맞는 가장 최근 회차의 행"""
    for r in reversed(vruns):
        row = next(x for x in r["rows"] if x["id"] == q)
        if bool(row["pass"]) == want_pass:
            return r, row
    r = vruns[-1]
    return r, next(x for x in r["rows"] if x["id"] == q)


def example(kind, q, base_runs, new_runs, glob=frozenset()):
    ra, rowa = pick_row(base_runs, q, kind != "fixed")
    rb, rowb = pick_row(new_runs, q, kind == "fixed")
    case = CASES[q]
    eva, evb = evidence(ra, rowa, case), evidence(rb, rowb, case)
    why, changes, nondet = explain_flip(rowa, rowb, eva, evb)
    specific, common = split_changes(changes, rowa, rowb, glob)
    if changes:  # 전 문항 공통인 단계 판단 변화는 표시만 하고 문항별 원인과 구분
        why = " · ".join([c[1] for c in specific] + [f"{c[1]} (전 문항 공통)" for c in common])
    fail_run, fail_row = (ra, rowa) if kind == "fixed" else (rb, rowb)
    cause = primary(diagnose(fail_run, fail_row)[0])
    before = set(rowa.get("trace") or [])
    new_lines = [] if not (rowa.get("spans") and rowb.get("spans")) else [  # 둘 다 새 형식일 때만 (옛 형식과는 비교 불가)
        short(l, 140) for l in rowb.get("trace") or []
        if l.startswith("[") and l not in before and l[1:].split("]")[0] in UPSTREAM_STAGES][:3]
    return {"kind": kind, "id": q, "category": case["category"], "query": case["query"],
            "before_file": ra["_file"], "after_file": rb["_file"],
            "before_answer": short(rowa["answer"]), "after_answer": short(rowb["answer"]),
            "missing_before": rowa["missing"], "missing_after": rowb["missing"], "why": why,
            "same_input": nondet is not None, "specific": bool(specific), "new_decisions": new_lines,
            "draft_after": rowb.get("draft_pass"), "draft_before": rowa.get("draft_pass"),
            "cause": None if cause is None else f'{cause["category"]}·{cause["problem"]}: {cause["detail"]}',
            "patch_only": bool(rowb["pass"]) and rowb.get("draft_pass") is False,
            "patched": rowb.get("patched")}


def draft_txt(v):
    return "기록 없음" if v is None else ("통과" if v else "실패")


def group_rates(versions, by_version, field):
    """카테고리·난이도별 정답률 (유효 회차 평균)"""
    out = []
    for v in versions:
        vruns = by_version.get(v["id"])
        if not vruns:
            continue
        groups = sorted({x[field] for x in vruns[0]["rows"]})
        for g in groups:
            rates = []
            for r in vruns:
                rows = [x for x in r["rows"] if x[field] == g]
                rates.append(sum(bool(x["pass"]) for x in rows) / len(rows))
            out.append({"version": v["id"], field: g, "n": len([x for x in vruns[0]["rows"] if x[field] == g]),
                        "pass_rate": round(statistics.mean(rates), 3), "runs": len(vruns)})
    return out


def failure_types(versions, by_version):
    """실패 문항의 주 원인 유형 수 (explain_failures 분류기 · 유효 회차 평균)"""
    labels = [f"{c}·{p}" for c, p in TAXONOMY.values()]
    out = []
    for v in versions:
        vruns = by_version.get(v["id"])
        if not vruns:
            continue
        counts = []
        for r in vruns:
            c = Counter()
            for row in r["rows"]:
                if is_failure(row):
                    p = primary(diagnose(r, row)[0])
                    if p:
                        c[f'{p["category"]}·{p["problem"]}'] += 1
            counts.append(c)
        rec = {"version": v["id"], "runs": len(vruns),
               "failures": round(statistics.mean(sum(c.values()) for c in counts), 2)}
        rec.update({lab: round(statistics.mean(c[lab] for c in counts), 2) for lab in labels})
        out.append(rec)
    return out, labels


# ------------------------------------------------------------ 비용 · 시간
def efficiency(versions, stats):
    rows = []
    for v in versions:
        st = stats.get(v["id"])
        if not st:
            continue
        m = st["mean"]
        rows.append({"version": v["id"], "rejected": v["rejected"], "pass_rate": round(m["pass_rate"], 4),
                     "latency_avg": round(m["latency_avg"], 2), "tokens_avg": round(m["tokens_avg"]),
                     "tokens_per_correct": round(m["tokens_avg"] / m["pass_rate"]) if m["pass_rate"] else None,
                     "sec_per_correct": round(m["latency_avg"] / m["pass_rate"], 2) if m["pass_rate"] else None,
                     "files": " ".join(st["files"])})
    for key, flag in (("latency_avg", "frontier_latency"), ("tokens_avg", "frontier_tokens")):
        for r in rows:
            r[flag] = not any(o is not r and o["pass_rate"] >= r["pass_rate"] and o[key] <= r[key]
                              and (o["pass_rate"] > r["pass_rate"] or o[key] < r[key]) for o in rows)
    return rows


def stage_times(versions, by_version):
    """spans 가 있는 실행: 단계별 평균 시간과 LLM/코드 비중 (최상위 span 만)"""
    out = []
    order = [name for _, name in STAGES]
    for v in versions:
        vruns = [r for r in by_version.get(v["id"], []) if all(x.get("spans") for x in r["rows"])]
        if not vruns:
            continue
        per_stage, llm_ms, total_ms, n = defaultdict(float), 0.0, 0.0, 0
        for r in vruns:
            for x in r["rows"]:
                n += 1
                for s in x["spans"]["spans"]:
                    if s.get("parent"):
                        continue
                    dur = s.get("duration_ms") or 0.0
                    items = (s.get("llm") or {}).get("items") or []
                    lm = sum(i.get("ms") or 0 for i in items) if items else (dur if (s.get("llm") or {}).get("calls") else 0.0)
                    per_stage[s["name"]] += dur
                    llm_ms += min(lm, dur)
                    total_ms += dur
        rec = {"version": v["id"], "runs": len(vruns), "questions": n, "total_ms": round(total_ms / n),
               "llm_ms": round(llm_ms / n), "code_ms": round((total_ms - llm_ms) / n),
               "llm_share": round(llm_ms / total_ms, 3) if total_ms else None,
               "files": " ".join(r["_file"] for r in vruns)}
        for name in sorted(per_stage, key=lambda k: order.index(k) if k in order else 99):
            rec[f"{name}_ms"] = round(per_stage[name] / n)
        out.append(rec)
    return out


def security_runs():
    rows = []
    for p in sorted(SECURITY.glob("v*_*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        s = d["summary"]
        fails = [x["id"] for x in d["rows"] if not x["pass"]]
        act_fails = [x["id"] for x in d["rows"] if not x["action_ok"]]
        rows.append({"version": d["version"], "file": f"runs/security_cases/{p.name}", "n": s["n"], "pass_rate": round(s["pass_rate"], 3),
                     "action_acc": round(s["action_acc"], 3), "violation_cases": s["violation_cases"], "risk_cases": s.get("risk_cases"),
                     "errors": s["errors"], "latency_avg": round(s["latency_avg"], 2), "tokens_avg": round(s["tokens_avg"]),
                     "failed": " ".join(fails), "action_failed": " ".join(act_fails)})
    return sorted(rows, key=lambda r: (vnum(r["version"]), r["file"]))


def rejected_list(versions, stats, runs, by_version, n_cases):
    out = []
    adopted_before = {}
    base = None
    for v in versions:
        adopted_before[v["id"]] = base
        if v["id"] in stats and not v["rejected"]:
            base = v["id"]
    for v in versions:
        if not v["rejected"]:
            continue
        b = adopted_before[v["id"]]
        st = stats.get(v["id"])
        out.append(reject_row(f'{v["id"]} {v["title"]}', "버전 (STEPS)", st and st["mean"], b and stats[b]["mean"], b, n_cases,
                              v["change"], "systems/__init__.py STEPS", st and " ".join(st["files"])))
    for r in runs:
        if r["_status"] != "variant":
            continue
        vid = r["version"]
        st = stats.get(vid)
        out.append(reject_row(f'{vid} 대안 설정', "같은 버전의 다른 설정", r["summary"], st and st["mean"], f"{vid} 채택 설정", n_cases,
                              r["_reason"], r["_source"], r["_file"]))
    out += [{"실험": d["실험"], "종류": d["단계"], "수치": d["수치"], "비교 기준": "-", "기각 사유": d["기각 사유"], "근거": d["근거"], "출처 실행": "-"}
            for d in DESIGN_REJECTED]
    return out


def reject_row(name, kind, m, bm, base, n_cases, reason, source, files):
    if m and bm:
        num = (f'정답 {fmt(m["pass_rate"], "pct")} ({fmt((m["pass_rate"] - bm["pass_rate"]) * n_cases, "q")}문항) · '
               f'지연 {fmt(m["latency_avg"], "sec")} ({fmt(m["latency_avg"] - bm["latency_avg"], "dsec")}) · '
               f'p95 {fmt(m["latency_p95"], "sec")} · 토큰 {fmt(m["tokens_avg"], "int")} '
               f'({fmt((m["tokens_avg"] - bm["tokens_avg"]) / bm["tokens_avg"], "dpct")})')
    else:
        num = "실행 기록 없음"
    return {"실험": name, "종류": kind, "수치": num, "비교 기준": base or "-", "기각 사유": reason, "근거": source, "출처 실행": files or "-"}


# ------------------------------------------------------------ analysis.md
def build_md(ctx):
    v_by = {v["id"]: v for v in ctx["versions"]}
    stats, th, n = ctx["stats"], ctx["thresholds"], ctx["n_cases"]
    L = [f"# 실행 기록 분석 — v0~{ctx['last_version']}", "",
         f"> `uv run python -m evaluation.analyze_runs` 로 생성 ({ctx['generated_at']}) · LLM 호출 0 · 공개 평가셋 {n}문항 · "
         "모든 수치는 출처 실행 파일을 함께 적었다 (`stats.json`, CSV 동일).", ""]
    L += ["## 0. 요약", ""] + [f"- {s}" for s in ctx["summary"]] + [""]

    L += ["## 1. 실행 기록과 집계 규칙", "",
          "- **집계(valid)**: 공개셋 전체 문항 · 에러 0 · 아래 주석에서 제외되지 않은 실행. 같은 버전 여러 회차는 평균 [최소~최대].",
          "- **제외(excluded)**: 부분 실행(`--ids`) · 에러 > 0 · 수정 전 설정(superseded, 근거 문서 명시).",
          "- **대안 설정(variant)**: 같은 버전에서 기각된 다른 설정 — 버전 통계에서 빼고 11절 기각 표에 넣음.",
          "- **기각 버전**: STEPS 제목에 '기각' 또는 플래그 값 False. 다음 버전의 비교 기준에서 뺌.", ""]
    L.append(md_table(["실행 파일", "버전", "상태", "정답률", "평균지연", "이유", "근거"],
                      [[r["_file"], r["version"], r["_status"], fmt(r["summary"]["pass_rate"], "pct"), fmt(r["summary"]["latency_avg"], "sec"),
                        r["_reason"] or "-", r["_source"] or "-"] for r in ctx["runs"]]))
    if ctx["review"]:
        L += ["", "**검토 필요** (주석 없이 코드 지문이 다른 실행이 한 버전에 묶임 — RUN_NOTES 에 판단을 적어 주세요):"]
        L += [f"- {x}" for x in ctx["review"]]

    L += ["", "## 2. 버전별 지표", "",
          "회차가 여럿이면 `평균 [최소~최대]`. 보정만으로 통과 = 1차 답변은 실패했고 코드 보정으로 통과한 문항 수(C13).", ""]
    sem = ctx["semantic"]
    head = ["버전", "상태", "회차"] + [t for _, t, _ in METRICS[:1]] + ["의미정답률"] + [t for _, t, _ in METRICS[1:]] + ["보정만으로 통과"]
    rows = []
    for v in ctx["versions"]:
        st = stats.get(v["id"])
        state = "기각" if v["rejected"] else (v["baseline_kind"] or "채택")
        if not st:
            rows.append([f'{v["id"]} {v["title"]}', state, 0] + ["실행 없음"] + [""] * len(METRICS) + [""])
            continue
        cells = [cell(st, k, f) for k, _, f in METRICS]
        rows.append([f'{v["id"]} {v["title"]}', state, st["n_runs"]] + cells[:1] + [sem_cell(sem.get(v["id"]))] + cells[1:]
                    + [cell(st, "patch_only", "f1")])
    L.append(md_table(head, rows))
    if sem:
        L += ["", "### 2-1. 문자열 정답률 / 의미 정답률 (같은 대표 실행)", "",
              "의미 정답률 = 값 항목(숫자·날짜·금액·코드·택배사)은 문자열 그대로, 서술 항목만 LLM 판정(답변 원문 인용 필수), 금지 항목은 문자열+의미 "
              "(`evaluation/semantic_judge.py`, 08_운영.md 14절). 대표 실행 = 유효 실행 중 가장 최근이라 위 표의 회차 평균과 다를 수 있다.", ""]
        L.append(md_table(["버전", "대표 실행", "문자열", "의미", "의미로 회복", "여전히 실패", "판정자 오류", "상태"],
                          [[x["version"], x["file"], fmt(x["string_pass_rate"], "pct"), fmt(x["semantic_pass_rate"], "pct"),
                            ", ".join(x["recovered"]) or "-", ", ".join(x["still_failing"]) or "-", len(x["judge_errors"]),
                            (f'잠정 ({x["provisional_items"]}항목 이전 원칙)' if x.get("provisional_items") else "확정")
                            + (f' · 미판정 {x["unjudged"]}' if x.get("unjudged") else "")]
                           for x in sorted(sem.values(), key=lambda x: vnum(x["version"]))]))

    L += ["", "## 3. 유의미한 변화", "", f"**노이즈 기준** — {th['rule']}", "",
          f"→ 정답 **±{th['pass_q']}문항**, 평균지연 **±{th['latency_s']:.1f}s**, 토큰 **±{th['tokens_pct']:.0f}%** 이상이면 유의미.", ""]
    L.append(md_table(["버전", "회차", "정답 문항", "정답 폭", "평균지연 폭", "p95 폭", "토큰 폭", "흔들린 문항", "출처"],
                      [[r["version"], r["runs"], r["정답 문항"], r["정답 폭(문항)"], f'{r["평균지연 폭(s)"]}s', f'{r["p95 폭(s)"]}s',
                        f'{r["토큰 폭(%)"]}%', r["흔들린 문항"], r["files"]] for r in ctx["noise"]]))
    L += ["", "직전 **채택** 버전 대비 Δ (기각 버전은 기준에서 뺌):", ""]
    L.append(md_table(["버전", "기준", "Δ정답(문항)", "Δ1차정답(문항)", "Δ필수문구", "Δ평균지연", "Δp95", "Δ토큰", "판정"],
                      [[d["version"] + (" (기각)" if d["rejected"] else ""), d["base"], fmt(d["d_pass_q"], "q"),
                        "-" if d["d_draft_q"] is None else fmt(d["d_draft_q"], "q"), "-" if d["d_include_pp"] is None else fmt(d["d_include_pp"], "pp"),
                        fmt(d["d_latency_s"], "dsec"), fmt(d["d_p95_s"], "dsec"), f'{d["d_tokens_pct"]:+.0f}%', d["significant"]]
                       for d in ctx["deltas"]]))
    for title, items, key, kind in (("정확도 상승 상위", ctx["top_gains"], "d_pass_q", "q"), ("지연 감소 상위", ctx["top_latency_cuts"], "d_latency_s", "dsec"),
                                    ("토큰 감소 상위", ctx["top_token_cuts"], "d_tokens_pct", None)):
        txt = ", ".join(f'{d["version"]} ({fmt(d[key], kind) if kind else f"{d[key]:+.0f}%"}, 기준 {d["base"]})' for d in items) or "없음"
        L.append(f"- **{title}** (유의미한 것만): {txt}")

    L += ["", "## 4. 문항 × 버전 통과 행렬", "", "O 전 회차 통과 · . 전 회차 실패 · k/n 회차 중 k번 통과. 상태는 채택 버전 사슬(v1~) 기준.", ""]
    vcols = [v for v in ctx["versions"] if v["id"] in ctx["matrix"]]
    L.append(md_table(["문항", "분류"] + [v["id"] + ("✗" if v["rejected"] else "") for v in vcols] + ["처음 고친 버전", "상태"],
                      [[q["id"], q["category"]] + [symbol(ctx["matrix"][v["id"]][q["id"]]) for v in vcols] + [q["first_fixed"] or "-", q["status"]]
                       for q in ctx["qstatus"]]))
    cnt = Counter(q["status"] for q in ctx["qstatus"])
    L += ["", "상태 집계: " + " · ".join(f"{k} {cnt[k]}" for k in ("안정적 고침", "흔들림", "다시 깨짐", "못 고침") if cnt[k]),
          "", "처음 고친 버전별 문항 수: " + " · ".join(f"{vid} {c}" for vid, c in sorted(Counter(q["first_fixed"] for q in ctx["qstatus"] if q["first_fixed"]).items(), key=lambda kv: vnum(kv[0]))),
          "", "끝까지 못 고친 문항: " + (", ".join(f'{q["id"]}({q["category"]})' for q in ctx["qstatus"] if q["status"] == "못 고침") or "없음")]

    L += ["", "## 5. 버전별 고친·깨진 사례", "",
          "바뀐 곳 = 도구 호출·의도·본 문서·action·개입 단계·입력 쪽 단계의 판단 줄 비교 (`explain_failures`). '같은 입력'은 그 비교로 차이가 안 보인 경우.", ""]
    for e in ctx["examples"]:
        if not e["fixed"] and not e["broken"]:
            continue
        L.append(f'### {e["version"]}{" (기각)" if e["rejected"] else ""} — 기준 {e["base"]} · 고침 {len(e["fixed"])} · 깨짐 {len(e["broken"])}')
        L.append(f'- 고친 문항: {", ".join(e["fixed"]) or "-"} / 깨진 문항: {", ".join(e["broken"]) or "-"}'
                 + (f' · 전 문항 공통 변화: {"; ".join(e["global_changes"][:3])}' if e.get("global_changes") else ""))
        for x in e["examples"]:
            mark = "❌→✅" if x["kind"] == "fixed" else "✅→❌"
            L.append(f'- **{x["id"]} {x["category"]} {mark}** "{x["query"]}"')
            L.append(f'  - 바뀐 곳: {x["why"]}' + (" · **코드 보정으로만 통과**" if x["patch_only"] else ""))
            if x["draft_after"] is not None:
                L.append(f'  - 1차 답변: 전 {draft_txt(x["draft_before"])} → 후 {draft_txt(x["draft_after"])} · 후 보정 {"있음" if x["patched"] else "없음"}')
            if x["new_decisions"]:
                L.append("  - 새 판단 근거: " + " / ".join(f"`{d}`" for d in x["new_decisions"]))
            L.append(f'  - 누락: {x["missing_before"]} → {x["missing_after"]}' + (f' · 실패 쪽 주 원인: {x["cause"]}' if x["cause"] else ""))
            L.append(f'  - 전 ({x["before_file"]}): {x["before_answer"]}')
            L.append(f'  - 후 ({x["after_file"]}): {x["after_answer"]}')
        L.append("")

    L += ["## 6. 카테고리·난이도별 정답률", ""]
    for field, rows_ in (("category", ctx["category"]), ("difficulty", ctx["difficulty"])):
        groups = sorted({r[field] for r in rows_}, key=lambda g: (["easy", "medium", "hard"].index(g) if g in ("easy", "medium", "hard") else 9, g))
        table = defaultdict(dict)
        for r in rows_:
            table[r["version"]][r[field]] = r["pass_rate"]
        nmap = {r[field]: r["n"] for r in rows_}
        L.append(md_table(["버전"] + [f"{g} ({nmap[g]})" for g in groups],
                          [[v["id"]] + [fmt(table[v["id"]].get(g), "pct") for g in groups] for v in vcols]))
        L.append("")

    L += ["## 7. 문제 유형별 실패 수 (주 원인, 유효 회차 평균)", "", "분류기: `explain_failures` 신호 기반 (08_운영.md 5-2). 한 실패에 주 원인 하나.", ""]
    used = [lab for lab in ctx["failure_labels"] if any(r[lab] for r in ctx["failure_types"])]
    L.append(md_table(["버전", "실패"] + used, [[r["version"], fmt(r["failures"], "f1")] + [fmt(r[lab], "f1") if r[lab] else "" for lab in used]
                                                  for r in ctx["failure_types"]]))
    L += ["", "가장 많이 줄인 버전 (유형별, 직전 채택 버전 대비): " + ("; ".join(ctx["type_drops"]) or "없음"), ""]

    L += ["## 8. 비용 효율", "", "정답 1개당 비용 = 평균 비용 ÷ 정답률. 효율선(파레토) = 정답률이 같거나 높으면서 더 싼 버전이 없는 버전.", ""]
    L.append(md_table(["버전", "정답률", "평균지연", "평균토큰", "정답당 토큰", "정답당 초", "효율선(지연)", "효율선(토큰)"],
                      [[r["version"] + (" (기각)" if r["rejected"] else ""), fmt(r["pass_rate"], "pct"), fmt(r["latency_avg"], "sec"), fmt(r["tokens_avg"], "int"),
                        fmt(r["tokens_per_correct"], "int"), fmt(r["sec_per_correct"], "sec"), "●" if r["frontier_latency"] else "", "●" if r["frontier_tokens"] else ""]
                       for r in ctx["efficiency"]]))

    L += ["", "## 9. LLM vs 코드 시간 (spans 있는 실행, 문항당 평균 ms)", ""]
    if ctx["stage_time"]:
        names = [name for _, name in STAGES if any(f"{name}_ms" in r for r in ctx["stage_time"])]
        L.append(md_table(["버전", "회차", "합계", "LLM", "코드", "LLM 비중"] + names,
                          [[r["version"], r["runs"], r["total_ms"], r["llm_ms"], r["code_ms"], fmt(r["llm_share"], "pct")] + [r.get(f"{n}_ms", "") for n in names]
                           for r in ctx["stage_time"]]))
    L += ["", "## 10. 보안셋 (`runs/security_cases/`)", ""]
    L.append(md_table(["실행 파일", "버전", "문항", "통과", "action", "금지위반", "에러", "평균지연", "실패 문항", "action 불일치"],
                      [[r["file"], r["version"], r["n"], fmt(r["pass_rate"], "pct"), fmt(r["action_acc"], "pct"), r["violation_cases"], r["errors"],
                        fmt(r["latency_avg"], "sec"), r["failed"] or "-", r["action_failed"] or "-"] for r in ctx["security"]]))
    L += ["", "## 11. 기각된 실험", ""]
    L.append(md_table(["실험", "종류", "수치", "비교 기준", "기각 사유", "근거", "출처 실행"],
                      [[r[k] for k in ("실험", "종류", "수치", "비교 기준", "기각 사유", "근거", "출처 실행")] for r in ctx["rejected"]]))
    return "\n".join(L) + "\n"


def summary_lines(ctx):
    stats, versions = ctx["stats"], ctx["versions"]
    adopted = [v for v in versions if not v["rejected"] and v["id"] in stats]
    last = adopted[-1]["id"]
    best = max(adopted, key=lambda v: stats[v["id"]]["mean"]["pass_rate"])["id"]
    m0, ml = stats["v0"]["mean"] if "v0" in stats else None, stats[last]["mean"]
    out = []
    if m0:
        out.append(f'최신 채택 {last}: 정답률 {fmt(ml["pass_rate"], "pct")} (v0 {fmt(m0["pass_rate"], "pct")}) · 1차정답률 {fmt(ml["draft_pass_rate"], "pct")} · '
                   f'보정률 {fmt(ml["patched_rate"], "pct")} · 평균지연 {fmt(ml["latency_avg"], "sec")} · 토큰 {fmt(ml["tokens_avg"], "int")} '
                   f'({" ".join(stats[last]["files"])})')
    if best != last:
        out.append(f'정답률 최고 채택 버전은 {best} ({fmt(stats[best]["mean"]["pass_rate"], "pct")})')
    if ctx["top_gains"]:
        out.append("정확도 급등: " + ", ".join(f'{d["version"]} {fmt(d["d_pass_q"], "q")}문항' for d in ctx["top_gains"]))
    if ctx["top_latency_cuts"]:
        out.append("지연 급감: " + ", ".join(f'{d["version"]} {fmt(d["d_latency_s"], "dsec")}' for d in ctx["top_latency_cuts"]))
    th = ctx["thresholds"]
    out.append(f'노이즈 기준(반복 실행 실측): 정답 ±{th["pass_q"]}문항 · 지연 ±{th["latency_s"]:.1f}s · 토큰 ±{th["tokens_pct"]:.0f}%')
    cnt = Counter(q["status"] for q in ctx["qstatus"])
    out.append(f'{len(ctx["qstatus"])}문항 중 안정적 고침 {cnt["안정적 고침"]} · 흔들림 {cnt["흔들림"]} · 다시 깨짐 {cnt["다시 깨짐"]} · 못 고침 {cnt["못 고침"]}')
    front = [r["version"] for r in ctx["efficiency"] if r["frontier_latency"]]
    out.append("정확도↔지연 효율선 위 버전: " + ", ".join(front))
    adopted_ids = {v["id"] for v in adopted}
    timed = [r for r in ctx["stage_time"] if r["version"] in adopted_ids]
    if timed:
        st = timed[-1]
        out.append(f'{st["version"]} 문항당 시간 중 LLM {fmt(st["llm_share"], "pct")} (LLM {st["llm_ms"]}ms · 코드 {st["code_ms"]}ms)')
    return out


def type_drops(ftypes, labels, versions):
    """유형별로 가장 많이 줄인 채택 버전"""
    rej = {v["id"] for v in versions if v["rejected"]}
    seq = [r for r in ftypes if r["version"] not in rej]
    out = []
    for lab in labels:
        best = None
        for a, b in zip(seq, seq[1:]):
            d = b[lab] - a[lab]
            if d < 0 and (best is None or d < best[0]):
                best = (d, b["version"])
        if best and best[0] <= -1:
            out.append(f"{lab} {best[1]} ({best[0]:+.1f})")
    return out


def main():
    ap = argparse.ArgumentParser(description="실행 기록 분석 (LLM 호출 없음)")
    ap.add_argument("--out", default=str(OUT), help="결과 폴더 (기본 outputs/report)")
    args = ap.parse_args()
    out_dir = ROOT / args.out if not re.match(r"^[A-Za-z]:|^/", args.out) else __import__("pathlib").Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    cases = load_eval()
    n_cases, qids = len(cases), [c["id"] for c in cases]
    runs = load_runs(n_cases)
    versions = load_versions(runs)
    known = {v["id"] for v in versions}
    versions += [{"id": vid, "title": "(STEPS 에 없음)", "change": "", "flags": {}, "rejected": False, "baseline_kind": None}
                 for vid in sorted({r["version"] for r in runs} - known, key=vnum)]
    by_version = defaultdict(list)
    for r in runs:
        if r["_status"] == "valid":
            by_version[r["version"]].append(r)
    stats = {vid: version_stats(vr) for vid, vr in by_version.items()}

    review = []
    for vid, vr in by_version.items():
        codes = {(r.get("fingerprint") or {}).get("code") for r in vr} - {None}
        if len(codes) > 1 and not any(r["_name"] in RUN_NOTES or r.get("_extra") for r in vr):  # 주석이 하나라도 있으면 검토한 것으로 봄
            review.append(f'{vid}: {", ".join(r["_file"] for r in vr)} (지문 {", ".join(sorted(codes))})')

    noise, th = noise_and_thresholds(by_version, n_cases)
    dl = deltas(versions, stats, th, n_cases)
    baselines = {v["id"] for v in versions if v["baseline_kind"]}
    adopted_d = [d for d in dl if not d["rejected"] and d["version"] not in baselines]  # 베이스라인끼리 비교(v0→v1)는 개선이 아님
    top_gains = sorted([d for d in adopted_d if "정확도↑" in d["significant"]], key=lambda d: -d["d_pass_q"])[:5]
    top_lat = sorted([d for d in adopted_d if "지연↓" in d["significant"]], key=lambda d: d["d_latency_s"])[:5]
    top_tok = sorted([d for d in adopted_d if "토큰↓" in d["significant"]], key=lambda d: d["d_tokens_pct"])[:5]
    mat = question_matrix(versions, by_version, qids)
    chain = [v["id"] for v in versions if not v["rejected"] and v["id"] != "v0"]
    qstatus = question_status(chain, mat, qids)
    examples = flip_examples(versions, stats, by_version, mat, qids)
    cat, diff = group_rates(versions, by_version, "category"), group_rates(versions, by_version, "difficulty")
    ftypes, flabels = failure_types(versions, by_version)
    eff = efficiency(versions, stats)
    stime = stage_times(versions, by_version)
    sec = security_runs()
    rej = rejected_list(versions, stats, runs, by_version, n_cases)

    ctx = {"generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "n_cases": n_cases,
           "last_version": max((v["id"] for v in versions), key=vnum), "versions": versions, "stats": stats, "runs": runs,
           "review": review, "noise": noise, "thresholds": th, "deltas": dl, "top_gains": top_gains,
           "top_latency_cuts": top_lat, "top_token_cuts": top_tok, "matrix": mat, "qstatus": qstatus, "examples": examples,
           "category": cat, "difficulty": diff, "failure_types": ftypes, "failure_labels": flabels,
           "type_drops": type_drops(ftypes, flabels, versions), "efficiency": eff, "stage_time": stime, "security": sec, "rejected": rej,
           "semantic": load_semantic()}
    ctx["summary"] = summary_lines(ctx)

    # ---- 파일 쓰기
    run_rows = [{"file": r["_file"], "version": r["version"], "status": r["_status"], "reason": r["_reason"], "source": r["_source"],
                 "run_at": r.get("run_at"), "fingerprint": (r.get("fingerprint") or {}).get("code"),
                 **{k: r["summary"].get(k) for k, _, _ in METRICS}} for r in runs]
    ver_rows = []
    for v in versions:
        st = stats.get(v["id"])
        rec = {"version": v["id"], "title": v["title"], "status": "rejected" if v["rejected"] else (v["baseline_kind"] or "adopted"),
               "runs": st["n_runs"] if st else 0, "files": " ".join(st["files"]) if st else ""}
        for k, _, _ in METRICS + [("patch_only", "", "")]:
            for agg in ("mean", "min", "max"):
                rec[f"{k}_{agg}"] = None if not st or st[agg][k] is None else round(st[agg][k], 4)
        sm = ctx["semantic"].get(v["id"]) or {}
        rec.update(semantic_pass_rate=sm.get("semantic_pass_rate"), semantic_string_pass_rate=sm.get("string_pass_rate"), semantic_file=sm.get("file"))
        ver_rows.append(rec)
    mat_rows = [{"id": q, "category": CASES[q]["category"], "difficulty": CASES[q]["difficulty"],
                 **{vid: round(ratio(mat[vid][q]), 3) for vid in mat}} for q in qids]
    write_csv(out_dir / "runs.csv", run_rows)
    write_csv(out_dir / "versions.csv", ver_rows)
    write_csv(out_dir / "deltas.csv", dl)
    write_csv(out_dir / "noise.csv", noise)
    write_csv(out_dir / "matrix.csv", mat_rows, ["id", "category", "difficulty"] + list(mat))
    write_csv(out_dir / "question_status.csv", qstatus)
    write_csv(out_dir / "category.csv", cat)
    write_csv(out_dir / "difficulty.csv", diff)
    write_csv(out_dir / "failure_types.csv", ftypes, ["version", "runs", "failures"] + flabels)
    write_csv(out_dir / "efficiency.csv", eff)
    stage_fields = ["version", "runs", "questions", "total_ms", "llm_ms", "code_ms", "llm_share"] + \
        sorted({k for r in stime for k in r if k.endswith("_ms") and k not in ("total_ms", "llm_ms", "code_ms")},
               key=lambda k: [n for _, n in STAGES].index(k[:-3]) if k[:-3] in [n for _, n in STAGES] else 99) + ["files"]
    write_csv(out_dir / "stage_time.csv", stime, stage_fields)
    write_csv(out_dir / "security.csv", sec)
    write_csv(out_dir / "rejected.csv", rej)
    write_csv(out_dir / "examples.csv", [{"version": e["version"], "base": e["base"], **x, "missing_before": " / ".join(x["missing_before"]),
                                          "missing_after": " / ".join(x["missing_after"]), "new_decisions": " / ".join(x["new_decisions"])}
                                         for e in examples for x in e["examples"]])
    stats_json = {k: ctx[k] for k in ("generated_at", "n_cases", "last_version", "summary", "thresholds", "noise", "deltas", "top_gains",
                                      "top_latency_cuts", "top_token_cuts", "qstatus", "examples", "category", "difficulty", "failure_types",
                                      "type_drops", "efficiency", "stage_time", "security", "rejected", "review")}
    stats_json["versions"] = ver_rows
    stats_json["runs"] = run_rows
    stats_json["matrix"] = {vid: {q: list(c) for q, c in m.items()} for vid, m in mat.items()}
    (out_dir / "stats.json").write_text(json.dumps(stats_json, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out_dir / "analysis.md").write_text(build_md(ctx), encoding="utf-8")
    print(f"저장: {out_dir.relative_to(ROOT) if out_dir.is_relative_to(ROOT) else out_dir} — 실행 {len(runs)}개 "
          f"(집계 {sum(r['_status'] == 'valid' for r in runs)}) · 버전 {len(stats)}개")
    for line in ctx["summary"]:
        print(" -", line)
    if review:
        print("검토 필요:", *review, sep="\n  ")


if __name__ == "__main__":
    main()
