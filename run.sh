#!/usr/bin/env bash
# A사 상담 AI (캡스톤 1조) 실행기 - macOS / Linux.  터미널에서:  bash run.sh
# 순서: uv 확인 -> LLM 터널(내 PC의 localhost:8000) -> 팀 API 키(.env) -> 패키지·임베딩 모델 -> 앱 실행
set -euo pipefail
cd "$(dirname "$0")"
export HF_HUB_DISABLE_SYMLINKS_WARNING=1
export PYTHONIOENCODING=utf-8   # Windows 의 Git Bash 에서 실행해도 한글이 깨지지 않게

TUNNEL_HOST="${TUNNEL_HOST:-}"   # 계정@서버주소. 비어 있으면 실행할 때 물어봄
PLACEHOLDER='전달받은API키입력'

step() { printf '\n\033[36m[%s/5] %s\033[0m\n' "$1" "$2"; }
ok() { printf '\033[32m%s\033[0m\n' "$1"; }
warn() { printf '\033[33m%s\033[0m\n' "$1"; }
die() { printf '\n\033[31m%s\033[0m\n' "$1"; exit 1; }
yes_no() { local a; read -r -p "$1 (y/n) " a || return 1; [[ "$a" =~ ^([yY]|yes|YES|ㅛ|예|네)$ ]]; }
port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

echo '============================================================'
echo ' A사 상담 AI (캡스톤 1조) 실행기'
echo ' 준비물: 터널 비밀번호(환경설정 PDF 3-0), 팀 API 키'
echo '============================================================'

# ---------------------------------------------------------------- 1. uv
step 1 'uv (파이썬 패키지 관리자) 확인'
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo 'uv 가 설치되어 있지 않습니다. 공식 설치 스크립트(https://astral.sh/uv)로 설치할 수 있습니다.'
  yes_no 'uv 를 지금 설치할까요?' || die 'uv 를 설치한 뒤 다시 실행해 주세요: https://docs.astral.sh/uv/'
  curl -LsSf https://astral.sh/uv/install.sh | sh
  command -v uv >/dev/null 2>&1 || die 'uv 설치를 확인하지 못했습니다. 터미널을 새로 열고 다시 실행해 주세요.'
fi
uv --version

# ---------------------------------------------------------------- 2. LLM 터널
step 2 'LLM 서버 터널 (localhost:8000)'
STARTED_TUNNEL=""
close_tunnel() {
  if [ -n "$STARTED_TUNNEL" ]; then
    pkill -f "8000:localhost:8000 $TUNNEL_HOST" 2>/dev/null || true
    echo '실행기가 연 SSH 터널을 닫았습니다.'
  fi
}
trap close_tunnel EXIT
if port_open 8000; then
  echo '이미 열려 있습니다.'
else
  command -v ssh >/dev/null 2>&1 || die 'ssh 가 없습니다. OpenSSH 클라이언트를 설치한 뒤 다시 실행해 주세요.'
  echo ' - 처음 접속이면 "continue connecting (yes/no)?" 에 yes 입력'
  echo ' - 비밀번호(환경설정 PDF 3-0) 입력. 입력해도 화면에 보이지 않습니다.'
  echo ' - 터널은 백그라운드로 열리고, 이 실행기를 끝내면 함께 닫힙니다.'
  if [ -z "$TUNNEL_HOST" ]; then
    read -r -p '서버 주소(계정@주소, 환경설정 PDF 3-0): ' TUNNEL_HOST || true
  fi
  if [ -n "$TUNNEL_HOST" ] && ssh -f -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
         -L 8000:localhost:8000 "$TUNNEL_HOST"; then
    STARTED_TUNNEL=1
    for _ in $(seq 1 20); do port_open 8000 && break; sleep 0.5; done
  fi
  if port_open 8000; then
    ok '터널이 연결되었습니다.'
  else
    warn '터널이 연결되지 않았습니다. 터널 없이도 점수판·실패 분석·아키텍처 탭은 볼 수 있지만 상담은 할 수 없습니다.'
    yes_no '터널 없이 계속할까요?' || exit 1
  fi
fi
TUNNEL_UP=""
port_open 8000 && TUNNEL_UP=1

