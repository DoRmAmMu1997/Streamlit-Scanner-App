# Operations guide

How to run, schedule, deploy, and maintain the scanner outside of clicking
around the Streamlit UI. Everything here assumes the repo is cloned and
dependencies are installed per the README's Setup section.

---

## Running scans headless

The daily scan command runs without Streamlit, a browser, or login:

```bash
python -m backend.jobs.run_daily_scan            # built-in deterministic set
python -m backend.jobs.run_daily_scan --config config/daily_scans.yaml
```

`config/daily_scans.yaml` is the committed Render/default schedule. It contains
no secrets, enables deterministic screeners, and keeps AI-heavy jobs disabled by
default. Copy/edit it or point `--config` at another file when a deployment needs
a custom schedule.

Exit code `0` means every scheduled scan finished without a fatal error;
non-zero means at least one scan failed, which is what schedulers should alert
on. Results land in the same scan-history database the UI reads (SCAN-002),
so runs show up on the Scan history page automatically.

## Computing forward-return validation rows

The validation dashboard is read-only: it shows rows already present in
`signal_forward_returns` and never starts a Dhan-backed compute pass from a
browser rerun. Run the VALID-004 job after daily scans, or on a separate
schedule, to fill missing/pending measurements:

```bash
python -m backend.jobs.compute_forward_returns --limit 500
```

Useful options:

```bash
python -m backend.jobs.compute_forward_returns --limit 1000 --as-of 2026-06-19
python -m backend.jobs.compute_forward_returns --horizon 20 --horizon 60
```

Exit code `0` means the batch ran and committed its best-effort results;
pending and insufficient rows are normal validation states, not scheduler
failures. Exit code `1` means setup or the batch boundary failed (for example,
credentials, schema, or database/session setup), and the scheduler should alert.

## Repairing dirty candle data (DATA-002)

`python app.py` runs a repair pass automatically once it has finished topping the
candle cache up, so the app always starts against the cleanest cache available.
Run it standalone when you want to inspect or force it:

```bash
python -m backend.jobs.repair_candle_cache --dry-run
```

```bash
python -m backend.jobs.repair_candle_cache
```

Useful options:

```bash
python -m backend.jobs.repair_candle_cache --force --symbol MOTHERSON --symbol LTF
```

Reading the summary line:

- `repaired` / `partial` — the cache file was rewritten and re-validated.
- `vendor_data` — findings we deliberately never auto-fix (a possible unadjusted
  split, or staleness Dhan cannot improve). Not a problem to chase.
- `unrepairable` — still dirty after the attempt; these symbols are being dropped
  from every scan and are the ones worth a human look. They are named individually
  as `STILL DIRTY (<codes>)`.
- `skipped` — no cache file yet, a recent attempt already failed on the same
  findings (a 7-day cooldown sidecar), or the repair needed credentials it did not
  have.

Exit code `0` means the pass ran; **symbols left dirty do not fail the job**,
because "the vendor's data is still bad" is a reported condition, not an
operational failure. Exit code `1` means a real error (an unreadable cache file,
or a write that could not complete).

If the summary reports a large `skipped` count with "repair needs Dhan
credentials", or the pass gives up on re-downloads after a few failures, check the
access token first — an expired `DHAN_ACCESS_TOKEN` produces exactly that, and
also silently freezes the candle cache at the date the token expired. Re-run
`python Dependencies/dhan_token_setup.py` to refresh it.

The command bootstraps the database schema, builds the same Dhan-backed
`DailyDataLoader` used by scans, calls the idempotent
`compute_pending_forward_returns()` service, and prints a secret-safe summary.
The worker reads detached work, closes its read transaction before any provider
call, and commits all horizons for each signal atomically. If a later signal fails,
the nonzero job outcome includes earlier committed progress; rerunning safely
continues unresolved work. Default batches contain at most 500 distinct signals,
rotating by oldest unresolved attempt time rather than repeatedly choosing the
same oldest signal. Configured benchmark failures remain eligible even after the
stock return completes; these retries fetch only the index and preserve stock facts.
An intentionally unconfigured benchmark exits that retry queue.

Apply `alembic upgrade head` before running the updated worker against an existing
database. VALID-005 adds attempt timing and benchmark retry metadata and backfills
legacy computed rows with missing benchmarks. History requests stop at `--as-of`;
future signals remain pending without a request. Positive integral horizons and
limits are required, repeated horizons are deduplicated, and the Python service
accepts an empty horizon sequence as a no-op. See the
[VALID-005 ADR](architecture/valid-005-forward-return-integrity.md) for details.
It does not re-run screeners, mutate scan history, or enable any AI jobs. Render
does not get a second cron service in this task; deployments can schedule this
command explicitly when they are ready for validation backfills.

## Inventorying official SEBI IPO filings

The consolidated component boundary is documented in the
[IPO Screener LLD](architecture/components/ipo-screener.md). Run the backend-only
IPO-002 inventory command manually or from a scheduler:

```bash
python -m backend.jobs.scan_ipo_filings
```

The default inclusive window starts seven days before the newest stored SEBI
filing publication date and ends today. A new database starts 30 days back. Use
an explicit window when replaying an incident, or request the full archive
deliberately:

```bash
python -m backend.jobs.scan_ipo_filings --from-date 2026-06-01 --to-date 2026-06-30
python -m backend.jobs.scan_ipo_filings --full-history
```

The command scans fixed official DRHP, RHP, and final-offer categories. It stores
the SEBI filing-detail URL and publication date but does **not** download or parse
PDFs. Each category commits atomically and independently. Exit code `0` means all
three categories succeeded; exit code `1` means at least one failed even if the
others committed. Failed categories emit structured lifecycle logs and durable
system audit events containing only category/date context and exception class.

Recovery is a normal rerun: correct the network/upstream parsing problem or
resolve the reported issue/document ownership conflict, then run the same date
window again. The seven-day overlap plus deterministic fingerprints makes the
operation idempotent. Avoid `--full-history` in routine schedules because it is
an explicit archive-import mode bounded by the client's 200-page safety cap.

## Downloading a registered IPO prospectus

IPO-003 intentionally adds no command-line job or scheduler hook. A backend
caller that already knows the parent issue and document ids explicitly invokes
the typed repository service:

