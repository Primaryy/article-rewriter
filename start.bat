@echo off
chcp 65001 >nul
title 智写头条 · AI文章转写与质检工作台

echo ========================================================
echo   智写头条 · AI文章转写与质检工作台
echo   全源解析 · 智能重塑 · AI生图插图 · 90分门禁质检
echo ========================================================
echo.

cd /d "%~dp0"

if exist venv\Scripts\python.exe (
    venv\Scripts\python.exe run.py
) else (
    python run.py
)

pause
