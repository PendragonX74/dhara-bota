@echo off
rem Run this on Windows, in this folder. Needs Python 3.10+.
rem 1) edit SERVER at the top of agent.py to your website address first
python -m pip install --upgrade requests pystray pillow pyinstaller
python -c "from agent import icon_image; icon_image().save('icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"
pyinstaller --onefile --noconsole --clean --name DharaBota --icon icon.ico --exclude-module numpy --exclude-module unittest agent.py
echo.
echo Done: dist\DharaBota.exe
pause