```python
from backend.ipo import download_document

result = download_document(issue_id=42, document_id=108)
print(result.file_path, result.content_sha256, result.cache_hit)
```

Only registered DRHP/RHP rows are eligible. The service validates SEBI DNS,
every redirect, detail-page iframe shape, response type/size, PDF magic, and
cache-path containment. It then stores the file beneath
`DATA_DIR/ipo/documents/<sha256>.pdf`; the download stage leaves `page_count`
null because parsing is an independently contained IPO-010 operation. Repeating
the call rehashes a candidate cache file and uses it without HTTP only when the
bytes still match the stored digest.

On failure, the row becomes `download_failed` with no trusted file/hash metadata.
The durable audit contains only ids, document type, and a safe error code. Fix
the network/upstream/storage condition and call the service again. Do not delete
hash-named files manually to repair database state: one file may be shared by
multiple rows, and orphan cleanup is intentionally a later maintenance feature.
If the filing URL or document type is corrected during a transfer, the service
returns `source_changed`, preserves the revised row as `not_downloaded`, and
requires a fresh explicit call. This is expected provenance protection rather
than a cache failure. A secondary audit-store outage does not change the database
status or the stable error returned to the caller.

## Entering manual IPO financial evidence

IPO-004 is available to administrators as **Admin IPO extraction**. Inventory
the filing with IPO-002 and explicitly cache its DRHP/RHP with IPO-003 first.
The form intentionally does not download a missing source.

Select the IPO and cached document, confirm the units printed in the prospectus,
then enter all three fiscal periods, every singleton value/page, objects of issue,
and at least one peer row. Saving rehashes the local PDF, records the signed-in
admin and server UTC time, and appends an immutable revision. Correct mistakes by
prefilling and saving another revision; older rows remain visible in history.

IPO-005 requires PBT and finance cost for each fiscal period, plus total assets,
current liabilities, and post-issue shares. Each value needs the prospectus page
where it was transcribed. On a correction of an older IPO-004 revision these new
widgets are intentionally blank: enter the real source facts rather than accepting
a zero placeholder. `get_latest_ipo_ratios(issue_id)` then derives the sixteen
general-company ratios on demand. A missing upper price band suppresses only P/E,
P/B, EV/EBITDA, and EV/Sales; it does not invalidate operating ratios.

If the page says the cache is unavailable, call `download_document` again rather
than editing database paths or hashes. A source URL/type/hash change during entry
fails safely and requires reloading the page. Manual profiles expose canonical
INR/share values to backend callers but do not create a score or recommendation
inside the page render. Run the IPO screener or use the capability-gated
**Re-score all issues** action to derive factors from the newest approved
revision. Sector overrides for banks/NBFCs, AMCs, insurers, and loss-making
technology issuers remain unsupported.

## Running the complete IPO screener

### From the UI (IPO-011)

Pick **IPO Screener** in the screener dropdown and press **Run screener**. It
runs the same pipeline as the CLI below, needs no Dhan credentials or stock
universe, and reports one row per IPO issue. The sidebar's *Tune parameters*
expander maps one checkbox to each stage using human-readable labels. **Only
upcoming IPOs** retains the durable `only_active_issues` storage key but means
`drhp_filed`, `rhp_filed`, or `open`; **Maximum IPOs per run** stores
`max_issues`.

`draft_ai_extractions` is **off by default** because the button is
analyst-accessible and AI extraction spends Claude plan credit. The run blocks
the browser tab for its duration, so keep `max_issues` modest in the UI and
use the CLI for bulk runs.

Set `IPO_AUTO_APPROVE_HIGH_CONFIDENCE=true` to let fully verified
(`HIGH`-confidence) proposals convert without a human. It is off by default;
`MEDIUM` and weaker always wait for review. Autonomous approvals are recorded
against `ipo-automation@screener.local` so they are never mistaken for a human
attestation.

A verified RHP proposal now also carries the **cap price**, which approval
writes onto the issue. That is what lets an autonomous run reach a real
verdict: valuation is a critical factor, so an issue that never gets a price
band can only ever resolve to "Insufficient verified data". A DRHP is filed
before pricing and legitimately carries none, so those issues stay unpriced
until their RHP is extracted.

### From the CLI

IPO-008 provides the idempotent backend-only pipeline:

```bash
# Inventory -> download -> advisory enrichment -> deterministic re-score.
python -m backend.jobs.run_ipo_screener

# Also create review proposals from verified cached PDFs.
python -m backend.jobs.run_ipo_screener --extract

# Revisit reviewed extraction history for one issue. Pending and identical
# proposals still skip, so force never creates a duplicate review item.
python -m backend.jobs.run_ipo_screener --force-extract --issue-id 42

# Re-score existing evidence without filing, download, or web network work.
python -m backend.jobs.run_ipo_screener \
  --skip-scan --skip-download --skip-enrich --issue-id 42

# Deliberately remove the 25-issue paid-enrichment safety cap.
python -m backend.jobs.run_ipo_screener --max-enrichment-issues 0
```

`--extract` is deliberately opt-in because it spends Claude plan credit.
`--force-extract` implies `--extract`; it bypasses only reviewed-history
pre-skips. It never bypasses the database rule allowing one pending proposal
per document, and a semantically identical regenerated payload is still
suppressed. Review pending proposals under **Admin IPO extraction**. Approval
rehashes the cached bytes and atomically inserts the manual revision and review
transition; rejection preserves the attributable review record.

**After deploying IPO-014 (`20260927ipo014`).** Every proposal that was pending
before the migration has no trusted manual baseline, and a proposal whose
baseline went stale (a human saved evidence while the agent ran) can never be
approved either. Each still occupies its document's single pending slot, so
`--extract` and `--force-extract` keep skipping that document. Reject such
proposals on the **Admin IPO extraction** page (the page says which ones), then
re-run `python -m backend.jobs.run_ipo_screener --extract` to draft fresh,
baseline-bound proposals.

PDF parsing runs in a short-lived spawned worker. The defaults are 60 seconds,
800 pages, 20 tables per page, 250 rows per table, 50 columns per row, 100,000
cells per document, 200 characters per cell, 20,000 text characters per page,
2,000,000 per document, and a 16 MiB serialized result. Linux additionally
limits the child address space to 512 MiB. Windows relies on wall-time plus
object/text/result limits; the lack of a portable hard RSS cap is an accepted
residual risk. Timeout, crash, malformed output, resource exhaustion, and
empty/scanned PDFs become review-required receipts rather than wedging the job
or being treated as complete extraction.

