<!-- Language: English · [한국어](README.ko.md) -->

# NoteFactory

> **Current public release: v0.1.8** (see [CHANGELOG.md](CHANGELOG.md))

Turn Sipher's normalized JSON into a usable Korean knowledge note.

```text
URL or file ── Sipher ──> normalized JSON ── NoteFactory ──> Markdown note
```

Sipher collects and labels what it could recover. NoteFactory turns that material into a structured note, keeps copyable material intact, and records whether its source-preservation checks passed in a companion `<note>.run.json` file.

By default, NoteFactory uses free API routes. An optional high-quality mode uses API routes you configure or approved Antigravity (`agy`) Hydrogen/Helium subscription routes. For full technical details on `high_quality` `agy` rules, limits, and run-record fields, see [docs/high-quality-agy.md](docs/high-quality-agy.md).

## What it does

- Reads Sipher's normalized 8-key JSON from a file or standard input.
- Runs a writer → gate → critic → conditional repair pipeline for `body_text`, `author_thread`, and captionless multi-slide authored `ocr_text` card-news inputs, while separating quoted posts and excluding third-party comment OCR.
- Splits long video transcripts (over 12,000 characters) by chunk in `standard` mode and regroups them by topic, keeping critic notes as diagnostics instead of running same-model repair.
- Preserves URLs with nearby explanations, numbered source lists (including numbered items after bullet markers), and copyable prompts, templates, or code blocks.
- Sets aside inputs that Sipher marked `challenge` or `failed` in `recollect.jsonl` without making a model call.
- Keeps the Markdown note free of metadata comments and writes provenance, routes, token reports, and `verified` status to `<note>.run.json` (or outside the vault when `--vault` is used).
- Supports `standard` (default) and `high_quality` modes; `subscription` mode stays blocked in this version.
- Never writes to an Obsidian/SecondBrain vault unless `--vault` is explicitly passed.

## What it does not do

