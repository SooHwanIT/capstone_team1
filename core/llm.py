"""LLM 호출 래퍼 — 호출 횟수와 토큰을 Result 에 자동 집계"""
import time

from llm_client import client, MODEL


def chat(res, messages, purpose=None, **kw):
    kw.setdefault("temperature", 0)
    t0 = time.perf_counter()
    resp = client.chat.completions.create(model=MODEL, messages=messages, **kw)
    res.llm_calls += 1
    if resp.usage:
        res.prompt_tokens += resp.usage.prompt_tokens
        res.completion_tokens += resp.usage.completion_tokens
    if getattr(res, "tracer", None):  # 운영(8): span 안의 호출만 기록, 프롬프트 원문은 capture_io 일 때만 보관
        u = resp.usage
        res.tracer.record_llm(u.prompt_tokens if u else 0, u.completion_tokens if u else 0,
                              (time.perf_counter() - t0) * 1000, purpose, MODEL,
                              messages=messages, output=resp.choices[0].message.content)
    return resp.choices[0].message
