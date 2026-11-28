"""정책 문서 검색"""
import re

from core.data import POLICY_DOCS


def bigrams(s):
    s = re.sub(r"\s+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def is_active(meta, today):
    """고객 안내에 써도 되는 문서인지: approved + 적용 기간 안"""
    if meta.get("status") != "approved":
        return False
    start, end = meta.get("effective_from"), meta.get("effective_to")
    return (start is None or start <= today) and (end is None or today <= end)


def search_policies(query, k=3, today=None):
    """글자 2개 단위 겹침으로 상위 k개. today 를 주면 현재 유효한 문서만 후보로 씀 (None 이면 베이스라인: 전체)"""
    pool = POLICY_DOCS if today is None else [d for d in POLICY_DOCS if is_active(d["meta"], today)]
    q = bigrams(query)
    return sorted(pool, key=lambda d: len(q & bigrams(d["text"])), reverse=True)[:k]
