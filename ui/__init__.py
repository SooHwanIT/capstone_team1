"""데모 화면(app.py) 헬퍼 — 실행 결과를 화면용으로 맞추고 탭별로 그린다

- common.py      : 버전 실행, Result / runs 행 → 화면용 dict(view), 문서·FAQ 메타데이터, 단계 정보
- pipeline.py    : 파이프라인 타임라인 (단계별 소요 · LLM/코드 · 판단 · 이유 · 근거)
- result_view.py : 답변 · action · 도구 · 문서 · 가드 · 검증 보정 · 정답 비교
- scoreboard.py  : 점수판 (runs/ 버전별 최신 실행) · 정확도↔비용 차트
- failures.py    : 실패 분석 (evaluation.explain_failures)
- architecture.py: 파이프라인 구성도 · LLM↔코드 책임 분리 · 조정 기록 요약
"""
