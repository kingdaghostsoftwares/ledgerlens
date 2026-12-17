# LedgerLens — Agent & Cloud Workspace Guide

## Overview
LedgerLens is a bank statement cleaner, counterparty tally, 3-layer mathematical auditor, and CSV/Excel/PDF exporter built with Python (`Bottle` + `SQLite` + `pdfplumber`/`pypdf`/`RapidOCR`) and a static vanilla JS/HTML/CSS frontend (`static/`).

## Privacy Rule (Mandatory in Cloud Environments)
- **Never commit or upload real client bank statements, `.db` databases, or `.enc` vaults.**
- Always test with synthetic files or the anonymized dummy statements in `tests/fixtures/`.

## Cloud / Linux Setup
```bash
pip install -r requirements.txt
```
*(For Windows desktop packaging with `pywebview` / `PyInstaller`, use `pip install -r requirements-windows.txt` instead.)*

## Running Tests
```bash
python -m unittest discover -s tests -v
```
Tests for external local folders (`../SIB`, `../SBI`) automatically skip when those private folders are absent. All core unit, API, export, startup, deduplication, and anonymized-PDF parser tests run offline without external files.

## Running the Web Dashboard Headless
```bash
python app.py --clean-start --no-browser --host 127.0.0.1 --port 8765
```
Use `--data-dir <path>` to store temporary workspace state in a custom directory.
