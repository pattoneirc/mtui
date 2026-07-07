@echo off
setlocal EnableDelayedExpansion

set "PYTHONUTF8=1"

cd /d "%~dp0"
set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"

set CONDA_ENV_NAME=manga-env
set CONDA_ENV_PATH=%SCRIPT_DIR%\conda_env
set "MINICONDA_ROOT="
set "DEFAULT_MINICONDA_ROOT=%SCRIPT_DIR%\Miniconda3"
set "ALT_MINICONDA_ROOT=%~d0\Miniconda3"
set "CONDA_REGISTRY_FOUND=0"
set "CONDA_VALID=0"
set "ENV_PATH="
set "ENV_PYTHON="
set "USE_DIRECT_ENV_PYTHON=0"
set "CONDA_ENV_MODE="

set "TEMP_CHECK_PATH=%SCRIPT_DIR%"
powershell -Command "$path = '%TEMP_CHECK_PATH%'; if ($path -match '[^\x00-\x7F]') { exit 1 } else { exit 0 }" >nul 2>&1
if %ERRORLEVEL% neq 0 (
    set "DEFAULT_MINICONDA_ROOT=%ALT_MINICONDA_ROOT%"
)

call :detect_conda_registry_web

if exist "%DEFAULT_MINICONDA_ROOT%\Scripts\conda.exe" (
    set "MINICONDA_ROOT=%DEFAULT_MINICONDA_ROOT%"
    goto :validate_detected_conda_web
)
if /I not "%ALT_MINICONDA_ROOT%"=="%DEFAULT_MINICONDA_ROOT%" (
    if exist "%ALT_MINICONDA_ROOT%\Scripts\conda.exe" (
        set "MINICONDA_ROOT=%ALT_MINICONDA_ROOT%"
        goto :validate_detected_conda_web
    )
)

if defined CONDA_EXE (
    for /f "delims=" %%i in ('"%CONDA_EXE%" info --base 2^>nul') do (
        if exist "%%i\Scripts\conda.exe" set "MINICONDA_ROOT=%%i"
    )
)
if not defined MINICONDA_ROOT (
    for /f "delims=" %%i in ('conda info --base 2^>nul') do (
        if exist "%%i\Scripts\conda.exe" set "MINICONDA_ROOT=%%i"
    )
)
if not defined MINICONDA_ROOT (
    for /f "delims=" %%i in ('where conda 2^>nul') do (
        if not defined MINICONDA_ROOT (
            if /I "%%~nxi"=="conda.exe" (
                for %%p in ("%%~dpi..") do if exist "%%~fp\Scripts\conda.exe" set "MINICONDA_ROOT=%%~fp"
            ) else if /I "%%~nxi"=="conda.bat" (
                for %%p in ("%%~dpi..") do if exist "%%~fp\Scripts\conda.exe" set "MINICONDA_ROOT=%%~fp"
            )
        )
    )
)

if not defined MINICONDA_ROOT (
    echo [ERROR] Conda not found
    echo Please run step 1 install script first
    pause
    exit /b 1
)

:validate_detected_conda_web
call :validate_conda_root_web
if "!CONDA_VALID!" neq "1" (
    echo [ERROR] Conda validation failed: %MINICONDA_ROOT%
    echo Please run step 1 install script to reinstall
    pause
    exit /b 1
)
echo [OK] Conda validated

:init_conda_cmd_web
if exist "%MINICONDA_ROOT%\condabin\conda.bat" (
    set "PATH=%MINICONDA_ROOT%\condabin;%MINICONDA_ROOT%\Scripts;%PATH%"
) else if exist "%MINICONDA_ROOT%\Scripts\conda.exe" (
    set "PATH=%MINICONDA_ROOT%\Scripts;%PATH%"
)

:check_env_web

call conda info --envs 2>nul | findstr /B /C:"%CONDA_ENV_NAME%" >nul 2>&1
if %ERRORLEVEL% == 0 (
    echo [OK] Found env: %CONDA_ENV_NAME%
    set "CONDA_ENV_MODE=named"
    goto :env_check_ok_web
)

if exist "%CONDA_ENV_PATH%\python.exe" (
    echo [OK] Found legacy env
    set "CONDA_ENV_MODE=legacy"
    goto :env_check_ok_web
)

echo [ERROR] Conda env not found
echo Please run step 1 install script first
pause
exit /b 1

:env_check_ok_web

call :resolve_env_path_web
if not defined ENV_PATH goto :activate_failed_web
if not exist "!ENV_PATH!\python.exe" goto :activate_failed_web
set "ENV_PYTHON=!ENV_PATH!\python.exe"
set "USE_DIRECT_ENV_PYTHON=0"

if /I "!CONDA_ENV_MODE!"=="named" (
    call conda activate "%CONDA_ENV_NAME%" 2>nul && goto :activated_ok_web
    if exist "%MINICONDA_ROOT%\Scripts\activate.bat" (
        call "%MINICONDA_ROOT%\Scripts\activate.bat" "%CONDA_ENV_NAME%" 2>nul && goto :activated_ok_web
    )
) else (
    call conda activate "!ENV_PATH!" 2>nul && goto :activated_ok_web
    if exist "%MINICONDA_ROOT%\Scripts\activate.bat" (
        call "%MINICONDA_ROOT%\Scripts\activate.bat" "!ENV_PATH!" 2>nul && goto :activated_ok_web
    )
)

echo [WARNING] conda activate failed, using direct Python
call :apply_env_runtime_path_web
set "USE_DIRECT_ENV_PYTHON=1"
set "CONDA_PREFIX=!ENV_PATH!"
if /I "!CONDA_ENV_MODE!"=="named" (
    set "CONDA_DEFAULT_ENV=%CONDA_ENV_NAME%"
) else (
    set "CONDA_DEFAULT_ENV=!ENV_PATH!"
)
goto :activated_ok_web

