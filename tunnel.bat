@echo off
title LLM tunnel - keep this window open
echo ============================================================
echo  LLM server tunnel (localhost:8000)
echo  1. If asked "continue connecting (yes/no)?", type: yes
echo  2. Type the password (see setup PDF 3-0). It stays invisible.
echo  3. No output after that = connected. Keep this window open.
echo ============================================================
if not defined TUNNEL_HOST set /p "TUNNEL_HOST=Server (user@host, see setup PDF 3-0): "
ssh -N -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L 8000:localhost:8000 %TUNNEL_HOST%
echo.
echo Tunnel closed. Check the message above, then run this file again.
pause
