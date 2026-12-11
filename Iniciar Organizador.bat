@echo off
setlocal
cd /d "%~dp0"
rem V2.20 - Creado por Claude.
rem Busca un Python 3.9+ que funcione de verdad (el "python" de Microsoft Store que solo abre
rem la tienda no cuenta). Las librerias que falten (Pillow, timezonefinder, tzdata) las
rem instala la app sola al abrirse, con una ventanita de progreso.

set "PYCHECK=import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"

py -3 -c "%PYCHECK%" >nul 2>nul
if not errorlevel 1 (
    where pyw >nul 2>nul
    if not errorlevel 1 (
        start "" pyw -3 app.py
    ) else (
        py -3 app.py
    )
    goto :eof
)

python -c "%PYCHECK%" >nul 2>nul
if not errorlevel 1 (
    where pythonw >nul 2>nul
    if not errorlevel 1 (
        start "" pythonw app.py
    ) else (
        python app.py
    )
    goto :eof
)

echo.
echo  No se encontro Python 3.9 o mas nuevo en esta PC.
echo  El Organizador lo necesita (es gratis). Lo demas se instala solo.
echo.
where winget >nul 2>nul
if errorlevel 1 goto :manual
choice /C SN /M " Instalar Python ahora con winget (Microsoft)"
if errorlevel 2 goto :manual
winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
echo.
echo  Listo. Cerra esta ventana y volve a abrir "Iniciar Organizador.bat".
pause
goto :eof

:manual
echo  Descargalo de https://www.python.org/downloads/
echo  Al instalar, marca la casilla "Add python.exe to PATH".
echo  Despues volve a abrir "Iniciar Organizador.bat".
start "" https://www.python.org/downloads/
pause
