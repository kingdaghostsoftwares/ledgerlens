# LedgerLens — Planned Upgrades (Part B: Private Coolify Sync Server & Team Co-Working)

This document captures the approved future roadmap for multi-user co-working across **11,000+ transactions and 900–2,000+ parties** using a private, API-only **Coolify-hosted Sync Server** with **Local-First Desktop + Live Auto-Sync**.

> **Prerequisite:** Part A (strict per-transaction category immutability, new-statement-only auto-merge boundaries, explicit Home Branch updates, and Contra self-transfer cancellation) provides the deterministic, frozen transaction state that makes multi-user syncing clean and conflict-free.

---

## 1. Architecture Overview

```mermaid
flowchart LR
    subgraph MasterPC["Master PC (LedgerLens Desktop)"]
        M_PDF["Raw Bank PDFs & DPAPI PDF Vault (Local Only)"]
        M_DB["Local SQLite workspace.db + sync_outbox"]
        M_SYNC["TeamSyncEngine (Background Push/Pull)"]
        M_PDF --> M_DB
        M_DB <--> M_SYNC
    end

    subgraph ReviewerPC["Reviewer PC(s) (LedgerLens Desktop)"]
        R_DB["Local SQLite workspace.db (SYNCED statements, no PDFs) + sync_outbox"]
        R_SYNC["TeamSyncEngine (Background Push/Pull)"]
        R_DB <--> R_SYNC
    end

    subgraph Coolify["Your VPS (Coolify — 1 Container + Persistent /data Volume)"]
        PROXY["Coolify HTTPS / Traefik (Optional Tailscale Private Network)"]
        API["LedgerLens Sync Server (API-only, 404 on /, HMAC-SHA256 Auth + RBAC)"]
        MDB["master_sync.db (WAL): users, devices, sync_ops, conflicts, checkpoints"]
        CDB["clients/<id>/workspace.db (Materialized Master State)"]
        SNAP["Daily Atomic SQLite Snapshots (/data/snapshots/)"]
        PROXY --> API
        API <--> MDB
        API <--> CDB
        API --> SNAP
    end

    M_SYNC <-->|"HTTPS + HMAC-SHA256 Signed JSON/Gzip"| PROXY
    R_SYNC <-->|"HTTPS + HMAC-SHA256 Signed JSON/Gzip"| PROXY
```

### Core Design Choices
- **Local-First Desktop + Live Auto-Sync:** Every teammate runs the fast LedgerLens desktop app locally (<20 ms search/filter across 11,000 rows, resilient to brief Wi-Fi drops via persistent `sync_outbox`). Local edits push immediately to the Coolify Master DB and pull teammates' edits every ~5 seconds.
- **Single-Service Coolify Deploy:** Lightweight Python WSGI container (`Waitress` + `Bottle` + `SQLite WAL`, no PDF/OCR/OpenCV bloat) with a single persistent `/data` volume and automated daily atomic SQLite snapshots (30-day retention).
- **Zero-PDF-Leak Design:** Raw bank PDFs and saved PDF passwords (`vault.enc`) remain strictly on the Master PC. Master publishes only parsed structured statements, verified rows, profile metadata, and rules (compressed JSON).

---

## 2. Security Model ("Only Our App Can Communicate With the Server")

- **No Web UI / No Public Registration:** `GET /` and all unknown paths return a minimal `404`. Only `GET /sync/v1/health` responds unauthenticated (for Coolify healthcheck).
- **One-Time Master Bootstrap:** Initial Master account enrollment requires `LEDGERLENS_BOOTSTRAP_SECRET` from Coolify env vars and auto-locks immediately after the first Master device enrolls.
- **Single-Use Pairing Tokens:** Master creates users (`Master` or `Reviewer`) and generates one-time 24-hour Pairing Tokens (`LL-PAIR-...`, stored salted SHA-256 hashed on server).
- **Device-Bound Signed Auth:** Pairing exchanges the token for a per-device credential + signing key stored encrypted locally in `<data_root>/team_credentials.enc` (Windows DPAPI / machine-key Fernet wrapping). Every request includes `X-LL-Device-Id`, `X-LL-Timestamp` (±120s window), single-use `X-LL-Nonce` (5-min replay cache), and constant-time `HMAC-SHA256` `X-LL-Signature`.
- **Rate Limiting & Instant Revocation:** IP sliding-window rate limits on `/sync/v1/bootstrap` and `/sync/v1/pair`. Master can deactivate a user or revoke any device/laptop in 1 click (`401` immediately).
- **Optional Extra Network Shield:** Bind the Coolify service to a private **Tailscale / WireGuard** mesh so the VPS port is not even exposed to the public internet.

---

## 3. Work Allocation, Review Queue & RBAC

- **Visibility:** Full read visibility across all parties for all teammates (helps spot duplicates), paired with assigned party queues.
- **Party Assignment & Review Status:**
  - `party_assignments(party_name PK, assignee, review_status, review_note, updated_by, updated_at)`
  - Status lifecycle: `UNREVIEWED` → `IN_PROGRESS` → `REVIEWED` / `FLAGGED`
- **Auto-Split Wizard (Master):**
  - Strategies: **Balanced by Transaction Volume** (LPT greedy bin-packing), **Balanced by Party Count** (round-robin), **A–Z** contiguous chunks.
  - Filters: Unassigned only, Unreviewed only, plus Bank Account / FY scoping and dry-run preview showing per-teammate `party_count`, `txn_count`, and alphabetical range.
