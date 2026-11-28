# A사 상담 AI (캡스톤 1조) 실행기 - Windows. run.bat 을 더블클릭하면 이 파일이 실행됩니다.
# 순서: uv 확인 -> LLM 터널(내 PC의 localhost:8000) -> 팀 API 키(.env) -> 패키지·임베딩 모델 -> 앱 실행
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
try { $Host.UI.RawUI.WindowTitle = 'A사 상담 AI (캡스톤 1조)' } catch {}
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = '1'

$EnvPath = Join-Path $PSScriptRoot '.env'
$Utf8 = New-Object System.Text.UTF8Encoding $false
$Placeholder = '전달받은API키입력'

function Write-Step([int]$n, [string]$text) { Write-Host ''; Write-Host "[$n/5] $text" -ForegroundColor Cyan }
function Stop-WithMessage([string]$msg) { Write-Host ''; Write-Host $msg -ForegroundColor Red; exit 1 }
function Confirm-Yes([string]$question) { (Read-Host "$question (y/n)").Trim() -match '^(y|yes|ㅛ|예|네)$' }

function Test-Port([int]$port) {
    # 닫힌 포트는 Windows 에서 거절까지 2초쯤 걸려서, 1초 안에 연결되지 않으면 닫힌 것으로 봄
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $c.BeginConnect('127.0.0.1', $port, $null, $null)
        if (-not $ar.AsyncWaitHandle.WaitOne(1000)) { return $false }
        $c.EndConnect($ar)
        return $true
    } catch { return $false } finally { $c.Close() }
}

function Read-Secret([string]$prompt) {
    $secure = Read-Host $prompt -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

function Get-EnvKey {
    foreach ($line in [System.IO.File]::ReadAllLines($EnvPath, $Utf8)) {
        if ($line -match '^\s*LLM_API_KEY\s*=(.*)$') { return $Matches[1].Trim().Trim('"').Trim("'") }
    }
    return ''
}

function Set-EnvKey([string]$key) {
    $out = New-Object System.Collections.Generic.List[string]
    $done = $false
    foreach ($line in [System.IO.File]::ReadAllLines($EnvPath, $Utf8)) {
        if ($line -match '^\s*LLM_API_KEY\s*=') {
            if (-not $done) { $out.Add("LLM_API_KEY=$key"); $done = $true }
        } else { $out.Add($line) }
    }
    if (-not $done) { $out.Add("LLM_API_KEY=$key") }
    [System.IO.File]::WriteAllLines($EnvPath, $out.ToArray(), $Utf8)
}

function Test-ApiKey([string]$key) {
    # 반환: 200 = 통과, 401/403 = 틀린 키, 0 = 응답 없음
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://localhost:8000/v1/models' -Headers @{ Authorization = "Bearer $key" } -TimeoutSec 15
        return [int]$r.StatusCode
    } catch {
        $resp = $_.Exception.Response
        if ($resp) { return [int]$resp.StatusCode }
        return 0
    }
}

Write-Host '============================================================'
Write-Host ' A사 상담 AI (캡스톤 1조) 실행기'
Write-Host ' 준비물: 터널 비밀번호(환경설정 PDF 3-0), 팀 API 키'
Write-Host '============================================================'

# ---------------------------------------------------------------- 1. uv
Write-Step 1 'uv (파이썬 패키지 관리자) 확인'
$uvDirs = @((Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:USERPROFILE '.cargo\bin'))
function Find-Uv {
    if (Get-Command uv -ErrorAction SilentlyContinue) { return $true }
    foreach ($d in $uvDirs) {
        if (Test-Path -LiteralPath (Join-Path $d 'uv.exe')) { $env:Path = "$d;$env:Path"; return $true }
    }
    return $false
}
if (-not (Find-Uv)) {
    Write-Host 'uv 가 설치되어 있지 않습니다. 공식 설치 스크립트(https://astral.sh/uv)로 설치할 수 있습니다.'
    if (-not (Confirm-Yes 'uv 를 지금 설치할까요?')) { Stop-WithMessage 'uv 를 설치한 뒤 다시 실행해 주세요: https://docs.astral.sh/uv/' }
    powershell -NoProfile -ExecutionPolicy ByPass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
    if (-not (Find-Uv)) { Stop-WithMessage 'uv 설치를 확인하지 못했습니다. 이 창을 닫고 run.bat 을 다시 실행해 주세요.' }
}
Write-Host (uv --version)

