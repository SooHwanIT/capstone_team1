"""Tool Calling 반복 루프 — LLM 이 도구를 요청하면 실행해서 결과를 돌려줌"""
import json

from core.llm import chat
from core.tools import SPECS

MAX_TURNS = 6  # 무한 반복 방지


def run_agent(res, toolbox, tool_names, system, history, query, max_turns=MAX_TURNS):
    messages = [{"role": "system", "content": system}] + list(history or []) + [{"role": "user", "content": query}]
    specs = [SPECS[n] for n in tool_names]
    for _ in range(max_turns):
        msg = chat(res, messages, tools=specs)
        if not msg.tool_calls:  # 도구 요청이 없으면 최종 답변
            res.answer = msg.content or ""
            return res
        messages.append(msg)
        for call in msg.tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            messages.append({"role": "tool", "tool_call_id": call.id, "content": toolbox.call_json(call.function.name, args)})
    res.answer = f"(도구 호출이 {max_turns}회를 넘어 중단했습니다)"
    return res
