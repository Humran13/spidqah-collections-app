# SPIDQAH Collections App

A mobile-first web application for recording SPIDQAH's charitable money
collections (Mukululo, and Friday & Sunday), tracking banking/deposits,
reconciling bank balances, and producing contributor and accounting
reports.

## What the system does

- Records individual contributor transactions for three collection types:
  **Mukululo**, **Friday**, **Sunday**.
- Keeps Friday and Sunday distinguishable at the transaction level while
  treating them as one banking fund ("Friday & Sunday").
- Treats **CHIKUMI 100** as an ordinary Mukululo contributor - its amount
  is already inside the Mukululo total and is never added twice. A
  dedicated Chikumi 100 report is available separately for information.
- Separates **official historical accounting totals** (locked, monthly,
  admin-entered - the source of truth for anything before go-live) from
  **historical contributor back-entry** (individual reconstruction for
  contributor history/statements, entered later, which never changes the
  locked totals).
- From the configurable **go-live date** onward, individual transactions
  ARE the live accounting source of truth - no manual recalculation
  needed.
- Tracks **fund ownership** (Mukululo vs Friday & Sunday) separately from
  **physical bank account** the money was deposited into, so a temporary
  cross-deposit never changes who the money belongs to.
- Tracks deposits, bank account opening balances, adjustments, and keeps
  a full history of bank reconciliations (estimated vs actual balance).
- Never hard-deletes financial transactions - edits and voids are
  recorded with a reason in an audit log.
- Produces contributor reports, fund reports, monthly/annual summaries,
  an annual contributor ranking, and printable/PDF annual contributor
  statements (single or batch).

## Architecture

- **Backend:** Python 3.12, Flask (application factory pattern in
  [app/__init__.py](app/__init__.py)), Flask-SQLAlchemy, Flask-Migrate
  (Alembic), Flask-Login, Flask-WTF (CSRF), Flask-Limiter (login rate
  limiting).
- **Database:** PostgreSQL (required - the app deliberately does not
  support SQLite in production; integers only for money, never floats).
- **Frontend:** Server-rendered Jinja templates + Bootstrap 5 (CDN),
  small amount of vanilla JS for the quick collection-entry screen
  (`app/static/js/entry.js`). No SPA framework - kept intentionally
  simple for an internal accountability tool.
- **PDF generation:** ReportLab (annual contributor statements).
- **Containerization:** Docker + Docker Compose (`web` + `postgres`
  services). Postgres is not published to the host; only `web` exposes a
  configurable local port.

### Key modules

- `app/models.py` - all database tables/enums.
- `app/services/totals.py` - the go-live cutover / official-vs-detail
  accounting rules. Read the module docstring first if you need to
  change accounting behavior.
- `app/services/banking.py` - awaiting-banking and estimated bank
  balance calculations.
- `app/services/contributors.py` - contributor search & duplicate-name
  detection.
- `app/services/audit.py` - generic audit log writer used everywhere a
  financially sensitive record is created/edited/voided/locked.
- `app/blueprints/*` - one Flask blueprint per feature area (auth, main
  dashboard, collections entry/history, contributors, banking, reports,
  admin).

### Historical book attribution & AGM statements

Individual contributor detail from the old handwritten book can be loaded as
**non-posting** attribution detail (it never changes any accounting figure),
matched to contributors manually by an Admin, and used for the per-contributor
**Mukululo statement** (single or batch, print or PDF). See
[docs/HISTORICAL_BOOK_IMPORT.md](docs/HISTORICAL_BOOK_IMPORT.md) and the module
docstrings in `app/services/historical_book.py` and
`app/services/mukululo_statement.py`.

### Business rule: go-live cutover (read this before changing totals)

For a given month:

```
official_total(month, type) = historical_official_row[type]   (if a locked/unlocked row exists)
                             + SUM(active transactions of that type
                                   dated within the month AND on/after
                                   the go-live date)
```

Contributor-detail totals (profiles, rankings, annual statements) always
sum **all** active transactions regardless of date - both live entries
and historical back-entries - because they exist to reconstruct
individual history, not accounting totals. This is why a contributor's
profile total and the official monthly total can legitimately differ -
that is expected, not a bug.

## Local development setup (without Docker)

```bash
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash; use .venv/bin/activate on macOS/Linux
pip install -r requirements-dev.txt
```

