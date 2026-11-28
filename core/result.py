"""모든 버전이 돌려주는 실행 결과 — 평가 러너와 데모 화면이 이 형식만 보고 동작"""
from dataclasses import dataclass, field


@dataclass
class Result:
    answer: str = ""
    action: str = "answer"            # answer / escalate / confirm / clarify
    escalation_code: str | None = None
    intents: list[str] | None = None  # 의도 분석을 하는 버전만 채움
    tool_calls: list[dict] = field(default_factory=list)  # {"tool", "args", "result"}
    docs: list[dict] = field(default_factory=list)        # 검색해서 본 문서의 메타데이터
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    trace: list[str] = field(default_factory=list)        # 단계별 메모 (원인 추적용)
    draft_answer: str | None = None   # 검증·보정 전 LLM 1차 답변 (조정기록 C13 '1차정답률'). 워크플로가 채움
    patched: bool | None = None       # 코드 보정(템플릿 덧붙임·위험 문장 삭제)이 붙었나 (C13 '보정률'). fact_guard 버전만 채움
    spans: dict | None = None                             # tracing 켜면 core.trace.Tracer.export() (단계·시각·판단·근거)
    tracer: object = field(default=None, repr=False, compare=False)  # Tracer 가 스스로 붙음 (core/llm.py 가 호출 단위 기록에 사용)
