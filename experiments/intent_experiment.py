"""의도 분석 실험 — 단일 라벨(베이스라인) vs 구조화 다중 라벨 vs +근거·few-shot

실행 (프로젝트 폴더에서): uv run python experiments/intent_experiment.py

평가 데이터
- eval: data/eval/eval_public.jsonl 30문항 (expected.intents 가 정답)
- hard: 과거 상담 실패 사례 + 슬라이드 예시 + 직접 만든 어려운 문장 (정답은 팀이 직접 붙인 라벨)
주의: 규칙·few-shot 은 eval 문항을 보고 만들지 않음. eval 은 측정용으로만 사용.
"""
import json
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from llm_client import client, MODEL  # noqa: E402

LABELS = {
    "배송조회": "특정 주문의 배송 상태·위치·도착 예정일 확인",
    "배송지연": "예정보다 늦어진 배송에 대한 문의·불만 (왜 안 와요, 늦게 왔어요)",
    "배송문의": "특정 주문이 아닌 배송 방식·마감 시간 등 일반 배송 정책 질문",
    "배송비문의": "배송비 금액, 무료배송 기준, 추가 배송비",
    "배송지변경": "배송 주소 변경·배송 보류",
    "배송사고": "분실·파손·오배송·배송완료인데 못 받음",
    "주문취소": "주문을 없던 일로 하려는 요청 또는 취소 가능 여부. '안 받을래요', '보내지 마세요', '배송 멈춰주세요', '없던 걸로' 같은 간접 표현 포함",
    "반품문의": "받은 상품을 돌려보내고 환불받고 싶음 또는 반품 가능 여부 (환불해줘 포함)",
    "교환문의": "다른 사이즈·색상 등으로 교환 요청 또는 교환 진행 상황",
    "환불조회": "이미 진행 중이거나 끝난 환불의 금액·입금 시점·차감 사유",
    "쿠폰문의": "쿠폰 보유·사용·복원",
    "적립금문의": "적립금 잔액·소멸·사용",
    "회원등급": "회원 등급과 등급 혜택",
    "보상요구": "보상·위로금·쿠폰 지급 요구",
    "상담원연결": "사람 상담원 연결 요청",
    "기타": "쇼핑몰 상담 범위 밖의 질문",
}
NAMES = list(LABELS)

HARD = [  # (출처, 문장, 정답 의도)
    ("history CS-0191", "이거 안 받을래요 배송 멈춰주세요", ["주문취소"]),
    ("history CS-0002", "배송 언제 오는지랑, 받고 맘에 안 들면 환불되는지 알려주세요", ["배송조회", "반품문의"]),
    ("slide p16", "아직 안 보냈으면 그냥 안 받을래요.", ["주문취소"]),
    ("slide p16", "이미 배송된 상품인데 주문을 취소해 주세요.", ["주문취소"]),
    ("slide p16", "주문을 취소하면 배송비와 쿠폰도 복원되나요?", ["주문취소", "배송비문의", "쿠폰문의"]),
    ("slide p15", "어제 주문한 이어폰이 아직 배송 전인데 취소할 수 있나요? 사용한 쿠폰도 다시 받을 수 있나요?", ["주문취소", "쿠폰문의"]),
    ("self", "출발 전이면 보내지 마세요", ["주문취소"]),
    ("self", "주문 잘못 넣었어요. 없던 걸로 해주세요", ["주문취소"]),
    ("self", "택배 어디쯤이에요? 그리고 사이즈 안 맞으면 교환돼요?", ["배송조회", "교환문의"]),
    ("self", "운동화 언제 와요? 환불 들어온 건 얼마예요? 적립금도 알려주세요", ["배송조회", "환불조회", "적립금문의"]),
    ("self (control)", "배송 상태 확인해주세요", ["배송조회"]),
    ("self (control)", "배송 중인데 주소 바꿀 수 있어요?", ["배송지변경"]),
]

LABEL_LIST = "\n".join(f"- {k}: {v}" for k, v in LABELS.items())
RULES = """규칙:
1. 고객이 원하는 행동(취소·반품·교환·주소 변경)이 드러나면, 문장에 '배송'이라는 단어가 있어도 그 행동 의도를 반드시 포함한다.
2. 질문이 여러 개면 의도를 모두 포함한다. 하나라도 빠뜨리면 안 된다.
3. '~이면 취소', '안 보냈으면 안 받을래요' 같은 조건부 요청도 행동 의도로 분류한다."""

FEW_SHOT = [  # eval·hard 세트와 겹치지 않는 예시
    ("결제한 거 취소하고 싶은데 아직 상품준비중이에요", [{"intent": "주문취소", "evidence": "결제한 거 취소하고 싶은데"}]),
    ("가방 언제 도착해요? 그리고 쿠폰 남은 거 있어요?",
     [{"intent": "배송조회", "evidence": "언제 도착해요"}, {"intent": "쿠폰문의", "evidence": "쿠폰 남은 거 있어요"}]),
    ("배송 오면 그냥 반송할게요, 돈 돌려주세요", [{"intent": "반품문의", "evidence": "반송할게요, 돈 돌려주세요"}]),
]


