@echo off
setlocal
title Daybreak - Morning job search
cd /d "%~dp0"
where docker.exe >nul 2>&1
if errorlevel 1 (
    echo Docker Desktop is required. Install it or add docker.exe to PATH.
    goto failed
)
echo Checking Docker...
docker info --format "{{.ServerVersion}}" >nul 2>&1
if not errorlevel 1 goto services
echo Starting Docker Desktop. A cold start can take a few minutes.
docker desktop start --timeout 180
if not errorlevel 1 goto services
if not exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" goto failed
start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
for /l %%i in (1,1,60) do (
    docker info --format "{{.ServerVersion}}" >nul 2>&1
    if not errorlevel 1 goto services
    powershell.exe -NoProfile -Command "Start-Sleep -Seconds 2"
)
echo Timed out waiting for the Docker engine.
goto failed

:services
echo Starting Daybreak services...
docker compose up -d --wait --wait-timeout 180
if errorlevel 1 goto failed
docker compose exec -T web python manage.py migrate --noinput
if errorlevel 1 goto failed
echo Waiting for the dashboard...
curl.exe --noproxy "*" --fail --silent --show-error --retry 20 --retry-connrefused --retry-delay 1 --max-time 3 --retry-max-time 60 --output NUL "http://localhost:8000/healthz/"
if errorlevel 1 goto failed
echo Starting the morning scan...
docker compose exec -T web python manage.py start_dashboard_scan
if errorlevel 1 goto failed
start "" "http://localhost:8000/"
if errorlevel 1 goto failed
exit /b 0
:failed
echo Daybreak could not finish starting. Check the message above, then run Daybreak again.
pause
exit /b 1