- **Party Tally Queue UI:** Compact Team Progress bar (`reviewed / total` + clickable per-teammate chips), queue pills (`My Queue`, `Unassigned`, `Unreviewed`, `Reviewed`, `Flagged`), bulk `Mark Reviewed`, Master-only `Assign...` & `Auto-Split`.
- **Warn & Allow + Flag for Master Guardrail:** Reviewers get a warning before editing/merging/categorizing a party assigned to another teammate, with a 1-click **Flag for Master** alternative. Cross-assignee edits are always logged.
- **Standard RBAC:**
  - **Reviewer:** `PARTY_MERGE`, `PARTY_RENAME`, `ALIAS_DELETE`, `SUGGESTION_DISMISS`, `PARTY_CATEGORY_SET`, `PARTY_REMARK_SET`, `PARTY_REVIEW_SET`, `TXN_OVERRIDE_SET`, `MANUAL_TXN_UPSERT`, `MANUAL_TXN_DELETE`, `CATEGORY_UPSERT`.
  - **Master-Only (`403` for Reviewers):** `CATEGORY_DELETE`, `PARTY_ASSIGN_BULK`, `STATEMENT_PUBLISH`, `STATEMENT_DELETE`, `STATEMENT_SETTINGS_SET`, `CHECKPOINT_REVERT`, user/device admin, backup export/import, delete client, conflict resolution.

---

## 4. Planned Modules & Files

### Local Storage & Aggregator
- `workspace/store.py`: Add `party_assignments`, `sync_meta`, `sync_outbox`, `audit_log`; keep `mapping_hash IN ('MANUAL', 'SYNCED')` in `prune_missing()`; add `load_synced_statements()`, `upsert_synced_statement()`, and `replace_all_synced_state()`.
- `cleaner/aggregator.py`: Attach `assignee`, `review_status`, `review_note`, `review_updated_by`, `review_updated_at` in `build_party_tallies()`; add `build_team_progress()`.

### Shared Sync Engine (`sync/`)
- `sync/__init__.py`: `SYNC_PROTOCOL_VERSION = 1`.
- `sync/auth.py`: HMAC-SHA256 signing/verification, ±120s timestamp skew check, bounded nonce replay cache, pairing token helpers.
- `sync/ops.py`: Canonical op schemas, RBAC matrix, deterministic `apply_operation_to_store()` (aligned with Part A frozen transaction columns), `build_revert_op()`, `compute_auto_split()`.
- `sync/credentials.py`: DPAPI/Fernet encrypted `team_credentials.enc`.
- `sync/client.py`: Stdlib-only `TeamSyncEngine` background thread (5s polling, instant wake on local edits, exponential backoff up to 60s offline, strict lock discipline — never holds `ws.lock` during HTTP I/O, automatic snapshot re-pull on server epoch/rollback).

### Coolify Private Sync Server (`server/` + Deploy)
- `server/__init__.py`
- `server/db.py`: `MasterSyncDB` (`/data/master_sync.db` SQLite WAL, `busy_timeout=30000`, Fernet-encrypted `device_secret`s, per-client `threading.RLock`, materialized `/data/clients/<id>/workspace.db`, 3-way optimistic conflict detection via `entity_versions`, monotonic `seq`, daily atomic SQLite snapshots into `/data/snapshots/YYYY-MM-DD/`).
- `server/sync_server.py`: Waitress + Bottle API-only server (`port 8780`, 64 MB gzipped payload limit, `/sync/v1/health`, `/bootstrap`, `/pair`, `/whoami`, `/admin/*`, `/clients/*`, `/push`, `/pull`, `/audit`, `/conflicts/*`, `/checkpoints`, `/revert`).
- `requirements-server.txt`, `Dockerfile.server`, `docker-compose.server.yml`, `docs/COOLIFY_DEPLOY.md`.

### Desktop Backend, Packaging & Frontend
- `app.py`: Attach `TeamSyncEngine`, skip startup auto-merge on synced clients, enforce `_require_master()`, record ops via `ws.record_op()`, add `/api/team/*` routes, include `party_assignments` / `team_progress` / `team_sync` in `_build_state_payload()`.
- `build_exe.py`: Add hidden imports for `sync.*`.
- `static/index.html`, `static/app.js`, `static/styles.css`: Topbar sync pill, Team Progress strip, queue pills, 5-tab **Team Hub Modal** (*Connection & Clients*, *Team & Devices*, *Auto-Split Wizard*, *Conflict Inbox*, *Activity & Checkpoints*), Bulk Assign modal, Cross-Assignee Warning modal, role-aware UI gating, silent 6s background sync poll.

---

## 5. Planned Verification (When Implementing Part B)
- `tests/test_sync_auth_and_ops.py`: HMAC signing, skew/replay rejection, single-use pairing token, all op types, revert op generation, `volume`/`count`/`alpha` auto-split balancing.
- `tests/test_team_sync_e2e.py`: Real local `server.sync_server` + Master & Reviewer `ActiveWorkspace`/`TeamSyncEngine` instances covering bootstrap lockout, `404` on `/`, pairing/revocation (`401`), publish (zero PDFs on server) → pull & reload without PDFs, auto-split sync, RBAC `403`, offline `sync_outbox` drain, 3-way conflict resolution convergence, checkpoints & revert.
