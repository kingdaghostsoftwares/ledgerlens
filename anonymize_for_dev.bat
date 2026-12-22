@echo off
setlocal
title Offline Statement Anonymizer (Real Balanced Test PDF / CSV)
set "INFILE=%~1"
if "%INFILE%"=="" (
  set /p "INFILE=Drag and drop a statement file here or paste full path: "
)
set "INFILE=%INFILE:"=%"
if "%INFILE%"=="" goto :eof

for %%F in ("%INFILE%") do (
  set "BASENAME=%%~nF"
  set "EXT=%%~xF"
)
set "OUTDIR=%~dp0anonymized_samples"
if not exist "%OUTDIR%" mkdir "%OUTDIR%"

if /I "%EXT%"==".pdf" (
  set "OUTFILE=%OUTDIR%\%BASENAME%_ANONYMIZED.pdf"
) else (
  set "OUTFILE=%OUTDIR%\%BASENAME%_ANONYMIZED.csv"
)

python "%~dp0anonymize_statement.py" "%INFILE%" --out "%OUTFILE%" --blueprint-txt
if errorlevel 1 (
  echo.
  echo [ERROR] Anonymization failed. No valid output file should be shared.
  pause
  exit /b 1
)
echo.
echo Created real anonymized file: "%OUTFILE%"
echo Inspect it in your PDF viewer before sharing anywhere.
pause