- It does not scrape URLs itself. Install and run [Sipher](https://github.com/stepbyjason-lab/sipher) first, or supply normalized JSON.
- It does not guarantee perfect prose or factual accuracy. `verified: true` means the deterministic source-preservation checks passed.
- Public starter settings include only free Gemini and optional OpenRouter free routes. Adding paid routes or approved subscription routes is your explicit choice.
- It does not run `--mode subscription` in this version; it stops with exit code 1 before calling any model.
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

### 1. Clone and install

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

The setup script creates `.venv`, installs dependencies, and copies `.env.example` to `.env.local` if missing.

### 2. Configure a free writer route

Add your Gemini API key to `.env.local`:

```dotenv
GEMINI_API_KEY=your_key_here
```

Default free route order (customize via comma-separated `WRITER_CANDIDATES` and `CRITIC_CANDIDATES` in `.env.local`):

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
# Windows
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux
.venv/bin/python note_pipe.py source.json --out notes_out
```

The command prints the saved note path. Check `"verified"` in the companion `<note>.run.json` file. When only non-blocking retry-tier findings remain after repair, NoteFactory saves the note with `"verified": false` and exits with code 0. Blocking failures stop with exit code 1.

Inputs with `transcript_label=no_speech` and no usable authored text exit with code 3 without calling a model. Inputs marked `challenge` or `failed` are appended to `recollect.jsonl` (`--recollect-list` changes the path) and exit with code 5.

| Exit code | Meaning (`note_pipe.py`) |
|---|---|
| 0 | Note saved (check `verified` in `.run.json`), or `--subscription-estimate-only` preview printed |
| 1 | Processing failure, missing/invalid/blocked high-quality route, missing approval, usage-lookup failure, input too large, or `--mode subscription` |
| 2 | Invalid command-line arguments |
| 3 | No source to synthesize |
| 4 | High-quality daily limit reached and switching to `standard` was not approved |
| 5 | Input must be collected again |

`note_batch.py` exits with `0` (no failures or unverified notes), `1` (unverified notes present, `--mode subscription`, or invalid/unapproved high-quality subscription settings at startup), or `2` (failed items or invalid CLI options). Check `summary.json` for `recollect_required`, `deferred_quota`, and `no_synthesis_source`.

## Generation modes

| Mode | Models | Cost | How it writes |
|---|---|---|---|
| `standard` (default) | Free lists in `WRITER_CANDIDATES` / `CRITIC_CANDIDATES` | Free routes unless you add others | Chunks long transcripts and falls back along the list |
| `high_quality` | One configured writer and ordered critic list (API or approved `agy` Hydrogen/Helium) | Depends on configured routes | Whole note in one pass, split review on long notes, at most one repair |
| `subscription` | None | None | Blocked in this version |

`high_quality` ignores `--provider`, `--model`, `--profile`, critic flags, and batch `--providers`, and never falls back to another writer model.

### High quality

Configure both routes in `.env.local` (empty by default):

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **Daily limit:** 20 writer requests per Pacific-time day, counted locally before each call (failed calls and repairs count too). At the limit, NoteFactory asks before switching to `standard` (`--approve-standard-fallback` approves in advance; `--non-interactive` exits with code 4). `note_batch.py` marks remaining items `deferred_quota` and stops.
- **Windows app limit note:** If the quota file is first created inside a Windows desktop app, counts may be tracked separately from a regular terminal. To share one counter, set the OS environment variable `NOTEFACTORY_QUOTA_STATE_PATH` outside `%LOCALAPPDATA%`.
- **Critic caps:** tried left to right. `cap=20` stops after 20 requests that day; `cap=429` stops when rate-limited. Omit `cap=` to default the first three slots to 20 and later slots to 429, or set `HIGH_QUALITY_CRITIC_DAILY_CAPS`.
- **No critic left:** the free pool does not step in; the note is saved with `"verified": false`.

### Using Antigravity subscription in high-quality mode

Inside `--mode high_quality`, you may use approved Antigravity (`agy`) **Hydrogen** or **Helium** models with an effort suffix (`-low`, `-medium`, `-high`, or `-xhigh`). All other subscription vendors and models stay blocked. Before calling the model, NoteFactory checks your remaining usage and prints a pre-run estimate to `stderr`.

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

`--mode subscription` is blocked in this version because its note quality has not met the maintainer's bar yet. Both `note_pipe.py` and `note_batch.py` (including `--dry-run`) print a notice and exit with code 1 with no model calls, usage checks, or notes. No option or environment variable unlocks it.

## Common commands

```bash
# Pin writer without fallback
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# Pin both writer and critic
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# Lightweight pipeline (synthesis + gates + conditional repair)
python note_pipe.py source.json --out notes_out --profile light

# Preview batch target names, source types, and duplicates without calling models
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out
```

Run `python note_pipe.py --help` for all options. `--vault` is tied to the maintainer's local Windows setup; public users should always pass `--out`.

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
| Missing API key or dispatcher not found | Add `GEMINI_API_KEY` to `.env.local`, install Node.js, and verify the second-opinion plugin (or set `SECOND_OPINION_DISPATCH` in the shell). |
| Missing approval options (`agy`) | Pass `--subscription-approval-text` and ISO-8601 `--subscription-approved-at`. For batch runs, also pass `--subscription-max-notes`. |
| Daily limit or max-notes limit reached | Wait for the Pacific-time midnight reset, pass `--approve-standard-fallback` to continue in `standard` mode, or raise `--subscription-max-notes` on a new approved batch. |
| Blocked vendor or model | Use an API provider, or use an approved `agy` Hydrogen/Helium slug ending in `-low`, `-medium`, `-high`, or `-xhigh`. Do not use `--mode subscription`. |
| Usage lookup failed | Sign in to Antigravity and make sure it is running or `agy` CLI usage is available, then retry. No quota is consumed when pre-run lookup fails. |
| Input too large for `agy` route | Shorten the input or run with an API route in `high_quality` or `standard` mode. See [docs/high-quality-agy.md](docs/high-quality-agy.md) for limits. |
| Exit code 3 or 5 | Code 3 means there was no usable speech or text to write from. Code 5 means Sipher flagged the fetch; collect the URL again before retrying. |
| Note saved with `"verified": false` | Open `<note>.run.json` to inspect remaining findings or exhausted critic slots before using the note. |

## Privacy and security

- Send only public content or material whose provider-data risk you accept.
- Keep API keys in `.env.local` (ignored by Git). Never paste keys into commands or issue reports.
- Review provider terms and quotas before sustained use, especially for non-free or subscription routes.
- Public releases exclude development handoffs, benchmark inputs, local agent configs, test fixtures, and cached outputs.

## License

MIT. See [LICENSE](LICENSE).
