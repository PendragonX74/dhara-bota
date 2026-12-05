@echo off
setlocal
cd /d "%~dp0"
rem ============================================================================================
rem  Builds the copy for FRIENDS and signs it for auto-update. Double-click it.
rem  - agent picking is removed automatically (your own agent.py is NOT changed)
rem  - single-file exe, so it can update itself
rem  For YOUR OWN copy (with picking), keep using build.bat.
rem  Before running: raise VERSION in agent.py (e.g. 1.2.0 -> 1.3.0)
rem ============================================================================================
set URL=https://github.com/PendragonX74/dhara-bota/releases/latest/download/DharaBota.exe

python -m pip install --upgrade requests pystray pillow qrcode pyinstaller
if errorlevel 1 goto fail
python release.py prepare
if errorlevel 1 goto fail
python -c "from agent import icon_image; icon_image().save('icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"
if errorlevel 1 goto fail
pyinstaller --onefile --noconsole --clean --noconfirm --name DharaBota --icon "%~dp0icon.ico" --distpath dist_friends --workpath build_friends\work --specpath build_friends --exclude-module numpy --exclude-module unittest build_friends\agent.py
if errorlevel 1 goto fail
python release.py sign dist_friends\DharaBota.exe --url %URL%
if errorlevel 1 goto fail
echo.
echo ==================================================================================
echo  BUILT AND SIGNED: dist_friends\DharaBota.exe
echo.
echo  Now, in this order:
echo   1. GitHub, your release: delete the old DharaBota.exe, upload dist_friends\DharaBota.exe
echo   2. Then push:  git add .  /  git commit -m "release"  /  git push
echo  (Upload first, push second.)
echo ==================================================================================
pause
exit /b 0
:fail
echo.
echo FAILED - see the messages above. Nothing was published.
pause
exit /b 1