# ---------------------------------------------------------------- 3. 팀 API 키
step 3 '팀 API 키 (.env)'
if [ ! -f .env ]; then
  cp .env.example .env
  echo '.env.example 을 복사해 .env 를 만들었습니다.'
fi
get_key() { sed -n 's/^[[:space:]]*LLM_API_KEY[[:space:]]*=//p' .env | head -n 1 | tr -d "\r\"' "; }
set_key() {
  local tmp; tmp=$(mktemp)
  if grep -q '^[[:space:]]*LLM_API_KEY[[:space:]]*=' .env; then
    K="$1" awk '/^[[:space:]]*LLM_API_KEY[[:space:]]*=/ { if (!done) print "LLM_API_KEY=" ENVIRON["K"]; done=1; next } { print }' .env > "$tmp"
  else
    cat .env > "$tmp"; printf 'LLM_API_KEY=%s\n' "$1" >> "$tmp"
  fi
  mv "$tmp" .env
}
key_status() {  # 200 = 통과, 401/403 = 틀린 키, 000 = 응답 없음
  curl -s -o /dev/null -m 15 -w '%{http_code}' -H "Authorization: Bearer $1" http://localhost:8000/v1/models || true
}
key=$(get_key)
while :; do
  if [ -z "$key" ] || [ "$key" = "$PLACEHOLDER" ] || LC_ALL=C grep -q '[^!-~]' <<<"$key"; then
    echo '강의에서 받은 팀 API 키(LLM_API_KEY)를 붙여 넣고 Enter 를 누르세요.'
    echo '입력해도 화면에 보이지 않으며, 이 PC의 .env 파일에만 저장됩니다.'
    read -r -s -p '팀 API 키: ' key; echo
    key=$(printf '%s' "$key" | tr -d '[:space:]')
    [ -n "$key" ] || continue
    set_key "$key"
    echo '.env 에 저장했습니다.'
  fi
  if [ -z "$TUNNEL_UP" ]; then warn '터널이 없어 키가 맞는지는 확인하지 못했습니다.'; break; fi
  code=$(key_status "$key")
  if [ "$code" = 401 ] || [ "$code" = 403 ]; then
    warn "서버가 이 키를 거절했습니다 (HTTP $code). 다시 입력해 주세요."
    key=""
    continue
  fi
  if [ "$code" = 200 ]; then ok '서버에서 키를 확인했습니다.'; else warn "키 확인 응답이 예상과 다릅니다 (HTTP $code). 일단 계속합니다."; fi
  break
done

# ---------------------------------------------------------------- 4. 패키지 · 임베딩 모델
step 4 '패키지와 임베딩 모델 준비 (처음 한 번은 몇 분 걸립니다)'
uv sync || die 'uv sync 에 실패했습니다. 위 메시지를 확인해 주세요.'
# 모델을 건너뛰거나 받기에 실패해도 앱은 실행됨 (해당 기능만 꺼짐) -> 종료 코드는 보지 않음
uv run python scripts/prepare_models.py || true

# ---------------------------------------------------------------- 5. 앱 실행
step 5 '상담 AI 실행'
port=8501
while port_open "$port" && [ "$port" -lt 8530 ]; do port=$((port + 1)); done
url="http://localhost:$port"
echo "잠시 후 브라우저에서 $url 이 열립니다."
echo '첫 화면은 검색 색인·임베딩 모델 준비로 몇 분 걸릴 수 있습니다 (화면 위에 "준비 중" 표시, 앱이 메모리 약 3GB 사용).'
echo '끝내려면 이 창에서 Ctrl+C 를 누르세요.'
if [ -z "${RUN_NO_BROWSER:-}" ]; then
  (
    for _ in $(seq 1 180); do
      if port_open "$port"; then
        if command -v open >/dev/null 2>&1; then open "$url"
        elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$url" >/dev/null 2>&1
        fi
        exit 0
      fi
      sleep 1
    done
  ) &
fi
# --server.address 127.0.0.1: 이 PC에서만 접속 (기본값은 모든 네트워크에 열려 같은 망의 다른 사람도 들어올 수 있음)
uv run streamlit run app.py --server.address 127.0.0.1 --server.port "$port" --server.headless true --browser.gatherUsageStats false