Only exact, complete `Decimal` tokens bound to the original page and table cell
or text span can become cited financial facts. Units must be cited in the same
table/header or bounded text context; the expected financial label must share
the value row, and a fiscal period must share the value column. Objects of issue
must equal an original cited line/cell rather than a model paraphrase. The three
fiscal-year ends must be distinct, annual, and oldest-first. Submission and
approval both re-resolve v2 receipts from the hash-verified cached PDF. Legacy,
forged, or low-confidence proposals remain review-required and cannot silently
acquire stronger confidence.

SerpAPI remains optional. Persisted issuer name and price band are the query
authority; incompatible caller arguments fail before network access. Results
are quarantined per item, so a hostile result cannot suppress clean siblings.
All-hostile or malformed batches are `NOT_EVALUABLE`. Web observations are
advisory: they may provide the bounded five-point GMP factor or request human
review, but litigation hard cautions require corroborated official or
approved-manual evidence. Identical observations update `last_seen_at` instead
of creating duplicate rows. GMP numbers must share the same sentence/clause
and result field as `GMP`/`grey market premium` and be at most 40 characters
away. Results are deduplicated and sorted by semantic hash before aggregation,
so duplicates and provider ordering cannot change influence.

### After deploying a new IPO scorer version (IPO-013)

The dashboard's Recommended / Not Recommended sections, and the screener's
`rating` column, show only *verified current* evaluations (see
[IPO-013](architecture/ipo-013-current-evaluation-state.md)). A deploy that bumps
`SCREENER_MODEL_VERSION` (IPO-013 itself moved it to `ipo-013-v3`) leaves every
stored verdict "Historical" until it is re-scored, so those sections are empty
right after the deploy. Re-score once, straight after deploying; it makes no
filing, download or web calls:

```bash
python -m backend.jobs.run_ipo_screener --skip-scan --skip-download --skip-enrich
```

(or use **Re-score all issues** on the IPO dashboard). If a rescore instead
fails with `IpoReceiptDerivationChangedError`, the scoring code changed its
output without a version bump: bump `SCREENER_MODEL_VERSION` in
`backend/ipo/scoring/service.py`, regenerate the receipt golden with
`UPDATE_GOLDEN=1 python -m pytest tests/test_ipo_scoring_service.py`, and redeploy.

The shared provider client streams at most 1 MiB before JSON decoding and caps
each string field at 2,000 characters. Missing, malformed, or understated
`Content-Length` does not bypass the streamed limit. Cleanup is always attempted
without replacing the primary redacted error or cancellation.

### Reading an `ipo_enrichment_failed` warning

The log records the exception's class name and HTTP status, never the provider's
message (upstream text is untrusted). The class is the diagnosis:

| `error_type` | What happened | What to do |
|---|---|---|
| `SerpApiQuotaError` | The plan has no searches left. | Nothing until the quota resets. The run stops enriching and prints `enrichment=quota_exhausted`. Reduce run size or raise the plan. |
| `SerpApiRateLimitError` | Throttled (HTTP 429, no quota message). | Transient; re-run later, and consider fewer issues per run. A run of consecutive throttles stops the stage and prints `enrichment=rate_limited`. |
| `SerpApiAuthError` | Key rejected (HTTP 401/403). | The first rejection stops enrichment, prints `enrichment=auth_failed`, and exits nonzero. Fix `SERPAPI_API_KEY`. |
| `SerpApiSearchError` | Transport failure, timeout, 5xx, oversize or non-JSON body. | Usually transient; check the `status_code` field. |

A query Google simply had no results for is **not** a failure only when the
known exact message arrives with an HTTP-success status. Substring lookalikes or
failing statuses keep their typed error. Provider prose is never copied into an
exception or log; it is used privately for classification and callers receive
fixed application-owned messages.

**Budget note.** Enrichment issues one search per signal type (8) per issue on
every run, with no freshness reuse. Both the Streamlit default and headless job
enrich at most 25 issues (200 searches); download, extraction, and scoring still
cover the complete selected set. The totals line reports
`enrichment_skipped_budget=N`. Pass `--max-enrichment-issues 0` only when an
operator deliberately accepts an uncapped run. This remains a per-run guard, so
size schedules and other SerpAPI consumers against the monthly plan too. Only
issues whose offer has not finished are selected by default — see "Which issues
a run touches" below.

### Which issues a run touches

A run processes issues in `drhp_filed`, `rhp_filed`, and `open` only. SEBI's
final-offer filing maps to `closed`, and that document is filed *after* the issue
completes, so scanning those spends quota on a decision nobody can act on. Listed
issues are archived history and are likewise skipped.

This is a lifecycle-stage rule, not a date comparison: the issue row carries no
listing date, and `open_date`/`close_date` are never populated by ingestion.

Naming issues explicitly overrides the filter — `--issue-id N` still reaches a
finished issue, so it can be deliberately re-downloaded, re-extracted, or
re-scored after a rule change. `--include-finished` lifts the filter for a whole
run, which is the way to retry a failed download or back-apply a scoring change
across every finished issue without enumerating ids by hand.

Each run reports `skipped_finished=N` in its totals line, so a drop in the
evaluated count is never silent.

Scoring reads issue, approved profile, ratio receipts, subscription, and
enrichment as one immutable snapshot. The semantic fingerprint excludes
database ids; unchanged reruns insert neither duplicate enrichment evidence nor
duplicate evaluations. Every result exposes all seven factor breakdown rows,
whose weighted contributions sum to the score. The dashboard performs no
network work, shows registered DRHP/RHP sources even for unscored issues, and
marks an evaluation stale when newer evidence is awaiting a re-score.

High leverage remains fail-closed unless the cited objects-of-issue proposition
affirmatively allocates proceeds to debt repayment. Negative contractions,
prohibitions, conflicting repayment clauses, ambiguous wording, and missing
evidence cannot suppress the caution; an unrelated negative clause does not
taint a separate affirmative repayment proposition.

The IPO dashboard and proposal-review UI neutralize all CommonMark punctuation
in untrusted issuer names, source URLs/labels, model/verifier text, reasons,
flags, and validation errors before Markdown-capable widgets. Structured JSON
and dataframes remain structured, and unsafe HTML is never enabled.

