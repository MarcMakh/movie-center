@echo off
rem Rebuild "Movie Center.exe" from app.py.
rem Needs: py -3.13 with pyinstaller + pywebview (pythonnet, bottle, proxy_tools).
cd /d "%~dp0"
py -3.13 -m PyInstaller ^
  --onefile --windowed --name "Movie Center" ^
  --icon "%~dp0movie-clap.ico" ^
  --add-data "%~dp0index.html;." ^
  --add-data "%~dp0movie-clap.ico;." ^
  --collect-all webview ^
  --collect-all pythonnet ^
  --collect-all clr_loader ^
  --distpath build_out --workpath build_tmp --specpath build_tmp ^
  --noconfirm --clean app.py
if errorlevel 1 (echo BUILD FAILED & pause & exit /b 1)
taskkill /IM "Movie Center.exe" /F >nul 2>&1
copy /y "build_out\Movie Center.exe" "Movie Center.exe" >nul
rmdir /s /q build_tmp build_out 2>nul
echo Done — Movie Center.exe updated.
pause
