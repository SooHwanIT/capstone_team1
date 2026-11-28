# capstone_team1 — E-commerce 고객 상담 AI 에이전트

인천대 IT 개발 진로캠프 캡스톤 1조.

- **최종 보고서**: [docs/최종보고서.md](docs/최종보고서.md) — v0~v24 버전별 개선, 실패→성공 사례, 유의미한 전환점, 통계, 실패한 실험과 이유
- **설계 문서**: [docs/아키텍처_설계.md](docs/아키텍처_설계.md) — 문제 정의, 구성도, LLM↔코드 책임 분리, 트레이드오프, 파이프라인 비전
- 영역별 설계·통합 결과: [docs/improvement/](docs/improvement/) (`00_메인_조정기록.md` = 영역 간 충돌과 결정)
- 버전별 측정: [runs/scoreboard.md](runs/scoreboard.md) · 과제 분석: [docs/과제분석.md](docs/과제분석.md)

## 폴더 구조

```
capstone_team1/
├── .env                ← LLM 주소·키 (git 제외, .env.example 참고)
├── llm_client.py       ← 공통 연결 코드 (from llm_client import client, MODEL)
├── 01_chat.py          ← 예제 1: 기본 호출 / 연결 확인
├── 02_tool_calling.py  ← 예제 2: Tool Calling 반복 구조
├── 03_naive_rag.py     ← 예제 3: Naive RAG (Baseline A의 출발점)
├── app.py              ← 데모 화면 (Streamlit): 상담·버전 비교·점수판·실패 분석·아키텍처 (ui/ 헬퍼)
├── systems/            ← 버전 목록(__init__.py STEPS = 플래그 누적)과 파이프라인(workflow.py)
├── core/               ← 공통 부품: tools·data·llm·result + 영역 모듈
│                          (retrieval 검색 · intent 의도 · live 연동 · rules 규칙 · verify 신뢰성
│                           · guard 보안 · perf 성능 · trace 운영)
├── evaluation/         ← run_eval(평가·점수판) · explain_failures(실패 분류·버전 비교) · consistency(반복 일관성)
├── tests/              ← 영역별 오프라인 테스트 (uv run python -m tests.test_<영역>, LLM 없음)
├── runs/               ← 버전별 실행 기록, scoreboard.md, security_cases/ (보안셋 결과)
├── docs/               ← 과제 분석, 연구, 아키텍처 설계, improvement/ 영역별 제안서
├── experiments/        ← 연구용 실험 스크립트 (의도 분류, 복합 질문, 검색 방법 비교)
└── data/
    ├── knowledge/      ← 정책 문서 5개(.md), faq.json, consultation_history.json
    ├── system/         ← products, customers, orders, shipments, coupons, product_return_conditions
    └── eval/           ← eval_public.jsonl, security_cases.jsonl (자체 보안·예외셋)
```

## 실행 방법

### 1. LLM 서버 터널 열기 (별도 터미널에서, 켜 둔 채로 유지)

```powershell
ssh -N -L 8000:localhost:8000 tunnel@117.16.244.167
```

비밀번호는 환경설정 PDF 3-0 참고. 입력 후 아무 반응이 없으면 정상입니다.

### 2. `.env` 준비

처음 clone 한 팀원은 `.env.example` 을 복사해 `.env` 를 만들고 팀 API 키를 넣습니다.

```powershell
Copy-Item .env.example .env
```

### 3. 서버 확인 · 예제 실행 (새 터미널에서)

```powershell
uv sync
```

```powershell
uv run python 01_chat.py
```

```powershell
uv run python 02_tool_calling.py
```

```powershell
uv run python 03_naive_rag.py
```

### 4. 데모 화면 (Streamlit)

```powershell
uv run streamlit run app.py
```

브라우저에서 http://localhost:8501 을 엽니다. 첫 로딩은 검색용 형태소 분석기(Kiwi) 준비로 20~30초 걸릴 수 있습니다.
- **상담**: 왼쪽에서 버전(v0~v15)·로그인 고객·현재 시각·평가셋 예시를 고릅니다. 답변 아래에 단계별 파이프라인 타임라인(LLM/코드 구분, 판단·이유·근거 문서), 도구 호출, 본 문서, 가드·검증 개입, 정답 비교가 나옵니다.
- **버전 비교**: 같은 질문을 두 버전으로 나란히 실행하거나 저장된 실행끼리 비교합니다.
- **점수판**: 버전별 지표와 정확도↔비용 산점도, 단계별 소요 시간.
- **실패 분석**: 두 버전 사이 고쳐진/깨진 문항과 원인 분류.
- **아키텍처**: 버전별 구성도와 LLM↔코드 책임 분리 표.
- 상담·버전 비교(새 실행)는 LLM 터널이 열려 있어야 합니다. 점수판·실패 분석·아키텍처는 저장된 기록만 읽습니다.

### 5. 평가

```powershell
uv run python -m evaluation.run_eval v14
```

```powershell
uv run python -m evaluation.run_eval v14 --cases data/eval/security_cases.jsonl
```

```powershell
uv run python -m evaluation.explain_failures v8 v14
```

- 공개셋 실행은 `runs/<버전>_<시각>.json` 에 저장되고 `runs/scoreboard.md` 가 갱신됩니다. 보안셋 등 다른 평가셋은 점수판에 섞이지 않습니다.
- 출력을 파일로 넘길 때 한글이 깨지면 `$env:PYTHONIOENCODING='utf-8'` 를 먼저 설정하세요.

## 선택 패키지 (팀 설계에 따라 추가)

| 목적 | 설치 |
| --- | --- |
| 임베딩 (로컬) | `uv add sentence-transformers` (설치됨) |
| Vector DB | `uv add chromadb` 또는 `uv add faiss-cpu` (문서 수가 적어 현재는 numpy 로 충분) |
| 키워드 검색 (BM25) | `uv add rank-bm25` (설치됨) |
| 한국어 형태소 분석 (BM25 토큰화) | `uv add kiwipiepy` (설치됨) |
| Structured Output 검증 | `uv add pydantic` (openai 의존성으로 이미 설치됨) |
| MCP 도구 서버 | `uv add mcp` |
| 데모 화면 | `uv add streamlit` (설치됨) |