### Scheduling on Windows (Task Scheduler)

```powershell
$action = New-ScheduledTaskAction -Execute "python" `
    -Argument "-m backend.jobs.run_daily_scan" `
    -WorkingDirectory "C:\path\to\Streamlit-Scanner-App"
$trigger = New-ScheduledTaskTrigger -Daily -At 18:30
Register-ScheduledTask -TaskName "scanner-daily-scan" -Action $action -Trigger $trigger
```

### Scheduling on Linux/macOS (cron)

```cron
# Weekdays at 18:30 IST, after market close + data settlement.
CRON_TZ=Asia/Kolkata
30 18 * * 1-5  cd /path/to/Streamlit-Scanner-App && python -m backend.jobs.run_daily_scan >> /var/log/scanner-daily.log 2>&1
```

`CRON_TZ` is supported by common Linux cron implementations. If the scheduler
does not support it, including the cron shipped with macOS, set the host timezone
to `Asia/Kolkata` or translate 18:30 IST into the host timezone explicitly.

Set `LOG_FORMAT=json` for scheduled runs if a log aggregator will read the
output; the default "auto" already picks JSON when `APP_ENV=production`.

---

## Daily scan notifications (ALERT-001)

After the daily scan finishes, the job can send a summary (status, symbols
scanned, shortlisted count, top-10 ranked results, failures, and an app link) to
**Telegram and/or email**. Both channels are **opt-in**: each fires only when all
of its variables are set, and a send failure is logged but never changes the
job's exit code. A failed/aborted run (bad config, DB down, crash) sends a
failure alert too.

Set the variables for the channel(s) you want. Use `Dependencies/.env` for a
local Python run, the root `.env` for Docker Compose, or the Render dashboard
`sync: false` values on the `scanner-daily-scan` cron service:

```bash
APP_URL=https://your-scanner.example.com      # used for the "Open the app" link

# Preferences (ALERT-002). Defaults: on, full. An admin can also change these
# (and the destination) at runtime from Admin settings — see the note below.
ALERT_ENABLED=true                            # set false to silence alerts without removing creds
ALERT_CONTENT=full                            # full = include top results; summary = counts only

# Telegram (bot token from @BotFather; numeric chat id from getUpdates)
TELEGRAM_BOT_TOKEN=123456:AA...
TELEGRAM_CHAT_ID=987654321

# Email over SMTP (STARTTLS, e.g. port 587). SMTP_FROM defaults to SMTP_USER.
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=you@example.com
SMTP_PASSWORD=app-password
ALERT_EMAIL_TO=you@example.com
```

`TELEGRAM_BOT_TOKEN` and `SMTP_PASSWORD` are masked by the shared redactor, and
the message body is built only from non-secret summary fields, so secrets never
appear in a notification. Leave a channel's variables unset to disable it; with
none set, the scan runs normally and notification is skipped.

**Runtime preferences (ALERT-002).** An admin can change `ALERT_ENABLED`,
`ALERT_CONTENT`, and the non-secret destinations `TELEGRAM_CHAT_ID` /
`ALERT_EMAIL_TO` from the **Admin settings** page without a redeploy; changes are
validated, audited, applied immediately, and replayed on the next start (the daily
job included). Destination values are masked in audit/log/save feedback even though
`app_config` stores them for delivery. Channel credentials stay environment-only.

---

## Speeding up the candle prefetch (PERF-001)

`python app.py` backfills ~10 years of candles for every mapped stock before
the UI starts. By default that fetch is sequential. To overlap Dhan network
latency with local parquet writes:

```env
SCANNER_DHAN_FETCH_WORKERS=4
```

Worth knowing before turning it up:

- The **global request rate does not increase**. All workers share one request
  pacer that enforces `SCANNER_DHAN_REQUEST_DELAY_SECONDS` (default 0.5s)
  across threads, so Dhan sees the same request spacing as sequential mode.
  The win comes from overlapping wait time with parquet I/O and response
  parsing, which matters most on the first 10-year download.
- Values are clamped to 1-8. `1` (the default) is the long-standing
  sequential path, byte-for-byte.
- Scan-time loads are mostly local cache hits, so workers help them far less
  than they help the prefetch.

---

## AI output validation attempts (AI-004)

Malformed or incomplete AI verdict JSON is retried within a small, bounded
attempt budget:

```env
SCANNER_AI_MAX_ATTEMPTS=2
```

The default `2` means one initial attempt plus one validation retry. Setting
1 disables validation retries; larger values are clamped to `1`-`3`. Raising
the value can recover another transient formatting failure, but every additional
attempt re-runs the agentic loop and consumes Agent SDK credit. SDK, CLI,
usage-limit, and unsafe-research failures are never retried because another
model call cannot repair them.

The AI agents also **quarantine untrusted research evidence** (TEST-003): scraped
Screener.in / SerpAPI / concall text is scanned for model-directed instructions
before it reaches the model, and on a hit the agent fails closed with a
`PromptInjectionEvidence` error rather than producing a verdict. These surface as
ordinary `error` AI evaluations in `ai_evaluations`; the hostile text is never
logged.

---

## Candle data quality (DATA-001)

Every OHLCV frame is validated at the loader boundary before a screener runs, so
malformed or stale vendor data cannot produce a false signal. This changes how a
run's status should be read:

- **Fatal findings** (high < low, NaN/inf, duplicate dates, negative volume,
  missing columns) **quarantine** that symbol's frame: it is dropped from the
  scan and the run is downgraded to `PARTIAL` — or `FAILED` if no usable symbols
  remain. So a `PARTIAL` run may mean "bad data for some symbols", not a bug.
- **Warning findings** (stale latest candle, large calendar gaps, suspicious
  overnight price jumps) do **not** block scanning; they are recorded only.

Where to look:

- **Admin health page** → *Candle data quality* shows the newest persisted
  receipt (checked/usable counts + a capped, redacted findings sample).
- **Logs**: `candle_data_quality_warning` / `candle_data_quality_failed` events
  carry the finding codes (never raw prices).
- **Database**: each run's `scan_runs.data_quality_json` holds the full receipt
  for that run.

Stale findings tolerate a normal long weekend (see `STALE_LATEST_TOLERANCE_DAYS`),
so a routine off-day run does not flag the whole universe as stale.

---

