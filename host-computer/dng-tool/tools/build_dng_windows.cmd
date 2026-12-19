@echo off
setlocal
cd /d "%~dp0.."
if not defined VSCMD_ARG_TGT_ARCH (
    echo Use a Visual Studio Developer Command Prompt.
    exit /b 1
)
set "out=build\dng-windows\%VSCMD_ARG_TGT_ARCH%"
if not exist "%out%" mkdir "%out%"
set "opts=/nologo /std:c++17 /EHsc /permissive- /utf-8 /W4 /O2 /MT /D_CRT_SECURE_NO_WARNINGS /DUNICODE /D_UNICODE /D_WIN32_WINNT=0x0A00 /Isrc\dng"
set "core=src\dng\profile.cpp src\dng\engine.cpp"
set "libs=bcrypt.lib ole32.lib user32.lib"
rc /nologo /fo "%out%\app.res" src\dng\windows\app.rc || exit /b 1
cl %opts% %core% src\dng\windows\app.cpp "%out%\app.res" /Fo"%out%\\" /Fe"%out%\Filmkorn DNG Tool.exe" /link /MANIFEST:EMBED /SUBSYSTEM:WINDOWS /LARGEADDRESSAWARE %libs% shell32.lib comctl32.lib gdi32.lib uuid.lib || exit /b 1
mt.exe -nologo -inputresource:"%out%\Filmkorn DNG Tool.exe";#1 -out:"%out%\embedded.xml" || exit /b 1
findstr /L /C:"Microsoft.Windows.Common-Controls" "%out%\embedded.xml" >nul || exit /b 1
if /I "%1"=="test" (
    python -B tests\check_dng_windows.py "%out%\Filmkorn DNG Tool.exe" || exit /b 1
    cl %opts% /DFK_TEST %core% tests\dng_driver.cpp /Fo"%out%\\" /Fe"%out%\test.exe" /link /LARGEADDRESSAWARE %libs% || exit /b 1
    set "FK_TEST_DIR=%out%"
    python -B tests\check_dng_app.py || exit /b 1
    exit /b 0
)