# ---------------------------------------------------------------- 2. LLM 터널
Write-Step 2 'LLM 서버 터널 (localhost:8000)'
if (Test-Port 8000) {
    Write-Host '이미 열려 있습니다.'
} else {
    if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
        Stop-WithMessage 'ssh 가 없습니다. Windows 설정 > 시스템 > 선택적 기능 에서 "OpenSSH 클라이언트"를 추가한 뒤 다시 실행해 주세요.'
    }
    Write-Host '새 창에서 SSH 터널을 엽니다.'
    Write-Host ' - 처음 접속이면 "continue connecting (yes/no)?" 에 yes 입력'
    Write-Host ' - 비밀번호(환경설정 PDF 3-0) 입력. 입력해도 화면에 보이지 않습니다.'
    Write-Host ' - 그 창은 앱을 다 쓸 때까지 닫지 마세요.'
    Start-Process -FilePath (Join-Path $PSScriptRoot 'tunnel.bat')
    Write-Host '연결을 기다리는 중 (최대 3분)' -NoNewline
    $deadline = (Get-Date).AddMinutes(3)
    while (-not (Test-Port 8000) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 1; Write-Host '.' -NoNewline }
    Write-Host ''
    if (Test-Port 8000) {
        Write-Host '터널이 연결되었습니다.' -ForegroundColor Green
    } else {
        Write-Host '터널이 연결되지 않았습니다. 터널 없이도 점수판·실패 분석·아키텍처 탭은 볼 수 있지만 상담은 할 수 없습니다.' -ForegroundColor Yellow
        if (-not (Confirm-Yes '터널 없이 계속할까요?')) { exit 1 }
    }
}
$TunnelUp = Test-Port 8000

# ---------------------------------------------------------------- 3. 팀 API 키
Write-Step 3 '팀 API 키 (.env)'
if (-not (Test-Path -LiteralPath $EnvPath)) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '.env.example') -Destination $EnvPath
    Write-Host '.env.example 을 복사해 .env 를 만들었습니다.'
}
$key = Get-EnvKey
while ($true) {
    if (-not $key -or $key -eq $Placeholder -or $key -match '[^\x21-\x7E]') {
        Write-Host '강의에서 받은 팀 API 키(LLM_API_KEY)를 붙여 넣고 Enter 를 누르세요.'
        Write-Host '입력해도 화면에 보이지 않으며, 이 PC의 .env 파일에만 저장됩니다.'
        $key = (Read-Secret '팀 API 키').Trim()
        if (-not $key) { continue }
        Set-EnvKey $key
        Write-Host '.env 에 저장했습니다.'
    }
    if (-not $TunnelUp) { Write-Host '터널이 없어 키가 맞는지는 확인하지 못했습니다.' -ForegroundColor Yellow; break }
    $code = Test-ApiKey $key
    if ($code -eq 401 -or $code -eq 403) {
        Write-Host "서버가 이 키를 거절했습니다 (HTTP $code). 다시 입력해 주세요." -ForegroundColor Yellow
        $key = ''
        continue
    }
    if ($code -eq 200) { Write-Host '서버에서 키를 확인했습니다.' -ForegroundColor Green }
    else { Write-Host "키 확인 응답이 예상과 다릅니다 (HTTP $code). 일단 계속합니다." -ForegroundColor Yellow }
    break
}

# ---------------------------------------------------------------- 4. 패키지 · 임베딩 모델
Write-Step 4 '패키지와 임베딩 모델 준비 (처음 한 번은 몇 분 걸립니다)'
uv sync
if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'uv sync 에 실패했습니다. 위 메시지를 확인해 주세요.' }
uv run python scripts/prepare_models.py
# 모델을 건너뛰거나 받기에 실패해도 앱은 실행됨 (해당 기능만 꺼짐) -> 종료 코드는 보지 않음

# ---------------------------------------------------------------- 5. 앱 실행
Write-Step 5 '상담 AI 실행'
$port = 8501
while ((Test-Port $port) -and $port -lt 8530) { $port++ }
$url = "http://localhost:$port"
Write-Host "잠시 후 브라우저에서 $url 이 열립니다."
Write-Host '첫 화면은 검색 색인·임베딩 모델 준비로 몇 분 걸릴 수 있습니다 (화면 위에 "준비 중" 표시, 앱이 메모리 약 3GB 사용).'
Write-Host '끝내려면 이 창에서 Ctrl+C 를 누르세요. 터널 창은 다 쓴 뒤 닫으면 됩니다.'
if (-not $env:RUN_NO_BROWSER) {
    $null = Start-Job -ArgumentList $port, $url -ScriptBlock {
        param($p, $u)
        for ($i = 0; $i -lt 180; $i++) {
            $c = New-Object System.Net.Sockets.TcpClient
            try { $c.Connect('127.0.0.1', $p); Start-Process $u; return } catch { Start-Sleep -Seconds 1 } finally { $c.Close() }
        }
    }
}
# --server.address 127.0.0.1: 이 PC에서만 접속 (기본값은 모든 네트워크에 열려 같은 망의 다른 사람도 들어올 수 있음)
uv run streamlit run app.py --server.address 127.0.0.1 --server.port $port --server.headless true --browser.gatherUsageStats false