## Audit log (OBS-003)

Important user actions — sign-ins (`login_success` / `login_denied`), manual scans
(`manual_scan_started`), the startup data refresh (`data_refresh_started`), config
changes (`config_changed`), CSV exports (`export_downloaded`), and admin-page
access (`admin_page_accessed`) — are recorded with the actor email, a UTC
timestamp, and redacted metadata.

Where to look:

- **Audit log page** (admins) → top view selector → *Audit log*: filter by event,
  email, and row limit. System actions (the startup refresh) appear as `system`.
- **Logs**: the same events are emitted to the structured log stream.
- **Database**: the `audit_logs` table (same database as scan history). It is
  covered by the same backup as scan history (see *Backing up scan history*); no
  separate step.

Recording is best-effort: a database hiccup never blocks the user's action. First
run paths bootstrap the schema before audit writes, so a missing row means the
database could not be made ready or the write failed, not that the action failed.

**Runtime settings (admins).** The *Admin settings* page edits `LOG_LEVEL`,
`LOG_FORMAT`, and the ALERT-002 preferences/destinations at runtime; changes are
validated, stored in `app_config`, applied immediately, replayed on restart, and
recorded as `config_changed` (with destination values masked). Credentials and
auth/infra settings are intentionally not editable there — change those via
environment variables and restart.

---

## Database: SQLite locally, Postgres when shared

Local default: `sqlite:///data/scanner.db` (WAL mode, created automatically,
migrations applied on startup). That is the right answer for one user on one
machine.

Move to Postgres when the daily job and the UI run on different machines, or
when more than one person reads scan history:

```env
DATABASE_URL=postgresql+psycopg://scanner:<percent-encoded-password>@db-host:5432/scanner
```

The normal pinned setup installs `psycopg[binary]`, which supplies the psycopg 3
driver used by this URL. Deployment images should use the same
`requirements.txt` plus `constraints.txt` install documented in the README.

The schema is managed by Alembic; both the app and the daily job run
`alembic upgrade head` equivalent automatically at startup. To pre-provision
or debug: `python -m alembic upgrade head`.

### Worked example: self-hosted Postgres, end to end

The steps below take a machine with nothing on it to a scanner reading and
writing shared Postgres history. Substitute a managed instance (Render, RDS,
Cloud SQL) from step 3 onward — the app-side steps are identical.

1. **Provision Postgres** (any 15+ works; the container route is the fastest
   self-hosted path). Create the container environment file outside the
   repository, restrict it to your account, and edit it with your normal
   secret-aware editor:

   ```bash
   touch postgres.env
   chmod 600 postgres.env
   ${EDITOR:-vi} postgres.env
   ```

   Put the values below in that protected file. Generate a real strong
   password; do not paste it into a command line.

   ```env
   POSTGRES_USER=scanner
   POSTGRES_PASSWORD=<generate and paste a strong password here>
   POSTGRES_DB=scanner
   ```

   Docker reads the values from the file, so the password does not enter shell
   history or the process argument list:

   ```bash
   docker run -d --name scanner-postgres \
     --env-file postgres.env \
     -p 5432:5432 \
     -v scanner-pgdata:/var/lib/postgresql \
     postgres:19
   ```

   Never commit `postgres.env`; use the host's secret manager when one is
   available. For a package-managed server, create the role/database as an
   administrator and use psql's hidden password prompt instead of embedding a
   password in SQL history:

   ```sql
   CREATE ROLE scanner WITH LOGIN;
   CREATE DATABASE scanner OWNER scanner;
   \password scanner
   ```

   The app needs no superuser rights: Alembic creates every table as the
   `scanner` role, so database ownership is the only privilege required.

2. **Point the app at it.** Keep the URL in the already-ignored
   `Dependencies/.env`, protect that file before editing it, and use a
   deployment secret manager in production:

   ```bash
   touch Dependencies/.env
   chmod 600 Dependencies/.env
   ${EDITOR:-vi} Dependencies/.env
   ```

   ```env
   DATABASE_URL=postgresql+psycopg://scanner:<percent-encoded-password>@db-host:5432/scanner
   ```

   A URL password is not plain text with delimiters: percent-encode reserved
   characters such as `@`, `:`, `/`, `?`, `#`, and `%` (`@` becomes `%40`).
   This prompt reads the password without echoing it or placing it in command
   history/process arguments; paste the encoded result into the protected env
   file, not into a shell command:

   ```bash
   python -c "from getpass import getpass; from urllib.parse import quote; print(quote(getpass('Database password: '), safe=''))"
   ```

   Production deployments (`APP_ENV=production`) must also set `DATA_DIR`
   explicitly — startup validation refuses implicit local fallbacks.

3. **Apply the schema.** Nothing to script: the Streamlit app and the headless
   daily job both run the migration pass automatically at startup. To
   pre-provision from a workstation instead (e.g. before first deploy):

   ```bash
   python -m alembic upgrade head
   ```

   The settings loader reads `Dependencies/.env`, so no credential needs to
   be repeated on the command line.

4. **Verify.** `psql` should show the Alembic version and the scanner tables:

   ```bash
   psql -h db-host -U scanner -d scanner -W \
     -c "SELECT version_num FROM alembic_version;" -c "\dt"
   ```

   `-W` asks for the password interactively rather than exposing it in process
   arguments.

   Then run one scan and confirm it lands: the **Scan history** view lists the
   run, and **Admin health** shows the database as reachable. From the shell:
   `SELECT id, screener_key, status FROM scan_runs ORDER BY id DESC LIMIT 3;`.

### Moving existing SQLite history into Postgres

Switching `DATABASE_URL` starts you with an **empty** Postgres history; the
old runs stay in `data/scanner.db` unless you copy them. The recipe below
moves everything (runs, results, audit rows, IPO evidence) in dependency
order.

1. **Stop every writer** — the Streamlit app and any scheduled jobs. A copy
   taken while a scan is writing is torn.
2. **Build the empty schema on Postgres first** (step 3 above). The copy
   script inserts into tables Alembic created, so both sides agree on shape,
   and `alembic_version` is already correct on the target — do not copy that
   table.
