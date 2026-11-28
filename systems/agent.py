"""v1 이후의 에이전트 파이프라인 — 기능은 opts 플래그로 켠다 (플래그 없음 = v1 Naive Agent)"""
from core.agent import run_agent
from core.data import CUSTOMERS, session_now
from core.result import Result
from core.tools import BASE_TOOLS, ToolBox

WEEKDAYS = "월화수목금토일"

SYSTEM = """너는 이커머스 A사의 고객 상담원이야. 한국어로 친절하고 간결하게 답해.
주문·배송·반품 조건은 반드시 도구로 조회하고, 정책은 search_knowledge 로 찾아서 답해.
현재 시각: {now}
로그인 고객: {name} ({customer_id}, {grade} 등급)"""

# [tool_rules] 도구 사용 원칙
TOOL_RULES = """
원칙:
1. 고객이 주문번호를 말하지 않으면 먼저 list_orders 로 주문 목록을 조회해 대상 주문을 찾는다. 주문번호를 지어내거나 고객에게 되묻지 않는다.
2. 정책(배송비·반품·취소·쿠폰·등급·상담원 운영 시간 등)이 필요하면 search_knowledge 로 찾는다. 기억에 의존하지 않는다.
3. 대상 주문이 여러 개라 하나로 특정할 수 없으면 후보 주문을 보여주고 어느 주문인지 묻는다."""


def run(query, session, history=None, opts=None):
    opts = opts or {}
    if opts.get("workflow"):  # v4~: 도구 선택을 코드가 함
        from systems import workflow
        return workflow.run(query, session, history, opts)
    res = Result()
    customer = CUSTOMERS[session["customer_id"]]
    now = session_now(session)
    now_text = f"{now:%Y-%m-%d %H:%M} ({WEEKDAYS[now.weekday()]})"
    if opts.get("korean_dates"):
        now_text = f"{now.year}년 {now.month}월 {now.day}일({WEEKDAYS[now.weekday()]}) {now:%H:%M}"
    toolbox = ToolBox(res, customer["customer_id"], now, opts)
    system = SYSTEM.format(now=now_text, **customer)
    if opts.get("tool_rules"):
        system += TOOL_RULES
    return run_agent(res, toolbox, BASE_TOOLS, system, history, query)
