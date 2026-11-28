"""core/official_wording.py 오프라인 테스트 (LLM 없음) — uv run python -m tests.test_official_wording

1. 출처: 모든 결론 문구·핵심 표기가 허용 출처(approved·유효·비공개 아님 정책 / 게시중·근거 유효 FAQ) 본문의 부분 문자열
2. 선택 규칙: 대체는 '같은 결론'(수치·부정·가능 표지·대상어)만, 같은 결론인 FAQ 가 있는데 유지하면 이유가 적혀 있어야 함
3. 49개 유형 전부 같은 규칙 · confirm 질문은 그대로 · 플래그를 안 쓰면 v16 결론 문장이 그대로
평가셋 문구는 쓰지 않는다 (판정은 정책·FAQ 원문과 규칙 판단 결과만).
"""
import sys

from core import official_wording as ow, rules
from tests.test_rules import _all_decisions


def test_audit_clean():
    assert ow.problems() == [], ow.problems()


def test_every_type_has_a_decision_and_allowed_sources():
    rows = ow.table()
    assert len(rows) == len(ow.TYPES) == 50 and len(rules.CANON) == 49  # v16 49개 + 50번째(등급 혜택 없음)
    for key in rules.CANON:
        phrases, cores, templates = ow.entry(key)
        for src, text in list(phrases) + [c for c in cores if c[0]]:
            if src.startswith("FAQ-"):
                faq = ow.FAQS[src]
                assert faq["status"] == "published" and all(ow.policy_ok(d) for d in faq["related_docs"]), (key, src)
                assert ow.key_docs(key) & set(faq["related_docs"]), (key, src)
            else:
                assert ow.policy_ok(src), (key, src)
            assert text in ow.source_text(src), (key, src, text)
        for tpl in templates.values():
            assert all(f"<p{i + 1}>" in tpl for i in range(len(phrases))), (key, tpl)


def test_counts_and_confirm_unchanged():
    kinds = [r[1] for r in ow.table()]
    assert kinds.count("대체") + kinds.count("부분 대체") == len(ow.REPLACEMENTS) == 27
    assert ow.entry("확인 요청") == rules.CANON["확인 요청"]  # C18: confirm 질문은 바꾸지 않음
    assert all(ow.entry(k) == rules.CANON[k] for k in rules.CANON if k not in ow.REPLACEMENTS)


def test_same_conclusion_rule():
    """같은 판정만 대체: 수치·부정·가능 표지·대상어 중 하나라도 다르면 아님"""
    same = ow.same_conclusion("냉동식품은 단순변심 반품 불가합니다", "냉동식품은 단순변심 반품이 불가합니다", ("냉동식품", "단순변심 반품"))
    assert same
    assert ow.same_conclusion("상태에서는 취소할 수 없으며", "상태에서는 취소가 불가합니다", ("취소",))  # 없/불가 = 같은 부정 판정
    assert not ow.same_conclusion("취소할 수 없습니다", "취소 가능합니다", ("취소",))           # 판정 반대
    assert not ow.same_conclusion("7일 이내 신청할 수 있습니다", "14일 이내 신청 가능합니다", ())  # 수치 다름
    assert not ow.same_conclusion("신선식품은 단순변심 반품이 불가합니다", "냉동식품은 단순변심 반품이 불가합니다",
                                  ("신선식품", "단순변심 반품"))                                 # 대상 다름
    assert not ow.same_conclusion("주문제작 상품은 단순변심 취소·반품이 불가합니다",
                                  "결제완료 상태에서만 취소 가능하며, 이후에는 취소·반품이 불가합니다", ("취소·반품",))  # 판정이 섞임


def test_fragment_shapes():
    for key, (_, faq_phrases, _, _) in ow.REPLACEMENTS.items():
        assert all(ow.fragment_ok(f, t) for f, t in faq_phrases), key
    assert not ow.fragment_ok("FAQ-043", "단순변심 반품이")  # 문장 중간 조각은 안 됨


def test_kept_types_explain_every_matching_faq():
    """유지 유형에서 자동 판정을 통과한 FAQ 문장은 모두 MANUAL_REJECT 에 이유가 있어야 함 (FAQ 우선 규칙의 일관성)"""
    for key in rules.CANON:
        for _, passing, _ in ow.rejections(key):
            assert all(fid in ow.MANUAL_REJECT.get(key, {}) for fid, _ in passing), (key, passing)
    assert set(ow.MANUAL_REJECT) == {"반품·신선하자", "반품·정책"}


def test_official_conclusions_quote_sources():
    """규칙 판단 전체에서 공식 문구 결론 문장은 쓰인 구절을 그대로 포함하고, 정책·FAQ 핵심 표기를 모두 허용 표기로 가짐"""
    n = changed = 0
    for d in _all_decisions():
        for (key, sentence, alts), (_, old, old_alts) in zip(ow.conclusions(d), d.conclusions()):
            phrases, cores, _ = ow.entry(key)
            assert all(text in sentence for _, text in phrases) and "<" not in sentence, (key, sentence)
            assert set(old_alts[1:]) <= set(alts), (key, alts)  # v16 정책 핵심 표기도 계속 충족 표기
            n += 1
            changed += sentence != old
    assert n > 200 and changed > 50