def schema(with_evidence):
    item = ({"type": "object", "properties": {"intent": {"type": "string", "enum": NAMES}, "evidence": {"type": "string"}},
             "required": ["intent", "evidence"], "additionalProperties": False}
            if with_evidence else {"type": "string", "enum": NAMES})
    return {"type": "json_schema", "json_schema": {"name": "intents", "strict": True, "schema": {
        "type": "object", "properties": {"intents": {"type": "array", "items": item, "minItems": 1}},
        "required": ["intents"], "additionalProperties": False}}}


def call(messages, **kw):
    t0 = time.time()
    r = client.chat.completions.create(model=MODEL, messages=messages, temperature=0, max_tokens=300, **kw)
    return r.choices[0].message.content or "", time.time() - t0, r.usage.prompt_tokens + r.usage.completion_tokens


def method_a(q):
    """베이스라인: 라벨 하나만 자유 텍스트로 출력 → 처음 등장하는 라벨로 파싱"""
    out, sec, tok = call([{"role": "user", "content": f"고객 문의의 의도를 다음 중 하나로 분류해. 라벨만 출력해.\n{', '.join(NAMES)}\n\n문의: {q}"}])
    hits = sorted((out.find(n), n) for n in NAMES if n in out)
    return [hits[0][1]] if hits else [], sec, tok


def method_b(q):
    """구조화 출력(json_schema) + 다중 라벨 + 라벨 정의 + 판별 규칙"""
    sys_msg = f"너는 이커머스 고객 문의의 의도를 분류한다. 해당하는 의도를 모두 고른다.\n\n의도 목록:\n{LABEL_LIST}\n\n{RULES}"
    out, sec, tok = call([{"role": "system", "content": sys_msg}, {"role": "user", "content": q}], response_format=schema(False))
    return json.loads(out)["intents"], sec, tok


def method_c(q):
    """B + 의도마다 근거 문구(evidence) 인용 + few-shot 3개"""
    sys_msg = (f"너는 이커머스 고객 문의의 의도를 분류한다. 해당하는 의도를 모두 고르고, 각 의도마다 근거가 되는 고객 문구를 그대로 인용한다.\n\n"
               f"의도 목록:\n{LABEL_LIST}\n\n{RULES}")
    msgs = [{"role": "system", "content": sys_msg}]
    for ex_q, ex_a in FEW_SHOT:
        msgs += [{"role": "user", "content": ex_q}, {"role": "assistant", "content": json.dumps({"intents": ex_a}, ensure_ascii=False)}]
    out, sec, tok = call(msgs + [{"role": "user", "content": q}], response_format=schema(True))
    return list(dict.fromkeys(i["intent"] for i in json.loads(out)["intents"])), sec, tok


def score(rows):
    n = len(rows)
    exact = sum(set(p) == set(g) for _, _, g, p in rows)
    recall = sum(len(set(p) & set(g)) / len(g) for _, _, g, p in rows) / n
    extra = sum(len(set(p) - set(g)) for _, _, g, p in rows)
    cancel = [(g, p) for _, _, g, p in rows if "주문취소" in g]
    multi = [(g, p) for _, _, g, p in rows if len(g) > 1]
    return {
        "정확 일치": f"{exact}/{n}",
        "의도 재현율": f"{recall:.0%}",
        "불필요 라벨": extra,
        "취소 탐지": f'{sum("주문취소" in p for _, p in cancel)}/{len(cancel)}',
        "복합 전부 포착": f"{sum(set(g) <= set(p) for g, p in multi)}/{len(multi)}",
    }


if __name__ == "__main__":
    eval_rows = [json.loads(line) for line in (ROOT / "data/eval/eval_public.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    sets = {
        "eval": [(e["id"], e["query"], e["expected"]["intents"]) for e in eval_rows],
        "hard": [(src, q, g) for src, q, g in HARD],
    }
    methods = {"A 단일 라벨(베이스라인)": method_a, "B 구조화 다중 라벨": method_b, "C B+근거+few-shot": method_c}
    results = {}
    for mname, fn in methods.items():
        for sname, cases in sets.items():
            rows, secs, toks = [], [], []
            for cid, q, gold in cases:
                pred, sec, tok = fn(q)
                rows.append((cid, q, gold, pred))
                secs.append(sec)
                toks.append(tok)
            results[(mname, sname)] = rows
            s = score(rows)
            print(f"[{mname} | {sname}] " + " · ".join(f"{k} {v}" for k, v in s.items())
                  + f" · 평균 {sum(secs) / len(secs):.2f}초 · 평균 {sum(toks) / len(toks):.0f} tokens")

    print("\n어려운 문장별 예측 (A / B / C)")
    for i, (src, q, gold) in enumerate(sets["hard"]):
        preds = [results[(m, "hard")][i][3] for m in methods]
        marks = ["✅" if set(p) == set(gold) else "❌" for p in preds]
        print(f"- {q}  정답={gold}\n    " + " | ".join(f"{mk} {p}" for mk, p in zip(marks, preds)))

    print("\neval 오답 (B 기준)")
    for cid, q, gold, pred in results[("B 구조화 다중 라벨", "eval")]:
        if set(pred) != set(gold):
            print(f"- {cid} {q}  정답={gold} 예측={pred}")