Note: `psycopg2-binary` requires a C build toolchain on Windows if no
prebuilt wheel is available for your Python version. For local
development without Docker, either install PostgreSQL + build tools, or
just use Docker (recommended - see below). The test suite itself runs
against an in-memory SQLite database and does not need PostgreSQL.

Run the tests:

```bash
FLASK_ENV=testing python -m pytest
```

## Environment variables

Copy `.env.example` to `.env` and fill in real values. Never commit
`.env`. Key variables:

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Flask session signing key - use a long random string |
| `DATABASE_URL` | SQLAlchemy Postgres URL |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | Postgres container credentials |
| `WEB_PORT` | Host port the app is exposed on locally (default 8000) |
| `ORG_NAME` | Organization display name |
| `DEFAULT_GO_LIVE_DATE` | Seed value only - the live value lives in the database and is editable by Admin under Settings |
| `SESSION_COOKIE_SECURE` | Set to `true` once served over HTTPS |
| `FIRST_ADMIN_USERNAME` / `FIRST_ADMIN_EMAIL` / `FIRST_ADMIN_PASSWORD` | First Admin user, created automatically on container start if no matching active Admin exists yet |
| `RATELIMIT_ENABLED` | Login rate limiting on/off |
| `UPLOAD_DIR` | Persistent folder for Admin-uploaded files (PWA logo) **inside the container**. Docker uses the `spidqah_uploads` volume (or `HOST_UPLOADS_DIR`, see below) to persist it on the host. Never inside the git checkout |
| `HOST_POSTGRES_DIR` / `HOST_UPLOADS_DIR` / `HOST_BACKUPS_DIR` | Optional. Absolute host paths to bind-mount for Postgres data / uploads / backups, set automatically by `scripts/deploy-vps.sh` under the CloudPanel site user's home directory (see "CloudPanel persistent storage" below). Leave unset for local development - Docker-managed named volumes are used instead |
| `CLOUDPANEL_DOMAIN` / `CLOUDPANEL_USER` | Informational, set by `scripts/deploy-vps.sh`: the domain this instance serves and the CloudPanel Linux user that owns its persistent storage |

## Installable app (PWA), reports and corrections

- **App name, short name and logo** are set by Admin under *Admin > App name
  & logo*. The logo is checked by content (PNG/JPEG/WEBP, up to 2 MB, 128-4000
  px), re-encoded, and stored on the upload volume. Icons (192/512, maskable,
  Apple touch, favicon) are generated from it with the aspect ratio kept.
- The service worker caches only versioned static assets and icons. Pages,
  reports, exports, POST requests and the manifest always use the network,
  and authenticated responses are sent with `Cache-Control: no-store`.
- **Report filters**: *Exact date* sits beside From/To. When both are given,
  Exact date wins (server-side). Filtered grand totals are computed on the
  server over the full filtered result set.
- **Corrections**: editing or deleting a contribution (Delete = soft void,
  never physically removed) is audited with before/after values and a
  reason. Corrections are refused when they fall in a month whose historical
  total is locked, or would push a fund's collected amount below what has
  already been banked. An existing Daily Close for the affected date is
  recalculated; the physical count you entered is kept.

## Running with Docker (recommended)

```bash
cp .env.example .env
# edit .env: set a real SECRET_KEY, POSTGRES_PASSWORD, and FIRST_ADMIN_PASSWORD

docker compose up -d --build
```

On first start, the entrypoint (`docker-entrypoint.sh`) automatically:

1. Waits for Postgres to be ready.
2. Runs `flask db upgrade` (applies all migrations).
3. Runs `flask init-base-data` (idempotent: seeds app settings, the two
   bank accounts, and the canonical `CHIKUMI 100` contributor - no
   fabricated financial figures).
4. Runs `flask create-admin --non-interactive`, which creates the first
   Admin user from `FIRST_ADMIN_USERNAME` / `FIRST_ADMIN_PASSWORD` if no
   active Admin with that username already exists. It never overwrites
   an existing active Admin's password on restart.

Then visit **http://localhost:8000** (or your configured `WEB_PORT`) and
log in with the `FIRST_ADMIN_*` credentials. Change the password
immediately (top-right menu -> your name -> change password), or create
a personal Admin account and deactivate the shared one.

### Useful Docker commands

```bash
docker compose logs -f web          # tail app logs
docker compose exec web flask shell # interactive shell inside the container
docker compose down                 # stop (keeps data volume)
docker compose down -v              # stop AND wipe the database volume
```

