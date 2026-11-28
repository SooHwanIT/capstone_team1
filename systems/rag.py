"""v0 Naive RAG — 03_naive_rag.py 와 같은 흐름 (검색 3개 + LLM 1회, 대화 이력 없음)"""
from core.llm import chat
from core.result import Result
from core.search import search_policies

PROMPT = """다음 문서를 참고하여 고객 질문에 답변하세요.

참고 문서:
{context}

고객 질문:
{question}
"""


def run(query, session, history=None, opts=None):
    res = Result()
    docs = search_policies(query)
    res.docs = [d["meta"] for d in docs]
    prompt = PROMPT.format(context="\n\n".join(d["text"] for d in docs), question=query)
    res.answer = chat(res, [{"role": "user", "content": prompt}]).content or ""
    return res
