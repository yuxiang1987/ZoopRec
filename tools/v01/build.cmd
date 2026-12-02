@echo off
setlocal
if not defined VCToolsInstallDir (
    for /f "usebackq delims=" %%i in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do call "%%i\VC\Auxiliary\Build\vcvars64.bat"
    if errorlevel 1 exit /b 1
)
if not defined VCToolsInstallDir exit /b 1
if not exist "%~dp0out" mkdir "%~dp0out"
cl /nologo /std:c++20 /EHsc /W4 /O2 /utf-8 /permissive- /Fo"%~dp0out\capture.obj" /Fe"%~dp0out\capture.exe" "%~dp0capture.cpp" /link user32.lib dwmapi.lib d3d11.lib windowsapp.lib ole32.lib
exit /b %errorlevel%