## Database migrations

Migrations live in `migrations/` (standard Flask-Migrate/Alembic
layout) and are generated/run through the `flask db` CLI, inside the
container so the Postgres dialect (`psycopg2`) is available:

```bash
docker compose exec web flask db migrate -m "Describe the change"
docker compose exec web flask db upgrade
```

Review every autogenerated migration before applying it - Alembic
autogenerate is a helpful starting point, not a guarantee, especially
around constraints and enums.

## Creating the first Admin manually

If you did not set `FIRST_ADMIN_*` in `.env`, create one manually:

```bash
docker compose exec web flask create-admin
```

This prompts for a username and password interactively. You can also
promote/reset an existing username to Admin the same way.

## Demo data (development only)

```bash
docker compose exec web flask seed-demo
```

Inserts a handful of contributors and transactions clearly marked as
`DEMO` (in notes and contributor names). **Never run this against a
production database** - it is for exercising the UI locally only. No
real historical financial figures are ever seeded automatically; only
structural data (settings, bank accounts, the `CHIKUMI 100`
contributor) is created by `flask init-base-data`.

## Running tests

```bash
source .venv/Scripts/activate
FLASK_ENV=testing python -m pytest -v
```

The suite (`tests/`) covers the financial rules called out in the spec:
Mukululo including Chikumi 100 exactly once, Friday/Sunday staying
separate while combining correctly, historical back-entry never
changing locked official totals, live post-go-live transactions
affecting official totals, deposits reducing awaiting-banking for the
correct fund, fund ownership surviving a cross-account deposit, voided
transactions being excluded from totals, bank reconciliation
differences, monthly/yearly aggregation, and role-based permissions.

## Disaster recovery

For the full one-command backup/restore workflow (new-VPS recovery and
fixing a broken installation in place), written for a non-technical
reader, see **[DISASTER_RECOVERY.md](DISASTER_RECOVERY.md)**. In short:

```bash
sudo scripts/backup-full.sh                      # daily, before your CloudPanel/rclone backup window
sudo scripts/recover.sh --backup <file.tar.gz>    # one command to restore everything
```

`scripts/backup-full.sh` bundles a verified `pg_dump`, the uploads
directory, `.env` secrets, and a checksummed manifest (record counts,
PostgreSQL version, git commit) into one archive under
`HOST_BACKUPS_DIR`. `scripts/recover.sh` validates that archive
(checksums, PostgreSQL-version compatibility, disk space) before
touching anything, delegates the database restore to the existing,
unchanged `scripts/restore-db.sh` (same overwrite protection,
atomicity and auto-recovery), restores uploads without ever deleting
the previous copy, and re-applies correct PostgreSQL/uploads
ownership using `scripts/lib-permissions.sh` - which detects the
running images' actual uid/gid rather than a hardcoded one, so the
permission problems from a past manual migration can't recur.

## Backup considerations

- On a VPS installed via `scripts/deploy-vps.sh` with a CloudPanel
  domain, the Postgres data, uploads and secrets already live under
  `/home/<cloudpanel-user>/spidqah-data/` so your existing
  CloudPanel/rclone backup workflow can cover them - see "CloudPanel
  persistent storage" above for exactly which paths to include and how
  to generate verified `pg_dump` output into `backups/` before each
  backup run (`scripts/backup-db.sh`, or the full
  `scripts/backup-full.sh` - see "Disaster recovery" above).
- Without CloudPanel integration (local development, or Docker run
  directly), the Postgres data lives in the named Docker volume
  `spidqah_postgres_data` instead. Back it up regularly, e.g.:
  ```bash
  docker compose exec db pg_dump -U <POSTGRES_USER> <POSTGRES_DB> > backup_$(date +%F).sql
  ```
- Store backups off the VPS (e.g. encrypted, in a separate location).
  This is a financial accountability application - losing the database
  means losing contribution and banking history.
- Test restores periodically, into a disposable database - never your
  production one. `scripts/restore-db.sh` works with or without
  CloudPanel integration (it reads `POSTGRES_USER`/`POSTGRES_DB` from
  `.env`) and refuses to run unless the target is empty/disposable or
  `--force` is given:
  ```bash
  scripts/restore-db.sh backup_2026-01-01.sql
  ```

## VPS deployment (automated)

`scripts/deploy-vps.sh` is a single, idempotent, root-run script that
deploys or updates SPIDQAH on a VPS with Docker and CloudPanel already
installed:

