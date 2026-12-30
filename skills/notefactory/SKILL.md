---
name: notefactory
description: Use the installed NoteFactory plugin to turn Sipher's normalized 8-key JSON into structured Korean knowledge notes (single note via note_pipe.py or batch via note_batch.py) with source-preservation checks and companion .run.json records.
---

# NoteFactory Runtime (Claude Code · Codex · Antigravity Shared Plugin)

## Resolving the Plugin Root

This file lives at `<plugin-root>/skills/notefactory/SKILL.md`.
The executable NoteFactory package (`VERSION`, `note_pipe.py`, `note_batch.py`, `note_quota.py`, `note_run_record.py`, `prompts/`) is **`<plugin-root>`** — two directories above this `SKILL.md` file (not a nested `repo/` subdirectory).

Before reporting the installed release, read `<plugin-root>/VERSION`.
Execute the installed plugin copy rather than any separate local development worktree unless the user explicitly asks for NoteFactory development work.

If a dedicated virtualenv exists at `<plugin-root>/.venv` (created by `scripts/setup.ps1` or `scripts/setup.sh`, matching Sipher's in-plugin `.venv` layout), prefer:
- Windows PowerShell: `<plugin-root>\.venv\Scripts\python.exe`
- POSIX / Bash: `<plugin-root>/.venv/bin/python`

```powershell
# Windows PowerShell (prefer an absolute --out path outside <plugin-root>)
Set-Location "<plugin-root>"
.venv\Scripts\python.exe note_pipe.py source.json --out "$HOME\notes_out"
```

```bash
# POSIX / Bash (prefer an absolute --out path outside <plugin-root>)
cd "<plugin-root>"
.venv/bin/python note_pipe.py source.json --out "$HOME/notes_out"
```

> Using a relative `--out notes_out` inside a versioned `<version>/` plugin cache risks losing generated notes and `recollect.jsonl` when the plugin updates; always prefer an absolute output directory outside `<plugin-root>`.

## Commands and Output Locations

1. **Single note (`note_pipe.py`)**
   - Input: Sipher normalized 8-key JSON file path, or `-` for `stdin`.
   - Output target (mutually exclusive, required):
     - `--out <dir>`: writes `<note>.md` and companion `<note>.run.json` sidecar inside `<dir>`.
     - `--vault`: explicit opt-in targeting the configured vault inbox (requires `--name`, never overwrites). Its run record is written outside the vault under the user runs directory (`NOTEFACTORY_RUNS_DIR`, or `$NOTEFACTORY_HOME/runs` when `NOTEFACTORY_HOME` is explicitly set, else OS local state `NoteFactory/runs`).
   - Recollect queue: inputs flagged `challenge` or `failed` by Sipher are appended to `recollect.jsonl` (default `--out/recollect.jsonl`, or user runs directory in `--vault` mode; override with `--recollect-list <path>`) without calling a model.
   - Common flags: `--name`, `--profile default|light`, `--source-kind transcript|text_post`, `--provider` + `--model`, `--no-writer-fallback`, `--critic-provider` + `--critic-model`, `--no-critic-fallback`, `--allow-paid-fallback`, `--no-premium-arbiter`, `--ai-supplement`, `--approve-standard-fallback`, `--non-interactive`, `--recollect-list`, `--rework-note`, `--rework-strategy`, `--prefer-subscription`, `--subscription-estimate-only`.

2. **Batch runner (`note_batch.py`)**
   - Input (mutually exclusive, required): `--urls <file>` or `--queue <jsonl>`.
   - Output target (mutually exclusive, required): `--out <dir>` or `--vault` (without `--commit-vault`, only runs dry-run preview).
   - Common flags: `--profile default|light`, `--fetch-cmd`, `--retry`, `--dry-run`, `--commit-vault`, `--max-vault-writes`, `--allow-unverified-vault`, `--batch-out-log-dir`, `--providers "provider:model,..."`, `--mode`, `--prefer-subscription`, `--rework-note`, `--rework-strategy`, plus subscription approval flags (`--subscription-max-notes` is required on subscription batches).
   - Batch logs: writes `manifest.jsonl`, `summary.json`, and `recollect.jsonl` (when needed) inside the batch output directory.

## Generation Modes and Policy

| Mode (`--mode`) | Route & Policy | Cost / Limits |
|---|---|---|
| `high_quality` (default) | Free pool **`Helium 20 → Hydrogen 20`** automatic continuation (40 notes/day total, Pacific-time midnight reset), **single-pass write** (one write per note; multi-round rewrite/recheck off by default). Default critic chain: **`gemini-3.8-flash` → `gemini-3.7-flash` → `gemini-3.6-flash`** (local cap 20/day each; if the provider shares a free RPD bucket, an early HTTP 429 may advance or exhaust lower slots; free `Helium`/`Hydrogen` blocked from critic). Critic split audit uses up to **`4슬라이스`** balanced slices on long notes (`long_note_4slice`). | Free 40-note pool consumed first even if a single `HIGH_QUALITY_WRITER_ROUTE` or `agy:` route is configured. Pre-deducted before each call. |
| `standard` | Free fallback pool (`WRITER_CANDIDATES` / `CRITIC_CANDIDATES`, **`Flash 3.8 이하`** including 3.8). | Low-quality warning and explicit user approval required after the free 40-note pool is exhausted (`--approve-standard-fallback`; `--non-interactive` stops with exit code `4`). Approved fallback notes include a `[저품질]` warning line and `low_quality_warning: true` in `.run.json`. |
| `subscription` | **Currently only Antigravity (`agy`, default `gemini-helium` writer + `gemini-4-hydrogen-high` critic, Hydrogen/Helium with effort suffix `-low`, `-medium`, `-high`, `-xhigh`) is open.** `Claude`, `Codex`, and `Grok` remain locked and fail with exit code `1` before calling any model. | Requires usage lookup and approval flags (`--subscription-approval-text`, `--subscription-approved-at`, optional `--subscription-approved-vendor`/`--subscription-approved-model`, and `--subscription-max-notes` for batches). |

Key behavioral rules:
- **Non-quota runtime failover (default free `high_quality`)**: on a non-quota runtime failure (e.g., HTTP 5xx or timeout) on `Helium`, only that note automatically switches to `Hydrogen` (without marking `Helium` as daily-exhausted) and records `writer_pool_switched`, `writer_pool_switch_reason`, and `writer_pool_attempts` in `<note>.run.json`. Config, auth, input, rate-limit, and model-mismatch errors fail closed immediately without switching.
- **Direct subscription jump (`--prefer-subscription`)**: bypasses remaining free 40-note quota to use approved `agy` subscription quality immediately (existing approval guards still apply).
- **Rework existing note (`--rework-note <note.md> --rework-strategy <strategy>`)**: rewrites (`b3`) or audits only (`report_only`) an existing free note. `b2` (simultaneous critic+repair) is excluded and rejected in every mode; `b1` is not implemented.
- **Default critic chain & repair strategy slot**: when `HIGH_QUALITY_CRITIC_ROUTES` / `NOTEFACTORY_CRITIC_MODEL_SLOT` are unset, critic defaults to **`gemini-3.8-flash` → `gemini-3.7-flash` → `gemini-3.6-flash`** (local cap 20/day each; if the provider shares a free RPD bucket, an early HTTP 429 may advance or exhaust lower slots). **Free `Helium`/`Hydrogen` daily quota is writer-only and blocked from critic slots.** When every critic slot fails (503/timeout/quota), the **note is preserved** with `"verified": false` and `critic_status: "exhausted_no_fallback"` + `critic_exhausted_reason` in `.run.json`. `NOTEFACTORY_REPAIR_STRATEGY` defaults to unset (`미지정`).
- **Flash-Lite cap rule**: `Flash-Lite` critic slots ignore any `cap=20` default or `HIGH_QUALITY_CRITIC_DAILY_CAPS=20` setting and stop on HTTP `429` instead.
- **Honest `agy` model label**: `agy` receipts do not report the backend-executed model, so always present the model as **`「요청한 모델」`** in logs and summaries.
- **Estimate-only preview (`--subscription-estimate-only`)**: single-note `note_pipe.py` only — prints expected usage and remaining quota with 0 model calls and no quota deduction (exit code `0`). Passing it to `note_batch.py` exits with code `2`.
- **Dispatcher**: API routes use Node.js and the `second-opinion` dispatcher (auto-discovered or set via process env `SECOND_OPINION_DISPATCH`).

## Persistent User Data (`NOTEFACTORY_HOME`) and Migration

Claude Code and Codex install plugins into versioned `<version>/` cache directories, so data stored inside `<plugin-root>` is lost across updates.

- **`NOTEFACTORY_HOME`** (default: **`~/.notefactory`**): persistent data directory outside `<plugin-root>`.
- **Initial setup config**: `scripts/setup.ps1` / `scripts/setup.sh` create `$NOTEFACTORY_HOME/.env.local` from `.env.example` when neither `.env.local` exists (never inside `<plugin-root>`), preserve an existing `$NOTEFACTORY_HOME/.env.local`, and keep any legacy `<plugin-root>/.env.local` while printing `migrate_to_home.py` guidance. If both files exist, the legacy `<plugin-root>/.env.local` currently takes precedence; compare both files manually, move any needed keys into `$NOTEFACTORY_HOME/.env.local`, and remove the legacy file to switch over.
- **`.env.local` resolution order**: explicit override → `<plugin-root>/.env.local` (if present, keeps legacy checkouts compatible) → `$NOTEFACTORY_HOME/.env.local`.
- **Quota state & runs directory**:
  - `quota_state.json`: `NOTEFACTORY_QUOTA_STATE_PATH` → `$NOTEFACTORY_HOME/quota_state.json` (when `NOTEFACTORY_HOME` is explicitly set) → OS local state default (`NoteFactory/quota_state.json` or `$XDG_STATE_HOME/notefactory/quota_state.json`).
  - `runs/` (vault run records): `NOTEFACTORY_RUNS_DIR` → `$NOTEFACTORY_HOME/runs` (when `NOTEFACTORY_HOME` is explicitly set) → OS local state default.
- **Migrating legacy clones (`scripts/migrate_to_home.py`)**:
  - Defaults to **`--dry-run`** (0 writes). Pass `--execute` to copy `.env.local` (and any legacy `quota_state.json`, `recollect.jsonl`, `runs/` inside the old checkout, skipping duplicates already present in OS defaults) into `$NOTEFACTORY_HOME` without deleting or modifying the source.
  - Never overwrites existing destination files unless `--force` is passed. Reports only paths, byte sizes, and SHA-256 verification (`sha256_match=True`) — never prints secret values.

```bash
python scripts/migrate_to_home.py --source "<old-notefactory-checkout>"
python scripts/migrate_to_home.py --source "<old-notefactory-checkout>" --execute
```

## Exit Codes

| Exit code | `note_pipe.py` meaning |
|---|---|
| `0` | Note saved (check `"verified"` in `<note>.run.json`), or `--subscription-estimate-only` preview printed |
| `1` | Processing failure, missing/invalid/blocked high-quality route, missing `agy` approval, usage-lookup failure, input too large, `b2` strategy rejection, or locked subscription vendor |
| `2` | Invalid command-line arguments |
| `3` | No source to synthesize (e.g. `transcript_label=no_speech` without authored text) |
| `4` | Free high-quality daily quota reached and switching to `standard` was not approved |
| `5` | Sipher marked input `challenge`/`failed` (appended to `recollect.jsonl`; re-collect before retrying) |

`note_batch.py` exits with `0` (all verified, no hard failures), `1` (unverified notes present, locked subscription vendor, or startup block/missing approval), or `2` (hard failure item present or invalid CLI arguments).

## Installed Plugin Boundary

- Do not edit files inside `<plugin-root>` to patch or customize NoteFactory; make code changes only in a dedicated development checkout when explicitly requested.
- Never print, log, or commit API keys from `.env.local`.
- Update the plugin only when the user asks, using the host agent's native plugin update flow (`claude plugin`, `codex plugin`, or `git -C <plugin-root> pull --ff-only`), re-run `scripts/setup.ps1` (Windows) or `scripts/setup.sh` (POSIX) inside the updated `<plugin-root>` so `<plugin-root>/.venv` matches the new version cache (existing `$NOTEFACTORY_HOME/.env.local` is preserved), then verify `<plugin-root>/VERSION` and `note_pipe.py --help`.