:activate_failed_web
echo [ERROR] Cannot activate env
pause
exit /b 1

:resolve_env_path_web
set "ENV_PATH="
if exist "%MINICONDA_ROOT%\envs\%CONDA_ENV_NAME%\python.exe" set "ENV_PATH=%MINICONDA_ROOT%\envs\%CONDA_ENV_NAME%"
if not defined ENV_PATH (
    for /f "tokens=1,2,3" %%a in ('conda info --envs 2^>nul ^| findstr /B /C:"%CONDA_ENV_NAME%"') do (
        if "%%b"=="*" (
            set "ENV_PATH=%%c"
        ) else (
            set "ENV_PATH=%%b"
        )
    )
)
if not defined ENV_PATH if exist "%CONDA_ENV_PATH%\python.exe" set "ENV_PATH=%CONDA_ENV_PATH%"
exit /b 0

:apply_env_runtime_path_web
set "PATH=!ENV_PATH!;!ENV_PATH!\Library\mingw-w64\bin;!ENV_PATH!\Library\usr\bin;!ENV_PATH!\Library\bin;!ENV_PATH!\Scripts;!ENV_PATH!\bin;%PATH%"
exit /b 0

:run_env_python_web
if "%USE_DIRECT_ENV_PYTHON%"=="1" (
    call "!ENV_PYTHON!" %*
) else (
    call python %*
)
exit /b %ERRORLEVEL%

:activated_ok_web

if not exist "PortableGit\cmd\git.exe" goto :skip_git_web
set "PATH=%SCRIPT_DIR%\PortableGit\cmd;%PATH%"
:skip_git_web

cd /d "%~dp0"

echo.
echo ================================================================
echo   Manga Translator UI - Web Translation Server
echo   (For TachiyomiAT remote translation)
echo ================================================================
echo.

set "SERVER_PORT=9527"
set "SERVER_HOST=0.0.0.0"

echo [INFO] Detecting LAN IP address...
set "LAN_IP="
for /f "tokens=2 delims=:" %%a in ('ipconfig 2^>nul ^| findstr /R /C:"IPv4" /C:"IP Address"') do (
    for /f "tokens=1" %%b in ("%%a") do (
        set "LAN_IP=%%b"
    )
)
if defined LAN_IP (
    echo.
    echo ================================================================
    echo   Fill this URL in TachiyomiAT Settings - Translation:
    echo.
    echo   MTUI Server URL:  http://!LAN_IP!:!SERVER_PORT!
    echo.
    echo   Local access:     http://127.0.0.1:!SERVER_PORT!
    echo   Admin panel:      http://127.0.0.1:!SERVER_PORT!/admin
    echo ================================================================
    echo.
) else (
    echo.
    echo ================================================================
    echo   Fill this URL in TachiyomiAT Settings - Translation:
    echo.
    echo   MTUI Server URL:  http://YOUR_IP:!SERVER_PORT!
    echo.
    echo   Local access:     http://127.0.0.1:!SERVER_PORT!
    echo ================================================================
    echo.
)

echo [INFO] Starting web server...
echo [INFO] Bind: !SERVER_HOST!:!SERVER_PORT!
echo [INFO] Press Ctrl+C to stop
echo.

call :run_env_python_web -m manga_translator web --host !SERVER_HOST! --port !SERVER_PORT! --use-gpu

echo.
echo [INFO] Server stopped
pause
goto :eof

:detect_conda_registry_web
set "CONDA_REGISTRY_FOUND=0"
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall" /f "Miniconda" /s >nul 2>&1 && set "CONDA_REGISTRY_FOUND=1"
if "!CONDA_REGISTRY_FOUND!"=="0" reg query "HKLM\Software\Microsoft\Windows\CurrentVersion\Uninstall" /f "Miniconda" /s >nul 2>&1 && set "CONDA_REGISTRY_FOUND=1"
if "!CONDA_REGISTRY_FOUND!"=="0" reg query "HKLM\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall" /f "Miniconda" /s >nul 2>&1 && set "CONDA_REGISTRY_FOUND=1"
goto :eof

:validate_conda_root_web
set "CONDA_VALID=0"
set "CONDA_VALID_BASE="
if not defined MINICONDA_ROOT goto :eof
if exist "%MINICONDA_ROOT%\condabin\conda.bat" (
    set "PATH=%MINICONDA_ROOT%\condabin;%MINICONDA_ROOT%\Scripts;%PATH%"
) else if exist "%MINICONDA_ROOT%\Scripts\conda.exe" (
    set "PATH=%MINICONDA_ROOT%\Scripts;%PATH%"
) else (
    goto :eof
)
if exist "%MINICONDA_ROOT%\Scripts\conda.exe" (
    call "%MINICONDA_ROOT%\Scripts\conda.exe" --version >nul 2>&1
    if errorlevel 1 goto :eof
    for /f "delims=" %%i in ('"%MINICONDA_ROOT%\Scripts\conda.exe" info --base 2^>nul') do set "CONDA_VALID_BASE=%%i"
) else (
    call conda --version >nul 2>&1
    if errorlevel 1 goto :eof
    for /f "delims=" %%i in ('conda info --base 2^>nul') do set "CONDA_VALID_BASE=%%i"
)
if not defined CONDA_VALID_BASE goto :eof
if not exist "!CONDA_VALID_BASE!\Scripts\conda.exe" goto :eof
set "MINICONDA_ROOT=!CONDA_VALID_BASE!"
set "CONDA_VALID=1"
goto :eof
