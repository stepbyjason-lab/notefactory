<!-- Language: English · [한국어](README.ko.md) -->

# NoteFactory

> **Current public release: v0.1.9** (see [CHANGELOG.md](CHANGELOG.md))

Turn Sipher's normalized JSON into a usable Korean knowledge note.

```text
URL or file ── Sipher ──> normalized JSON ── NoteFactory ──> Markdown note
```

Sipher collects and labels what it could recover. NoteFactory turns that material into a structured note, keeps copyable material intact, and records whether its source-preservation checks passed in a companion `<note>.run.json` file.

By default, NoteFactory runs in `high_quality` mode using the free `Helium 20 → Hydrogen 20` API pool first (40 notes/day), and also supports approved Antigravity (`agy`) Hydrogen/Helium subscription routes (via `--prefer-subscription`, after the free 40-note pool is exhausted, or in `HIGH_QUALITY_CRITIC_ROUTES`). For full technical details on `high_quality` `agy` rules, limits, and run-record fields, see [docs/high-quality-agy.md](docs/high-quality-agy.md).

## What it does

- Reads Sipher's normalized 8-key JSON from a file or standard input.
- Runs a writer → gate → critic → conditional repair pipeline for `body_text`, `author_thread`, and captionless multi-slide authored `ocr_text` card-news inputs, while separating quoted posts and excluding third-party comment OCR.
- Splits long video transcripts (over 12,000 characters) by chunk in `standard` mode and regroups them by topic, keeping critic notes as diagnostics instead of running same-model repair.
- Preserves URLs with nearby explanations, numbered source lists (including numbered items after bullet markers), and copyable prompts, templates, or code blocks.
- Sets aside inputs that Sipher marked `challenge` or `failed` in `recollect.jsonl` without making a model call.
- Keeps the Markdown note free of metadata comments and writes provenance, routes, token reports, and `verified` status to `<note>.run.json` (or outside the vault when `--vault` is used).
- Supports `high_quality` (default), `standard`, and `subscription` (currently only Antigravity `agy` is open; `Claude`, `Codex`, and `Grok` remain locked) modes.
- Never writes to an Obsidian/SecondBrain vault unless `--vault` is explicitly passed.

## What it does not do

