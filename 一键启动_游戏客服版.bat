@echo off
set PYTHONUTF8=1
chcp 65001 >nul
cd /d "%~dp0"
title OpsDesk-Bot v0.5.2 游戏客服版

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 首次运行：正在创建独立虚拟环境 .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败。
        pause
        exit /b 1
    )
)

rem 上次安装中断时 .venv 可能已经存在但依赖没装全，所以每次都确认 uvicorn 能导入；缺了就重新安装
".venv\Scripts\python.exe" -c "import uvicorn" >nul 2>nul
if errorlevel 1 (
    echo [2/3] 正在通过清华镜像安装依赖（仅首次或依赖缺失时需要，约 1 分钟）...
    ".venv\Scripts\python.exe" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接。
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -c "import uvicorn" >nul 2>nul
    if errorlevel 1 (
        echo [错误] 依赖安装后仍无法导入 uvicorn，请删除 .venv 文件夹后重新运行本脚本。
        pause
        exit /b 1
    )
)

rem Windows 版 Python 不带时区库；从旧版本升级时 .venv 里可能还没有 tzdata，这里补装
".venv\Scripts\python.exe" -c "import zoneinfo; zoneinfo.ZoneInfo('Asia/Shanghai')" >nul 2>nul
if errorlevel 1 (
    echo 正在补装时区数据 tzdata ...
    ".venv\Scripts\python.exe" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple tzdata
    if errorlevel 1 echo [提示] tzdata 安装失败，将使用固定的北京时间，不影响启动。
)

rem v0.5.2 游戏客服垂直版（GameOps）：使用独立的游戏规则知识库 docs/game 和独立数据库 data/opsdesk_game.db
set OPSDESK_PROFILE=game

rem 默认禁止访问本机和内网地址。要连接本机大模型（如 Ollama）或内网 Webhook，请删掉对应行开头的 rem
rem set OPSDESK_ALLOW_PRIVATE_LLM=1
rem set OPSDESK_ALLOW_PRIVATE_WEBHOOK=1

rem 多人登录模式：删掉下一行开头的 rem 即可启用。首次启动时，本窗口会显示管理员 admin 的初始密码
rem set OPSDESK_AUTH_PROVIDER=local

rem 默认只有本机能访问。要让局域网内的同事访问，请先启用上面的多人登录，再删掉下面第二行开头的 rem
set OPSDESK_HOST=127.0.0.1
rem set OPSDESK_HOST=0.0.0.0
if not "%OPSDESK_HOST%"=="127.0.0.1" if /i not "%OPSDESK_AUTH_PROVIDER%"=="local" (
    echo [错误] 开放局域网访问前，必须先启用多人登录 OPSDESK_AUTH_PROVIDER=local。
    pause
    exit /b 1
)

echo [3/3] 正在启动 OpsDesk-Bot v0.5.2 游戏客服版（http://127.0.0.1:8001）...
echo 提示：关闭本窗口即可停止服务。
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8001"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host %OPSDESK_HOST% --port 8001
pause