3. **Copy rows in dependency order.** One-off operator script, run from the
   repo root (it reuses the ORM metadata, so new tables are picked up
   automatically):

   ```python
   import os

   from sqlalchemy import create_engine, select, text

   from backend.storage.models import Base

   source = create_engine("sqlite:///data/scanner.db")
   target = create_engine(os.environ["DATABASE_URL"])

   with source.connect() as read, target.begin() as write:
       # SQLite stored these timestamps as naive UTC. Fix the session
       # timezone so Postgres does not reinterpret them as local time.
       write.execute(text("SET TIME ZONE 'UTC'"))
       # sorted_tables yields parents before children, so foreign keys
       # (scan_results -> scan_runs, IPO children -> ipo_issues) are safe.
       for table in Base.metadata.sorted_tables:
           rows = [dict(row._mapping) for row in read.execute(select(table))]
           if rows:
               write.execute(table.insert(), rows)

   with target.begin() as write:
       # The rows arrived with their original primary keys, so each serial
       # sequence still says "next id = 1". Bump every sequence past the
       # copied maximum or the first new scan fails with a duplicate key.
       for table in Base.metadata.sorted_tables:
           if "id" not in table.columns:
               continue
           sequence = write.execute(
               text(f"SELECT pg_get_serial_sequence('{table.name}', 'id')")
           ).scalar()
           if sequence:
               write.execute(
                   text(
                       f"SELECT setval('{sequence}', "
                       f"(SELECT COALESCE(MAX(id), 1) FROM {table.name}))"
                   )
               )
   ```

4. **Verify counts, then flip.** Compare `SELECT COUNT(*)` for `scan_runs`,
   `scan_results`, and `audit_logs` on both sides; open the Scan history page
   against Postgres and spot-check an old run's details. Only then make the
   new `DATABASE_URL` permanent. Keep `data/scanner.db` (and its `-wal`/`-shm`
   siblings) as the rollback copy until the first few Postgres-backed scans
   look healthy.

### Connection-pool behavior and guidance

- The engine enables **`pool_pre_ping` automatically for any non-SQLite URL**
  (DEPLOY-004): managed Postgres proxies, PgBouncer, and cloud NAT silently
  drop idle TCP connections, and without the ping the first scan after a
  quiet stretch inherits a dead pooled connection and fails with "server
  closed the connection unexpectedly". The ping is one lightweight round-trip
  per checkout; SQLite behavior is unchanged.
- SQLAlchemy's defaults (pool of 5, overflow 10) are ample here: the UI holds
  sessions only for short transactions, and the daily job is a single writer.
  Size the *database's* `max_connections` for the number of app instances,
  not the other way around.
- If you front Postgres with **PgBouncer**, use *session* pooling. The app's
  short `session_scope()` transactions are compatible with transaction
  pooling too, but session pooling avoids surprises with any
  connection-scoped state and is the conservative default.

---

## Docker / container deployment

### Local production mode with Docker Compose

Use Compose when you want the app and database to run locally the same way they
would in a small production deployment:

```bash
cp .env.example .env
cp .streamlit/secrets.example.toml .streamlit/secrets.toml
```

Edit `.env` with real Dhan credentials and either `ADMIN_EMAILS` or
`ALLOWED_EMAILS`, then edit `.streamlit/secrets.toml` with the Google OIDC
client details. Secrets stay in local files: `docker-compose.yml` mounts
`.streamlit/secrets.toml` read-only at `/app/.streamlit/secrets.toml` instead of
baking it into the image.

Start the stack:

```bash
docker compose up --build
```

The two long-lived services are:

- `scanner-ui` - builds the local `Dockerfile`, listens on
  `${SCANNER_UI_PORT:-8501}:8501`, runs with `APP_ENV=production`,
  `AUTH_REQUIRED=true`, and stores app-generated files under `/data`.
- `postgres` - runs `postgres:19-bookworm` on the private Compose network with
  no host port. The UI reaches it through
  `postgresql+psycopg://...@postgres:5432/...`.

The volumes are intentionally separate:

- `scanner-data` backs `/data` for candle caches, fundamentals caches, and any
  local fallback artifacts.
- `postgres-data` backs `/var/lib/postgresql` so scan history survives
  container replacement. (Postgres 18+ images keep the cluster in
  `/var/lib/postgresql/<major>/docker`, `19/docker` here; the pre-18
  `.../data` mount point would be ignored.)

Stop the stack without deleting those volumes:

```bash
docker compose down
```

Delete the containers and both named volumes when you deliberately want a clean
local production environment:

```bash
docker compose down --volumes
```

Run the daily job against the same Postgres database and `/data` volume:

```bash
docker compose run --rm scanner-ui python -m backend.jobs.run_daily_scan --config config/daily_scans.yaml
```

ALERT-001 notifications work from this Compose job too. Fill the optional
notification section in the root `.env`; `docker-compose.yml` passes those
values into `scanner-ui`. Leave a channel blank to keep it disabled.

Troubleshooting notes:

- `docker compose config` prints the fully interpolated stack and catches a
  missing or malformed `.env` before containers start. Once `.env` contains real
  credentials, treat that output as sensitive and do not paste it into tickets or
  chat.
- `docker compose ps` shows whether `postgres` is healthy; the UI waits for that
  health check before booting to avoid first-start database races.
- `docker compose logs scanner-ui` is the fastest place to check production
  config failures, auth setup errors, or migration failures.
- Use `docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`
  if you need a database shell; there is no host `5432` exposure by design.

### Single-container image checks

Build the production image from the repository root:

```bash
docker build -t streamlit-scanner-app .
```

The image runs `streamlit run app.py` directly, listens on `0.0.0.0:8501`, and
stores runtime data under `DATA_DIR=/data`. It defaults to production and
auth-required mode so a deployed container fails closed until the required
environment and Google OIDC secrets are supplied.

For a local smoke test:

```bash
docker run --rm \
  -p 8501:8501 \
  -e APP_ENV=development \
  -e AUTH_REQUIRED=false \
  -e DATA_DIR=/data \
  -v streamlit-scanner-data:/data \
  streamlit-scanner-app
```

For production, keep `/data` on persistent storage and point `DATABASE_URL` at
Postgres. Put `DATABASE_URL`, `DHAN_CLIENT_ID`, and `DHAN_ACCESS_TOKEN` in the
already-ignored `Dependencies/.env` file described above, then protect it with
`chmod 600 Dependencies/.env`. Docker's `--env-file` option keeps those values
out of shell history and the process arguments. Prefer the host platform's
managed secret/environment injection for long-lived deployments:

```bash
docker run -d --name streamlit-scanner-app \
  -p 8501:8501 \
  --env-file Dependencies/.env \
  -e APP_ENV=production \
  -e AUTH_REQUIRED=true \
  -e DATA_DIR=/data \
  -e ALLOWED_EMAILS=you@gmail.com \
  -e ADMIN_EMAILS=you@gmail.com \
  -e LOG_FORMAT=json \
  -v streamlit-scanner-data:/data \
  -v /absolute/path/secrets.toml:/app/.streamlit/secrets.toml:ro \
  streamlit-scanner-app
```

Container checklist:

- `DATA_DIR=/data` must be backed by a persistent Docker volume or host mount.
- `DATABASE_URL` should be Postgres for shared/deployed use; the pinned runtime
  install includes `psycopg[binary]`.
- `.streamlit/secrets.toml` must be supplied by a read-only bind mount or the
  hosting platform's secret injection. Do not bake it into the image.
- Dhan and optional SerpAPI/Claude settings should be environment variables or
  managed secrets, not files copied into the image.
- The image health check reads `http://127.0.0.1:8501/_stcore/health`.

Run the headless daily job with the same image and runtime configuration:

```bash
docker run --rm \
  --entrypoint python \
  --env-file Dependencies/.env \
  -e APP_ENV=production \
  -e AUTH_REQUIRED=true \
  -e DATA_DIR=/data \
  -v streamlit-scanner-data:/data \
  -v /absolute/path/secrets.toml:/app/.streamlit/secrets.toml:ro \
  streamlit-scanner-app \
  -m backend.jobs.run_daily_scan --config config/daily_scans.yaml
```

### Backing up scan history

SQLite: copy `data/scanner.db` while the app is idle, or use the safe online
method:

```bash
sqlite3 data/scanner.db ".backup data/scanner-backup.db"
```

Compose/Postgres: keep `postgres-data` as the durable volume and back it up with
Postgres tooling rather than copying live database files:

```bash
docker compose exec postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > scanner.sql
```

For a local restore into a fresh Compose database, start from
`docker compose down --volumes`, bring the stack back up, then load the dump with
`docker compose exec -T postgres psql -U "$POSTGRES_USER" "$POSTGRES_DB" < scanner.sql`.

#### Upgrading the Compose Postgres major version (18 → 19)

A new Postgres major cannot open the previous major's data files. Since 18 the
image keeps each major's cluster in its own directory under the volume at
`/var/lib/postgresql` (`18/docker`, now `19/docker`). An existing stack would
therefore start **empty** on 19, with the 18 data still sitting unused in the
volume. Move the data with a dump and restore, **before** pulling the new
`docker-compose.yml` (or with the old image still selected):

```bash
# 1. While still on 18: dump scan history.
docker compose exec postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > scanner-pg18.sql

# 2. Stop the stack and remove ONLY the Postgres volume. `down --volumes`
#    would also delete scanner-data (the candle and fundamentals caches).
docker compose down
docker volume ls --filter name=postgres-data   # e.g. <project>_postgres-data
docker volume rm <project>_postgres-data

# 3. Switch to the 19 docker-compose.yml, start Postgres alone, and restore.
docker compose up -d --wait postgres
docker compose exec -T postgres psql -U "$POSTGRES_USER" "$POSTGRES_DB" < scanner-pg18.sql

# 4. Start the full stack. The app's schema bootstrap sees the restored
#    Alembic revision and does not re-create tables.
docker compose up -d --wait
```

Keep `scanner-pg18.sql` until the app shows your previous scan history.

The candle cache (`data/cache/daily/*.parquet`) is *re-downloadable* and does
not need backup; the scan-history database is the part you cannot regenerate.

---

## Deploying to Render (managed)

`render.yaml` (DEPLOY-003) is a Render **Blueprint** that provisions the whole
stack from one file: a Streamlit **web service**, a managed **Postgres** database,
a **persistent disk** for the web service's candle cache, and a **cron job** for
the daily scan. It reuses the same production `Dockerfile` as Docker Compose, so
Render runs the exact image you can build locally. The design rationale lives in
[the deployment-runtime LLD](architecture/components/deployment-runtime.md#9-render-managed-deployment-deploy-003).

### First deploy

1. Push the repo to GitHub/GitLab and, in the Render dashboard, create a new
   **Blueprint** pointing at it. Render reads `render.yaml` and proposes the
   `scanner-db` database, `scanner-web` web service, and `scanner-daily-scan`
   cron job.
2. Fill in the `sync: false` env vars Render prompts for (they are never
   committed): `DHAN_CLIENT_ID`, `DHAN_ACCESS_TOKEN`, `ALLOWED_EMAILS` and/or
   `ADMIN_EMAILS`, and optionally `SERPAPI_API_KEY`. For ALERT-001, set
   `APP_URL` on the cron to the public scanner URL and fill either the Telegram
   pair (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) or the SMTP set
   (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, optional
   `SMTP_FROM`, `ALERT_EMAIL_TO`) if you want scheduled notifications. Leave
   them blank to keep alerts disabled. `DATABASE_URL` is wired
   automatically from `scanner-db` — Render emits a bare `postgresql://` URL and
   the app rewrites it to the pinned psycopg v3 driver at startup, so no manual
   editing is needed. The database uses `ipAllowList: []`, so public internet
   database connections are closed while Render services keep using the internal
   `fromDatabase` connection string.
3. Add the Google OIDC secrets as a Render **Secret File** on `scanner-web` at
   filename `streamlit-secrets.toml` (same `[auth]` + `[auth.google]` shape as
   `.streamlit/secrets.example.toml`). Render exposes Docker secret files at
   `/etc/secrets/streamlit-secrets.toml`; the Blueprint's web `dockerCommand`
   passes that path with `--secrets.files` so Streamlit can load it. Set
   `redirect_uri` to your service URL, e.g.
   `https://scanner-web.onrender.com/oauth2callback`, and add that URL to the
   Google OAuth client's authorized redirect URIs.
4. Apply the Blueprint. On first boot either service runs `alembic upgrade head`
   automatically, so the fresh Postgres is initialized.

### Persistent disk and the candle cache

The disk attaches to `scanner-web` only (Render disks are single-attach) and is
mounted at `DATA_DIR`. Both default to `/data`; change them together to
relocate the persistent path. The disk starts empty, so after the first deploy
open a **Render Shell** on `scanner-web` and seed the universe CSVs the UI needs
for screener selection. This works on an empty disk because the pinned Hemant
symbol lists ship inside the image under `data/universes/sources/` and are
resolved relative to the code, not to `DATA_DIR` (DEPLOY-005):

```bash
python -c "from backend.universe_builder import refresh_universe_files; refresh_universe_files()"
```

The candle cache then warms lazily as scans run and charts are viewed; to
pre-warm the full 10-year cache, run the same prefetch the local CLI uses against
the mounted disk.

### The daily-scan cron

`scanner-daily-scan` runs on Render's UTC schedule (default `30 13 * * 1-5` =
19:00 IST weekdays). It runs on an **ephemeral** filesystem with no disk, so its
`dockerCommand` first regenerates the universe CSVs, then runs
`python -m backend.jobs.run_daily_scan --config config/daily_scans.yaml`; it
fetches candles fresh from Dhan and writes results to the **shared Postgres**,
which is what the web UI's Scan history page reads. A cold candle cache costs the
cron time, not correctness.