- It does not scrape URLs itself. Install and run [Sipher](https://github.com/stepbyjason-lab/sipher) first, or supply normalized JSON.
- It does not guarantee perfect prose or factual accuracy. `verified: true` means the deterministic source-preservation checks passed.
- Public starter settings include only free Gemini and optional OpenRouter free routes. Adding paid routes or approved subscription routes is your explicit choice.
- Currently `--mode subscription` opens only Antigravity (`agy`); `Claude`, `Codex`, and `Grok` remain locked and stop with exit code 1 before calling any model.
- It does not bypass provider quotas or rotate multiple accounts.

## Quick start

### 0. Prepare Node.js and the dispatcher

All API routes require Node.js and the public [second-opinion plugin](https://github.com/stepbyjason-lab/second-opinion) (MIT).
Install it in Claude Code with `/plugin marketplace add stepbyjason-lab/second-opinion` and `/plugin install second-opinion@second-opinion`, or clone `https://github.com/stepbyjason-lab/second-opinion`.

NoteFactory looks for the dispatcher in this order:

1. process environment variable `SECOND_OPINION_DISPATCH`;
2. highest installed version under `$CODEX_HOME/plugins/cache/second-opinion/second-opinion/` (or `~/.codex/...`);
3. highest installed version under `~/.claude/plugins/cache/second-opinion/second-opinion/`;
4. the Claude Code marketplace copy.

If you cloned the repository instead of installing the plugin, set `SECOND_OPINION_DISPATCH` in the shell (not in `.env.local`):

```powershell
# Windows PowerShell
$env:SECOND_OPINION_DISPATCH = "/path/to/second-opinion/scripts/dispatch.mjs"
```

```bash
# macOS / Linux
export SECOND_OPINION_DISPATCH="/path/to/second-opinion/scripts/dispatch.mjs"
```

### 1. Install (3-vendor shared plugin or direct clone)

NoteFactory ships a single-repository plugin layout shared by Claude Code, Codex, and Antigravity with **zero auto-enabled hooks, MCP servers, or agents**.

#### Claude Code

```text
# Install
/plugin marketplace add stepbyjason-lab/notefactory
/plugin install notefactory@notefactory

# Update
/plugin marketplace update notefactory
/plugin update notefactory@notefactory
```

- **After updating**: re-run `scripts/setup.ps1` (Windows) or `scripts/setup.sh` (macOS/Linux) inside the new `<plugin-root>` cache directory to recreate `<plugin-root>/.venv` and install dependencies (matching Sipher's in-plugin `.venv` convention; existing `$NOTEFACTORY_HOME/.env.local` is preserved and never overwritten).
- **Verify**: confirm `notefactory` appears in `/skills`, `~/.claude/plugins/cache/notefactory/notefactory/<version>/VERSION` equals `0.1.9`, no `hooks/`·`hooks.json`·`.mcp.json`·`mcp_config.json`·`commands/`·`agents/` exist, `.claude-plugin/plugin.json` contains `"mcpServers": {}`, and one short free note runs from `<plugin-root>` (pass an absolute `--out` path outside `<plugin-root>` so plugin `<version>/` cache updates do not replace generated notes or `recollect.jsonl`).

#### Codex

```bash
# Install
codex plugin marketplace add stepbyjason-lab/notefactory
codex plugin add notefactory@notefactory

# Update
codex plugin marketplace upgrade notefactory
codex plugin add notefactory@notefactory
```

- **After updating**: re-run `scripts/setup.ps1` (Windows) or `scripts/setup.sh` (macOS/Linux) inside the new `<plugin-root>` cache directory to recreate `<plugin-root>/.venv` and install dependencies (existing `$NOTEFACTORY_HOME/.env.local` is preserved).
- **Verify**: check `codex plugin list --json`, `~/.codex/plugins/cache/notefactory/notefactory/<version>/skills/notefactory/SKILL.md`, and `VERSION` (`0.1.9`), restart Codex, confirm zero added hooks, and generate one short free note from `<plugin-root>` (pass an absolute `--out` path outside `<plugin-root>` so plugin `<version>/` cache updates do not replace generated notes or `recollect.jsonl`).

#### Antigravity

```bash
# Install
git clone https://github.com/stepbyjason-lab/notefactory.git ~/.gemini/config/plugins/notefactory

# Update
git -C ~/.gemini/config/plugins/notefactory pull --ff-only
```

*(Alternatively: `agy plugin install https://github.com/stepbyjason-lab/notefactory`)*

- **After updating**: re-run `scripts/setup.ps1` (Windows) or `scripts/setup.sh` (macOS/Linux) inside `~/.gemini/config/plugins/notefactory` (existing `.venv` is reused and dependencies are refreshed; existing `$NOTEFACTORY_HOME/.env.local` is preserved).
- **Verify**: confirm `notefactory` appears in Available skills, `~/.gemini/config/plugins/notefactory/VERSION` equals `0.1.9`, no root `hooks.json` exists, and generate one short free note from `<plugin-root>` (pass an absolute `--out` path outside `<plugin-root>` so plugin updates do not replace generated notes or `recollect.jsonl`).

#### Direct clone and Python environment

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

The setup script creates `<plugin-root>/.venv` (reused on re-runs, matching Sipher's layout) and installs dependencies. When neither the plugin folder nor `$NOTEFACTORY_HOME` (default `~/.notefactory`) has `.env.local`, setup creates `$NOTEFACTORY_HOME` and copies `.env.example` to **`$NOTEFACTORY_HOME/.env.local`** so your configuration survives plugin updates. An existing `$NOTEFACTORY_HOME/.env.local` is never overwritten; an existing legacy `<plugin-root>/.env.local` is kept untouched with `migrate_to_home.py` guidance. If both files exist at the same time, the legacy `<plugin-root>/.env.local` currently takes precedence, so compare both files manually, copy any needed keys into `$NOTEFACTORY_HOME/.env.local`, and remove the legacy file to switch over.

### 1-1. Persistent data (`NOTEFACTORY_HOME`) and legacy migration

Claude Code and Codex install each plugin update into a fresh `<version>/` cache directory, so files inside `<plugin-root>` do not survive updates.

- **Persistent home**: `NOTEFACTORY_HOME` (default: **`~/.notefactory`**).
- **`.env.local` lookup order**: explicit override → `<plugin-root>/.env.local` (keeps legacy checkouts compatible) → `$NOTEFACTORY_HOME/.env.local`.
- **Quota & runs isolation**: `NOTEFACTORY_QUOTA_STATE_PATH` / `NOTEFACTORY_RUNS_DIR` win first; when **`NOTEFACTORY_HOME` is explicitly set**, NoteFactory uses `$NOTEFACTORY_HOME/quota_state.json` and `$NOTEFACTORY_HOME/runs/` (otherwise keeps OS defaults under `%LOCALAPPDATA%\NoteFactory` or `$XDG_STATE_HOME/notefactory`).
- **Legacy migration (`scripts/migrate_to_home.py`)**:

```bash
# 1. Dry-run preview (default, 0 writes)
python scripts/migrate_to_home.py --source "<old-notefactory-checkout>"

# 2. Copy without deleting or modifying the source (verifies SHA-256, never prints secrets)
python scripts/migrate_to_home.py --source "<old-notefactory-checkout>" --execute
```

- Existing destination files are skipped unless `--force` is passed, and legacy `quota_state.json` / `runs/` are not duplicated when the OS default location already exists.
- Remove old skill checkouts **only after** plugin install, `sha256_match=True` verification, and a successful test note generation in each vendor plugin root.

### 2. Configure a free writer route

Add your Gemini API key to `$NOTEFACTORY_HOME/.env.local` (default `~/.notefactory/.env.local`, created by `scripts/setup.ps1` / `scripts/setup.sh`):

```dotenv
GEMINI_API_KEY=your_key_here
```

Default free fallback pool for `standard` mode (customize via comma-separated `WRITER_CANDIDATES` and `CRITIC_CANDIDATES` in `.env.local`):

```text
Writer: 1. gemini/gemini-3.5-flash-lite  2. gemini/gemini-3.1-flash-lite  3. openrouter/google/gemma-4-31b-it:free (optional)
Critic: 1. gemini/gemma-4-31b-it         2. gemini/gemini-3.1-flash-lite  3. gemini/gemini-3.5-flash-lite
```

For NVIDIA NIM routes, also add `NVIDIA_NIM_API_KEY`. Every API route uses Node.js and the second-opinion dispatcher.

### 3. Collect a source with Sipher

```bash
# Run in your Sipher checkout
python -m core fetch "https://www.threads.net/@someone/post/POST_ID" --json --out source.json
```

NoteFactory supports Sipher v0.1.8 labels including `transcript_label` (`no_audio`, `not_requested`, `no_speech`, `skipped_ambient_audio`) and `ocr_label=not_requested`.

### 4. Generate a note

```bash
# Windows (use an absolute path outside <plugin-root> when running from a plugin cache)
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux (use an absolute path outside <plugin-root> when running from a plugin cache)
.venv/bin/python note_pipe.py source.json --out notes_out
```

When running from a versioned plugin `<version>/` cache, prefer an absolute `--out` directory outside `<plugin-root>` (e.g., `"$HOME\notes_out"` on Windows or `"$HOME/notes_out"` on macOS/Linux) so plugin updates do not replace your notes or `recollect.jsonl`.

The command prints the saved note path. Check `"verified"` in the companion `<note>.run.json` file. When only non-blocking retry-tier findings remain after repair, NoteFactory saves the note with `"verified": false` and exits with code 0. Blocking failures stop with exit code 1.

Inputs with `transcript_label=no_speech` and no usable authored text exit with code 3 without calling a model. Inputs marked `challenge` or `failed` are appended to `recollect.jsonl` (`--recollect-list` changes the path) and exit with code 5.

| Exit code | Meaning (`note_pipe.py`) |
|---|---|
| 0 | Note saved (check `verified` in `.run.json`), or `--subscription-estimate-only` preview printed |
| 1 | Processing failure, missing/invalid/blocked high-quality route, missing approval, usage-lookup failure, input too large, `b2` strategy rejection, or locked subscription vendor |
| 2 | Invalid command-line arguments |
| 3 | No source to synthesize |
| 4 | High-quality daily limit reached and switching to `standard` was not approved |
| 5 | Input must be collected again |

`note_batch.py` exits with `0` (no failures or unverified notes), `1` (unverified notes present, `b2` strategy rejection, locked subscription vendor, or startup block/missing `agy` approval), or `2` (failed items or invalid CLI options). Check `summary.json` for `recollect_required`, `deferred_quota`, and `no_synthesis_source`.

## Generation modes

| Mode | Models | Cost | How it writes |
|---|---|---|---|
| `high_quality` (default) | Free `Helium 20 → Hydrogen 20` automatic continuation (40 notes/day total); default critic chain `3.8 Flash → 3.7 Flash → 3.6 Flash` (free `Helium`/`Hydrogen` blocked from critic); repair strategy slot defaults to unset (`미지정`, `b2` excluded) | Free 40-note pool first | Single-pass write (multi-round rewrite/recheck off by default) |
| `standard` | `Flash 3.8 or below` (including 3.8) low-quality fallback pool (`WRITER_CANDIDATES` / `CRITIC_CANDIDATES`) | Free routes | Switches after 40-note exhaustion + low-quality warning & approval (adds `[저품질]` warning to the note) |
| `subscription` | Currently only Antigravity (`agy`, default `Helium` writer + `Hydrogen` critic) is open; `Claude`, `Codex`, and `Grok` remain locked | Subscription quota | Continues after free 40-note exhaustion or via `--prefer-subscription` |

`high_quality` ignores `--provider`, `--model`, `--profile`, critic flags, and batch `--providers`, and never falls back to another writer model.

### High quality

The default mode (`high_quality`) drains the free `Helium 20 → Hydrogen 20` pool first even if `.env.local` is empty or sets a single `HIGH_QUALITY_WRITER_ROUTE` (including `agy:` routes; route syntax is still validated). When `HIGH_QUALITY_CRITIC_ROUTES` and `NOTEFACTORY_CRITIC_MODEL_SLOT` are unset, NoteFactory uses the default critic chain **`gemini-3.8-flash → gemini-3.7-flash → gemini-3.6-flash`** (local cap 20/day each; if the provider shares a free RPD bucket across these models, an early HTTP 429 may advance or exhaust lower slots); set them in `.env.local` only to override it:

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **Daily free limit:** 40 free notes per Pacific-time day (`Helium 20 → Hydrogen 20` automatic continuation), deducted right before each call. When `Helium` reaches 20, NoteFactory continues to `Hydrogen` automatically without prompting. After all 40 are used, NoteFactory continues with approved `agy` subscription (**`Helium` writer + `Hydrogen` critic**, `gemini-helium` → `gemini-4-hydrogen-high`) if approval options are supplied; otherwise it shows a **`Flash 3.8 or below` `[저품질]` warning**, switches to `standard` only after explicit approval, and attaches a `[저품질]` warning line to the generated note plus `low_quality_warning: true` in `.run.json` (`--approve-standard-fallback` approves in advance; `--non-interactive` exits with code 4). `note_batch.py` records remaining items as `deferred_quota` and stops.
- **Non-quota runtime failover:** On a non-quota runtime failure (e.g., HTTP 5xx or timeout) in the default free `high_quality` pool, only that note automatically switches from `Helium` to `Hydrogen` (without marking `Helium` as daily-exhausted) and records `writer_pool_switched`, `writer_pool_switch_reason`, and `writer_pool_attempts` in `<note>.run.json`. Config, auth, input, rate-limit, and model-mismatch errors fail closed immediately without switching.
- **Direct subscription jump / rework:** Even while free quota remains, `--prefer-subscription` jumps straight to an approved `agy` subscription note (existing approval guards still apply). To rework an existing free note, use `--rework-note <note.md>` with `--rework-strategy b3|report_only` (`b2` excluded, `b1` not implemented).
- **Default critic chain & repair slot:** When `HIGH_QUALITY_CRITIC_ROUTES` / `NOTEFACTORY_CRITIC_MODEL_SLOT` are unset, NoteFactory uses **`gemini-3.8-flash → gemini-3.7-flash → gemini-3.6-flash`** (falling back to the next lower version; local cap 20/day each, and if the provider shares a free RPD bucket, an early HTTP 429 may advance or exhaust lower slots). **Free `Helium`/`Hydrogen` daily quota is writer-only and blocked from critic slots.** `NOTEFACTORY_REPAIR_STRATEGY` defaults to unset (`미지정`), and `b2` (simultaneous critic+repair) is rejected in every mode due to poor quality.
- **Reasoning effort reporting:** `reasoning_effort_requested` is `"high"` for both free and subscription paths. Because the current `second-opinion` request schema v1 (free API) has no `reasoning_effort` field, free API runs honestly record `reasoning_effort_status="unsupported_by_transport"` (without sending unsupported fields that would cause HTTP 400), while `agy` `-high` slug routes record `"applied_via_model_slug"`.
- **Windows app limit note:** If the quota file is first created inside a Windows desktop app, counts may be tracked separately from a regular terminal. To share one counter, set the OS environment variable `NOTEFACTORY_QUOTA_STATE_PATH` outside `%LOCALAPPDATA%`.
- **Critic caps:** tried left to right. For non-Lite slots, `cap=20` stops after 20 requests that day and `cap=429` stops when rate-limited (omitting `cap=` defaults the first three non-Lite slots to 20 and later slots to 429, or set `HIGH_QUALITY_CRITIC_DAILY_CAPS`). **`Flash-Lite` slots ignore any `|cap=20` default or `HIGH_QUALITY_CRITIC_DAILY_CAPS=20` setting and stop on HTTP `429` instead.**
- **Honest model label:** `agy` receipts do not report the backend-executed model, so records and output label it as **`「요청한 모델」`**.
- **When critic fails or no critic is left:** the free `Flash-Lite`/`Gemma` pool does not step in; the **note is preserved** with `"verified": false` and the warning/reason (`critic_status: "exhausted_no_fallback"`, `critic_exhausted_reason`) recorded in `.run.json`.

### Using Antigravity subscription in high-quality mode

Inside `--mode high_quality`, you may use approved Antigravity (`agy`) **Hydrogen** or **Helium** models with an effort suffix (`-low`, `-medium`, `-high`, or `-xhigh`). All other subscription vendors and models stay blocked. Before calling the model, NoteFactory checks your remaining usage and prints a pre-run estimate to `stderr`.

Without `--prefer-subscription`, default `high_quality` does **not** use an `agy:` writer (`HIGH_QUALITY_WRITER_ROUTE=agy:...`) before the daily free 40-note pool (`Helium 20 → Hydrogen 20`) is exhausted (after exhaustion, with approval options supplied, it switches to subscription mode using `--subscription-vendor`/`--subscription-model`, default `agy`/`gemini-helium` writer + `gemini-4-hydrogen-high` critic). By contrast, `agy:` slots configured in `HIGH_QUALITY_CRITIC_ROUTES` still run in `high_quality` (and immediately require the approval options and usage check). To use an `agy` writer while free quota remains, pass `--prefer-subscription` (optionally with `--subscription-model`).

Add your routes to `.env.local`:

```dotenv
HIGH_QUALITY_WRITER_ROUTE=agy:gemini-4-hydrogen-high
HIGH_QUALITY_CRITIC_ROUTES=agy:gemini-4-hydrogen-high|cap=20,gemini:gemma-4-31b-it|cap=429
```

Before running, provide approval text and timestamp. Batch runs also require `--subscription-max-notes` (use `--subscription-approved-vendor` and `--subscription-approved-model` optionally to double-check a single model).

```bash
# 1. Single-note run
python note_pipe.py source.json --out notes_out --mode high_quality \
  --subscription-approval-text "Approved 1 note" \
  --subscription-approved-at "2026-12-26T10:00:00Z"

# 2. Batch run (--subscription-max-notes is required)
python note_batch.py --queue queue.jsonl --out notes_out --mode high_quality \
  --subscription-approval-text "Approved up to 3 notes" \
  --subscription-approved-at "2026-12-26T10:00:00Z" \
  --subscription-max-notes 3

# 3. Estimate-only preview (single-note only: 0 calls, no quota used)
python note_pipe.py source.json --out notes_out --mode high_quality \
  --subscription-estimate-only
```

- Run the estimate-only command first to see expected token use and remaining quota before approving.
- `--subscription-estimate-only` works only on `note_pipe.py`; passing it to `note_batch.py` exits with code 2.
- If a batch reaches `--subscription-max-notes`, remaining items stop without making more calls.
- Internal model allow/block lists, context guards, split thresholds, and run-record fields are documented in [docs/high-quality-agy.md](docs/high-quality-agy.md).

### Subscription

In `--mode subscription`, **currently only Antigravity (`agy`, default `Helium` writer + `Hydrogen` critic) is open**; `Claude`, `Codex`, and `Grok` remain locked and stop with exit code 1 before calling any model. Even while free 40-note quota remains, `--prefer-subscription` jumps directly to approved Antigravity (`agy`) subscription mode. Existing approval guards (`--subscription-approval-text`, `--subscription-approved-at`, and `--subscription-max-notes` for batches) remain mandatory.

## Common commands

```bash
# Pin writer without fallback (requires --mode standard; ignored in default high_quality)
python note_pipe.py source.json --out notes_out --mode standard --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# Pin both writer and critic (requires --mode standard)
python note_pipe.py source.json --out notes_out --mode standard --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# Lightweight pipeline (synthesis + gates + conditional repair; requires --mode standard)
python note_pipe.py source.json --out notes_out --mode standard --profile light

# Preview batch target names, source types, and duplicates without calling models
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out
```

Run `python note_pipe.py --help` for all options. Prefer `--out` for portable workflows; the optional `--vault` flag writes directly into a local Obsidian vault inbox once `NOTEFACTORY_VAULT_INBOX` (or `NOTEFACTORY_VAULT_ROOT`) is set in your environment or `$NOTEFACTORY_HOME/.env.local`.

## Source preservation rules

- Keep source URLs with nearby explanations.
- Keep numbered source sequences in order (including numbered items written after Markdown bullets such as `- 1.`, `* 2)`, or `+ 3.`).
- Keep long prompts, templates, and code copyable while rewriting surrounding prose.
- Screenshot buttons, menus, and tabs are not source material and are sent to repair when copied alone.

## Limits and long materials

- **Long audio and video materials:** On long audio materials, amounts, names, or hedging phrases such as "probably won't work" can be written differently due to transcription errors or compression. Always verify important numbers against the original timestamp.
- **Transcript limits:** Qualifiers can be dropped, timestamps point only near a statement, step-by-step lectures can lose per-step detail, and chunk boundaries can repeat.
- **Provider limits:** Free provider availability, timeouts, and quotas change over time. `verified: true` reflects source-preservation gates, not guaranteed semantic perfection.
- For technical limits specific to `high_quality` `agy` routes (size limits, provisional Helium estimates, and residual-claim checks), see [docs/high-quality-agy.md](docs/high-quality-agy.md).

## Troubleshooting

| Symptom | What to do |
|---|---|
| Missing API key or dispatcher not found | Add `GEMINI_API_KEY` to `$NOTEFACTORY_HOME/.env.local` (default `~/.notefactory/.env.local`), install Node.js, and verify the second-opinion plugin (or set `SECOND_OPINION_DISPATCH` in the shell). |
| Missing approval options (`agy`) | Pass `--subscription-approval-text` and ISO-8601 `--subscription-approved-at`. For batch runs, also pass `--subscription-max-notes`. |
| Daily limit or max-notes limit reached | Wait for the Pacific-time midnight reset, pass `--approve-standard-fallback` to continue in `standard` mode, or raise `--subscription-max-notes` on a new approved batch. |
| Blocked vendor or model | Use an API provider or an approved `agy` Hydrogen/Helium slug ending in `-low`, `-medium`, `-high`, or `-xhigh`. Currently only Antigravity (`agy`) is open in `--mode subscription`; `Claude`, `Codex`, and `Grok` remain locked with exit code 1. |
| Usage lookup failed | Sign in to Antigravity and make sure it is running or `agy` CLI usage is available, then retry. No quota is consumed when pre-run lookup fails. |
| Input too large for `agy` route | Shorten the input or run with an API route in `high_quality` or `standard` mode. See [docs/high-quality-agy.md](docs/high-quality-agy.md) for limits. |
| Exit code 3 or 5 | Code 3 means there was no usable speech or text to write from. Code 5 means Sipher flagged the fetch; collect the URL again before retrying. |
| Note saved with `"verified": false` | Open `<note>.run.json` to inspect remaining findings or exhausted critic slots before using the note. |

## Privacy and security

- Send only public content or material whose provider-data risk you accept.
- Keep API keys in `$NOTEFACTORY_HOME/.env.local` (default `~/.notefactory/.env.local`; legacy `<plugin-root>/.env.local` is ignored by Git). Never paste keys into commands or issue reports.
- Review provider terms and quotas before sustained use, especially for non-free or subscription routes.
- Public releases exclude development handoffs, benchmark inputs, local agent configs, test fixtures, and cached outputs.

## License

MIT. See [LICENSE](LICENSE).