def test_conclusion_items_and_fact_shape():
    o = next(o for o in __import__("core.data", fromlist=["ORDER_LIST"]).ORDER_LIST if o["status"] == "결제완료")
    ds = rules.decide(["주문취소"], [o], __import__("tests.test_rules", fromlist=["NOW"]).NOW)
    items = ow.conclusion_items(ds, confirm=True)
    v16 = rules.conclusion_items(ds, confirm=True)
    assert [i[1] for i in items] == [i[1] for i in v16] and items[-1] == v16[-1]  # 확인 질문은 v16 과 같음
    fact = ow.fact(ds[0])
    assert set(fact) >= {"판단", "결론", "근거", "결론 문장"}
    assert rules.CANON["취소·출고후"][0][0][0] == "REF-003"  # 모듈을 불러도 v16 사전은 그대로 (플래그 off 불변)


def test_grade_benefit_type_50():
    """50번째 유형: 묻는 혜택이 현행 TOS-005 자기 등급 행에 없으면 '없음'. 반품비 면제는 FAQ-076, 그 외는 표 셀 그대로.
    특정 등급을 코드에 두지 않고, 폐기된 TOS-006(골드 반품비 면제)은 출처가 될 수 없음"""
    table = ow.grade_table()
    assert set(table) == {"일반", "실버", "골드", "VIP"} and not ow.policy_ok("TOS-006")
    tos = ow.policy_text("TOS-005")
    assert all(cell in tos for row in table.values() for cell in row)
    assert ow.faq_ok(ow.FAQS["FAQ-076"]) and ow.GRADE_FAQ[1] in ow.FAQS["FAQ-076"]["answer"]
    for grade in table:  # 반품비 면제는 어느 등급에도 없음 → 모두 FAQ-076 결론
        d = ow.grade_benefit(grade, "반품비 면제")
        (_, sentence, alts), = ow.conclusions(d)
        assert d.verdict == rules.IMPOSSIBLE and sentence.startswith(ow.GRADE_FAQ[1]) and "면제 혜택은 없" in alts
        assert table[grade][2] in sentence  # 그 등급의 현행 월 쿠폰 셀 그대로
    silver = ow.grade_benefit("실버", "무료배송 쿠폰")  # 표에 없음 → 표 셀 인용 결론
    assert silver.verdict == rules.IMPOSSIBLE and "5% 할인쿠폰 1장" in ow.conclusions(silver)[0][1]
    gold = ow.grade_benefit("골드", "무료배송 쿠폰")  # 표에 있음 → '없음' 결론 아님
    assert gold.verdict == rules.INFO and not ow.conclusions(gold)
    assert ow.asked_benefits("VIP 는 반품비 면제돼요?") == ["반품비 면제"]
    assert ow.asked_benefits("반품 배송비 무료로 해 주나요") == ["반품비 면제"]  # '무료'가 있어도 반품비 질문이면 반품비 면제
    assert ow.asked_benefits("실버도 무료배송 쿠폰 나와요?") == ["무료배송 쿠폰"]
    assert ow.grade_problems() == []


def test_rules_integration_flag():
    """v23 연결: official=True 면 rules 가 공식 문구 사전을 쓰고 회원등급 의도에 등급 혜택 판단을 더함. 끄면 v16~v22 그대로"""
    from tests.test_rules import NOW, make_order
    fresh = make_order([("P043", 29000)], delivered="2026-11-28T05:54:00+09:00", delivery="새벽")
    d = rules.decide(["반품문의"], [fresh], NOW)[0]
    assert d.fact(canonical=True, official=True)["결론 문장"] == ["신선식품은 단순변심 반품이 불가합니다."]  # FAQ-043
    assert d.fact(canonical=True)["결론 문장"] == [rules.CANON["반품·신선"][0][0][1] + "."]                    # REF-010 (v16)
    assert rules.conclusion_items([d], official=True) == ow.conclusion_items([d])
    plain = rules.decide(["회원등급", "반품문의"], [], NOW, query="VIP 는 반품비 면제돼요?", grade="VIP")
    on = rules.decide(["회원등급", "반품문의"], [], NOW, query="VIP 는 반품비 면제돼요?", grade="VIP", official=True)
    assert [x.topic for x in plain] == ["반품 정책"] and [x.topic for x in on] == ["반품 정책", "회원 등급 혜택"]
    assert any(s.startswith(ow.GRADE_FAQ[1]) for _, s, _ in on[1].conclusions(official=True))
    assert rules.decide(["회원등급"], [], NOW, query="등급 혜택 알려주세요", grade="골드", official=True) == []  # 혜택 언급 없음


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, func in tests:
        try:
            func()
            print(f"  ✅ {name}")
        except Exception as e:
            failed += 1
            print(f"  ❌ {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} 통과")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