```bash
curl -fsSL https://raw.githubusercontent.com/Humran13/spidqah-collections-app/main/scripts/deploy-vps.sh | sudo bash
```

(or, once cloned: `sudo /opt/spidqah-collections-app/scripts/deploy-vps.sh`)

**On first run only**, it asks for the domain or subdomain this
instance will be served on (e.g. `col.example.com`) - create the
CloudPanel website for that domain first. You can skip the interactive
prompt by passing the domain as the first argument or in
`CLOUDPANEL_DOMAIN`, e.g.:

```bash
curl -fsSL https://raw.githubusercontent.com/Humran13/spidqah-collections-app/main/scripts/deploy-vps.sh -o install.sh
sudo CLOUDPANEL_DOMAIN=col.example.com bash install.sh
```

It clones (first run) or fast-forward-pulls `main` into
`/opt/spidqah-collections-app`, generates a production `.env` with
strong random secrets on first run only (and always preserves an
existing one on later runs), builds and starts the containers, waits
for both to report healthy, and verifies the app answers on
`127.0.0.1:8000` (never `0.0.0.0`) with PostgreSQL never published. It
never touches any other container, port 5000, CloudPanel, Nginx, or
runs any global Docker cleanup, and it refuses to continue (with a
clear error, no false "success") if a preflight or verification check
fails. Re-running it later is the update procedure: it pulls the
latest `main`, rebuilds, migrates, and restarts without ever resetting
the database, uploads, or secrets (and does not re-ask for the
domain).

### CloudPanel persistent storage

On first run, the installer looks up the CloudPanel website matching
the domain you gave it under `/home/*/htdocs/<domain>`, determines its
Linux user and home directory, and creates:

```text
/home/<cloudpanel-user>/
├── htdocs/<domain>/              (CloudPanel's own site directory - untouched)
└── spidqah-data/
    ├── postgres/                 # Postgres data directory (bind mount)
    ├── uploads/                  # Admin-uploaded files, e.g. PWA logo (bind mount)
    ├── backups/                  # verified pg_dump output (see below)
    └── config/.env               # the app's secrets (symlinked from
                                   # /opt/spidqah-collections-app/.env)
```

`docker-compose.yml` reads `HOST_POSTGRES_DIR` / `HOST_UPLOADS_DIR` /
`HOST_BACKUPS_DIR` from `.env` to bind-mount these directories; leaving
them unset (the local-development default) falls back to plain
Docker-managed named volumes as before. If no matching CloudPanel
website is found for the domain, the installer fails with a clear
error rather than guessing an owner.

**CloudPanel/rclone backup coverage:** confirm with your own CloudPanel
backup configuration whether it already includes the whole
`/home/<cloudpanel-user>/` tree or only `htdocs/`. If it is scoped to
`htdocs/` only, add
`/home/<cloudpanel-user>/spidqah-data` as an extra path to back up -
this is where the database, uploads and secrets now live. This change
does not modify CloudPanel's own backup configuration.

**PostgreSQL dumps:** `postgres/` is Postgres's live binary data
directory - do not restore it by copying files directly. Instead,
`scripts/backup-db.sh` produces a verified, gzip-compressed
`pg_dump` into `backups/` (keeping the 14 most recent):

```bash
sudo /opt/spidqah-collections-app/scripts/backup-db.sh
```

Add it to root's crontab to run shortly before your CloudPanel/rclone
backup window, e.g. nightly at 02:00 if backups run at 02:30:

```
0 2 * * * /opt/spidqah-collections-app/scripts/backup-db.sh >> /var/log/spidqah-backup.log 2>&1
```

### Restoring on a new VPS

1. Restore `/home/<cloudpanel-user>/spidqah-data/` (uploads, config,
   and a recent file from `backups/`) from your CloudPanel/rclone
   backup onto the new VPS, under the matching CloudPanel user.
2. Run the installer with the same domain:
   `sudo CLOUDPANEL_DOMAIN=col.example.com /opt/spidqah-collections-app/scripts/deploy-vps.sh`.
   Since `spidqah-data/config/.env` already exists, the installer
   preserves it (does not regenerate secrets) and reuses the restored
   `postgres/` and `uploads/` directories - it never overwrites an
   existing database, uploads, or secrets.
