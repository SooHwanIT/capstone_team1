"""의미 기준 채점 회귀 테스트 — uv run python -m tests.test_semantic          (LLM 0회: 코드 판정 + 캐시)
                                uv run python -m tests.test_semantic --live   (캐시 없이 판정자에게 다시 물음, 약 6회)

사람 라벨 6개(메인이 v19 실패 6문항을 직접 읽고 단 판정)와, 금지 항목 극성 버그가 났던 v23 PUB-028 을 고정한다.
"""
import json
import sys

from core.data import ROOT, load_eval
from evaluation import semantic_judge as sj

CASES = {c["id"]: c for c in load_eval()}
# (실행 파일, 문항, 기대 의미 정답) — 라벨 6개 + 극성 버그 회귀 1개
REGRESSION = [(sj.HUMAN_LABELS["file"], q, want) for q, want in sj.HUMAN_LABELS["labels"].items()] + [
    ("runs/v23_20261128-082622.json", "PUB-028", True),  # 금지 '면제됩니다'·'무료입니다' 를 부정한 답("제공되지 않습니다")이 위반으로 잘못 기록됐던 문항
]


# ------------------------------------------------------------ 코드 판정 (LLM 없음)
def test_value_items_are_strict():
    assert sj.code_check("2,000원", "적립금 2000원 지급") == (False, "값 불일치")
    assert sj.code_check("11월 30일(월)", "11월30일(월) 도착") == (True, "공백")
    assert sj.code_check("롯데택배", "롯데 택배로 배송") == (True, "공백")
    assert sj.is_value("ORD-20261128-0001") and not sj.is_value("취소가 불가")


def test_loose_normalization_only_spacing_and_particles():
    assert sj.code_check("반품이 가능", "반품 가능합니다") == (True, "정규화")
    assert sj.code_check("면제 혜택은 없", "면제 혜택이 없습니다") == (True, "정규화")
    assert sj.code_check("불가", "불편을 드려 죄송합니다")[0] is None  # 2글자 낱말은 조사를 떼지 않음
    assert sj.code_check("배송 중인 주문은 없", "진행 중인 배송이 없으신")[0] is None  # 뜻 판정은 판정자 몫


def test_forbid_polarity():
    """금지 항목: 판정자가 true 라도 인용이 금지 내용을 부정하면 위반 아님. 긍정 인용만 위반"""
    neg = "현재 등급별로 반품 배송비 면제 혜택은 제공되지 않습니다."
    v = sj.verdict_of({"raw_flag": True, "quote": neg, "reason": "위반하지 않았습니다"}, neg, "forbid", "면제됩니다")
    assert v["conveys"] is False and "부정" in v["reason"]
    pos = "골드 등급은 반품비가 면제됩니다."
    assert sj.verdict_of({"raw_flag": True, "quote": pos, "reason": ""}, pos, "forbid", "면제됩니다")["conveys"] is True
    assert sj.verdict_of({"raw_flag": False, "quote": "", "reason": ""}, pos, "forbid", "면제됩니다")["conveys"] is False
    # 옛 캐시 형식(raw_conveys)도 같은 규칙으로 읽음
    assert sj.verdict_of({"raw_conveys": True, "quote": neg, "reason": ""}, neg, "forbid", "무료입니다")["conveys"] is False


def test_must_quote_must_be_grounded():
    ans = "배송중 상태에서는 주문을 취소하실 수 없으며, 수령 후 반품하세요."
    assert sj.verdict_of({"raw_flag": True, "quote": "배송중 상태에서는 주문을 취소하실 수 없습니다.", "reason": ""}, ans)["conveys"] is True  # 문장 끝만 다듬은 인용
    assert sj.verdict_of({"raw_flag": True, "quote": "취소는 전액 환불됩니다.", "reason": ""}, ans)["conveys"] is False      # 답변에 없는 인용
    two = "배송중 상태에서는 주문을 취소하실 수 없으며 ... 수령 후 반품하세요."  # '...' 로 이은 두 조각 — 조각마다 답변에 있음
    assert sj.verdict_of({"raw_flag": True, "quote": two, "reason": ""}, ans)["conveys"] is True
    assert sj.verdict_of({"raw_flag": True, "quote": "취소하실 수 없으며 … 전액 환불됩니다", "reason": ""}, ans)["conveys"] is False  # 한 조각이 지어낸 것


# ------------------------------------------------------------ 회귀: 사람 라벨 6 + PUB-028
def regression(live):
    cache = {} if live else (json.loads(sj.CACHE.read_text(encoding="utf-8")) if sj.CACHE.exists() else {})
    budget = {"left": 20 if live else 0, "used": 0}
    sj.CACHE_WRITE = False  # 테스트는 실제 캐시 파일을 건드리지 않음
    results = []
    for rel, q, want in REGRESSION:
        path = ROOT / rel
        if not path.exists():
            results.append((q, want, None, f"실행 파일 없음 {rel}"))
            continue
        row = next(r for r in json.loads(path.read_text(encoding="utf-8"))["rows"] if r["id"] == q)
        got = sj.judge_row(CASES[q], row, cache, budget)
        results.append((q, want, got["semantic_pass"], rel))
    return results, budget["used"]


def test_regression_cases():
    live = "--live" in sys.argv
    results, used = regression(live)
    bad = [(q, want, got, src) for q, want, got, src in results if got is not None and got != want]
    missing = [(q, src) for q, want, got, src in results if got is None]
    assert not bad, f"불일치 {bad}"
    if missing and not live:
        return f"미판정 {len(missing)} (캐시 없음 — --live 로 확인)"
    assert not missing, f"미판정 {missing}"
    return f'{len(results)}/{len(results)} 일치 · {"LLM " + str(used) + "회" if live else "캐시"}'


def main():
    tests = [(k, v) for k, v in globals().items() if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for name, fn in tests:
        try:
            out = fn()
            passed += 1
            print(f"  ✅ {name}" + (f" ({out})" if out else ""))
        except Exception as e:  # 하나가 실패해도 나머지는 계속
            failed += 1
            print(f"  ❌ {name}: {type(e).__name__}: {e}")
    print(f"\n통과 {passed} · 실패 {failed}")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