The referenced `config/daily_scans.yaml` is committed so the Render image always
contains the cron schedule it runs. Use it as the production default, copy/edit it
for custom deployments, or change the Blueprint command to another committed
config path. AI-heavy jobs remain disabled by default; enable them deliberately
only after setting the optional AI/search secrets and cost limits you want.
If ALERT-001 variables are present on the cron service, it sends the summary
after successful/partial scans and fatal pre-scan failures; delivery errors are
logged but never change the cron exit code.

### Troubleshooting

- **Web service won't bind**: confirm the start command serves `$PORT` (the
  Blueprint's `dockerCommand` does); the image's own `8501` CMD is overridden.
- **Production config error on boot**: `scanner-web` fails closed until
  `DHAN_*`, `AUTH_REQUIRED=true`, and an allow/admin email are set, and the OIDC
  Secret File exists as `/etc/secrets/streamlit-secrets.toml`.
- **Health check failing**: Render polls `/_stcore/health`; check
  `scanner-web` logs for a config or migration error.

---

## Credential rotation

| Credential | Where it lives | How to rotate |
|---|---|---|
| Dhan access token | `Dependencies/.env` (`DHAN_ACCESS_TOKEN`) | Tokens expire periodically. Run `python Dependencies/dhan_token_setup.py`, which walks the OAuth flow and rewrites the token in `.env`. |
| SerpAPI key | `Dependencies/.env` (`SERPAPI_API_KEY`) | Generate a new key in the SerpAPI dashboard, replace the value, restart the app/job. |
| Google OIDC | `.streamlit/secrets.toml` | Rotate the client secret in Google Cloud Console, update `secrets.toml`, restart Streamlit. |

None of these files are committed; `.gitignore` covers them. After rotating,
no code changes are needed - settings are re-read at startup.

---

## CI gates and the multi-branch workflow

The "Quality and security" workflow runs the same gates you can run locally:

```bash
python -m pre_commit validate-config .pre-commit-config.yaml
python -m pytest -q --cov=app --cov=backend --cov=screeners --cov=ui --cov-fail-under=90
python -m compileall -q app.py backend screeners ui tests
python -m ruff check app.py backend screeners ui Dependencies tests
python -m mypy
python -m bandit -r app.py backend screeners ui Dependencies -q
python -m pip_audit -r constraints.txt --ignore-vuln CVE-2026-137940
docker build --tag streamlit-scanner-app:ci .
docker compose config
docker compose up --build --wait --wait-timeout 180
docker compose down --volumes --remove-orphans
```

These gates were ratcheted up over several PRs (QUAL-001/002/003, REF-001).
A consequence worth understanding when several branches are in flight at once:
**a branch forked before a gate landed can pass its own CI and still fail
after merging main**, because the new gate now checks code the gate had never
seen. That is the gate working, not a regression in the gate. The routine
that avoids surprise failures:

1. Merge (or rebase onto) current `main` before finishing a branch.
2. Run the block above locally - it is identical to CI.
3. Note that the pytest run includes `tests/test_supply_chain_policy.py`,
   which asserts the CI workflow's exact commands and the pin list in
   `constraints.txt`. If you deliberately change a CI command or add a dev
   dependency, update that policy test (and `constraints.txt`) in the same
   commit - that is the test doing its job of making such changes explicit.

The workflow runs every gate on Python 3.13, 3.14 and 3.15. 3.15 is the
deployment target (the Dockerfile base image), and 3.13 is the oldest supported
interpreter, which Ruff and mypy target. `tests/test_supply_chain_policy.py`
fails if the deployed version leaves the matrix or the static-check targets stop
matching its oldest leg.

### Dependency updates (Dependabot)

`.github/dependabot.yml` checks every Monday morning (IST) and opens pull
requests; it never merges anything. Each PR runs the full workflow above.

| Source | Ecosystem | PRs |
|---|---|---|
| `constraints.txt` pins | `pip` | one grouped minor/patch PR, separate PRs for majors and for `ruff` (3-day cooldown on new releases) |
| workflow actions | `github-actions` | one grouped minor/patch PR, separate majors |
| `.pre-commit-config.yaml` hooks | `pre-commit` | one grouped minor/patch PR, separate majors; the ruff hook is skipped |
| `Dockerfile` base image | `docker` | one PR per newer image |
| `docker-compose.yml` images | `docker-compose` | one PR per newer image |

Merge notes:

- **`ruff` PRs fail CI on purpose.** `ruff==` in `constraints.txt` and the
  ruff-pre-commit hook `rev` must match (QUAL-008), and Dependabot bumps them
  in different ecosystems. Push the matching `rev` bump to the ruff PR, then merge.
- **A newer Python base image changes the deployment target.** Its PR fails the
  policy test until the new version is added to the CI matrix. Decide
  deliberately whether to drop the oldest leg, and if you do, move Ruff's
  `target-version` and mypy's `python_version` up with it.
- **A Postgres major bump needs a data migration.** `pg_dump`, recreate the
  `postgres-data` volume, then restore (see "Backing up scan history") before
  merging.
- Security updates for known-vulnerable versions are a separate repository
  setting (enabled) and still arrive as individual PRs.
