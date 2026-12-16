@echo off
title LedgerLens - Transaction Cleaner & Party Reconciliation (Offline)
cd /d "%~dp0"
echo Starting LedgerLens at http://127.0.0.1:8765 ...
python app.py
pause