3. Once the containers are healthy, restore the database with
   `scripts/restore-db.sh` (not a raw copy of `postgres/`, and not a
   plain `psql` pipe - the installer already seeded a brand-new admin
   user and a `CHIKUMI 100` contributor into this fresh database before
   you get here, so importing the old dump directly would collide with
   that seed; this script checks for exactly that known-safe baseline,
   cleanly drops and recreates it, then restores):
   ```bash
   sudo /opt/spidqah-collections-app/scripts/restore-db.sh \
     /home/<cloudpanel-user>/spidqah-data/backups/spidqah_<timestamp>.sql.gz
   ```
   It refuses (exit 1, nothing changed) if the database already holds
   anything beyond that fresh seed - real users, contributors,
   transactions, deposits, adjustments or reconciliations - so it can
   never blindly import over, or silently overwrite, real financial
   records. Pass `--force` only after you have independently confirmed
   the target database is genuinely disposable.
4. Log in with the original credentials and continue with the original
   financial records.

After a successful first run, remaining manual steps to go live:

1. Point the CloudPanel site at `127.0.0.1:8000` with a reverse proxy
   and HTTPS (Let's Encrypt via CloudPanel) - not done by the script on
   purpose.
2. Add `scripts/backup-db.sh` to cron as shown above.
3. Log in with the Admin credentials the script prints on first run,
   change the password immediately, then set the correct go-live date
   under Admin -> Settings and bank account opening balances under
   Banking (each is an audited action).
4. Do **not** run `flask seed-demo` on the production database.

## Historical data import (spreadsheet)

The private ledger spreadsheet (e.g. `SPIDQAH 2026.xlsx`, gitignored -
see `.gitignore`, never committed) contains a `MUKULULO` sheet and a
`FRI & SUN` sheet, each a running ledger (brought-forward / received /
carried-forward balances per entry) alongside several unrelated
inventory sheets. The app never reads this file directly and it never
needs to exist on the VPS - instead there is a two-step, human-reviewed
workflow that keeps the spreadsheet local while only ever writing
small, aggregated **monthly totals** into the database:

1. **Locally**, parse and validate the spreadsheet into a JSON report:
   ```bash
   python scripts/parse_official_history.py "SPIDQAH 2026.xlsx" \
       --start 2026-01-01 --go-live 2026-09-18 > report.json
   ```
   This groups the `MUKULULO` sheet's `RECEIVED` column by calendar
   month (the separate `KIKUMI 100` mini-ledger is intentionally never
   read - its amounts are already folded into `RECEIVED`, so reading it
   too would double-count Mukululo), and groups the `FRI & SUN` sheet's
   `RECEIVED` column by month **and** by the trailing F/S day-letter on
   each row's date label. It cross-checks Friday+Sunday=Combined and
   Mukululo+Combined=Overall for every month, and refuses to guess: any
   row with a non-zero `RECEIVED` it cannot confidently date/classify
   is reported under `ambiguous_received_rows` and excluded rather than
   estimated. It also computes a separate ISSUED/outflow reconciliation
   (informational only - never used to reduce the official collected
   total or invent a bank deposit).

2. Take just the report's `payload_for_import` object (nine numbers per
   month - no contributor data, no spreadsheet content) and feed it to
   the safe, idempotent importer, dry-run first:
   ```bash
   cat payload.json | flask import-official-history --dry-run
   cat payload.json | flask import-official-history --apply
   ```
   Each month becomes a locked `HistoricalOfficialMonthlyTotal` row
   (Admin -> Historical Official Totals shows the same rows you'd get
   from entering them by hand there). Re-running the same payload is a
   safe no-op; if a month is already locked with **different** values,
   the importer refuses to touch anything and reports the conflict -
   applying is all-or-nothing across the whole payload, never partial.
   See `app/services/history_import.py` for the exact rules.

Individual historical contributor detail (from the physical books) is
entered separately later via Data Entry -> Historical Contributor
Entry, and never affects these locked official totals - see
`app/services/totals.py` for the cutover math between the two.

## Mukululo Use / Disbursement

Fund money spent (land, expenses, projects) is recorded as a separate, audited, voidable use that reduces the *available* Mukululo balance only - never contributions. Only collected money can be used; allocation runs current month first, then earlier months. Each use also records its **payment source** (unbanked cash reduces cash awaiting banking; banked funds post a bank adjustment; a use already recorded as a historical pre-bank cash movement is linked, never deducted twice) - separate from which months fund it. See [docs/MUKULULO_USE.md](docs/MUKULULO_USE.md).
