@echo off
title Quizx Launcher

echo Starting Quizx Backend (Port 8000)...
start "Quizx Backend (8000)" powershell -NoExit -Command "Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass; cd D:\Quizx; .\.venv\Scripts\Activate.ps1; cd D:\Quizx\backend; python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload"

echo Starting Quizx Frontend (Port 3000)...
start "Quizx Frontend (3000)" powershell -NoExit -Command "cd D:\Quizx\frontend; npm run dev"

echo Waiting for servers to initialize...
timeout /t 6 /nobreak >nul

start "" "http://localhost:3000"
exit
