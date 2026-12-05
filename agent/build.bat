@echo off
rem Run this on Windows, in this folder. Needs Python 3.10+.
rem 1) set SERVER near the top of agent.py to your website address
rem 2) for a copy you give to OTHER people, set ALLOW_PICKING = False in agent.py first (removes the ban-risk feature)
python -m pip install --upgrade requests pystray pillow qrcode pyinstaller
if errorlevel 1 goto fail
python -c "from agent import icon_image; icon_image().save('icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"
if errorlevel 1 goto fail
rem --onedir (a folder) instead of --onefile: it doesn't unpack itself into %%TEMP%% on every start,
rem which is the behaviour antivirus programs flag most often.
pyinstaller --onedir --noconsole --clean --noconfirm --name DharaBota --icon icon.ico --exclude-module numpy --exclude-module unittest agent.py
if errorlevel 1 goto fail
powershell -NoProfile -Command "Compress-Archive -Path 'dist\DharaBota\*' -DestinationPath 'dist\DharaBota.zip' -Force"
if errorlevel 1 goto fail
echo.
echo Done: dist\DharaBota.zip  (share this zip; the program is dist\DharaBota\DharaBota.exe)
echo SHA-256 of the zip, so people can check it is the file you made:
certutil -hashfile dist\DharaBota.zip SHA256
pause
exit /b 0
:fail
echo.
echo BUILD FAILED - see the messages above.
pause
exit /b 1
