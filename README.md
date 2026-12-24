<!-- Language: English · [한국어](README.ko.md) -->

# NoteFactory

> **Current public release: v0.1.6**

Turn Sipher's normalized JSON into a usable Korean knowledge note.

NoteFactory is the writing half of a two-stage local workflow:

```text
URL or file ── Sipher ──> normalized JSON ── NoteFactory ──> Markdown note
```

Sipher collects and labels what it could actually recover. NoteFactory turns that
material into a structured note, preserves material that must remain copyable, and
records whether its deterministic source-preservation gates passed.

It is designed for public content and free-tier model routes by default. An
optional high-quality mode, described under [Generation modes](#generation-modes), uses API
routes you set up yourself.

## What it does

- Reads Sipher's normalized 8-key JSON from a file or standard input.
- By default, generates a Korean knowledge note through a writer → gate → critic →
  conditional repair pipeline, accepting `body_text`, `author_thread`, and captionless multi-slide
  authored `ocr_text` card-news inputs while separating quoted posts (`quoted[]`) and
  excluding third-party comment OCR.
- In the default mode, writes long video transcripts (over 12,000 characters) chunk by
  chunk and regroups the result by topic. On that transcript path, critic findings are kept as diagnostics
  instead of triggering a same-model repair.
- Preserves source URLs with nearby explanations, numbered source sequences, and
  long prompts/templates/code that should remain copyable (closed code fences or blocks
  after an explicit `prompt:` label), verifying full literal-block equivalence across both
  cached rendering and fallback paths.
- Asks the writer to correct only transcription errors that the context settles and to
  leave transcribed numbers alone, and lists the reported corrections in the run record.
- Sets aside input that Sipher marked `challenge` or `failed` in a recollection list
  instead of writing a note from it.
- Stores provenance in an external run record (`<note>.run.json` next to `--out` notes,
  or `%LOCALAPPDATA%/NoteFactory/runs/` on Windows / `~/.local/state/notefactory/runs/`
  on POSIX when targeting an Obsidian vault) while keeping the Markdown note free of
  metadata comments: source, requested/observed writer and critic model routes,
  passes run, token report, block densities, diagnostics, and `verified` state.
- Uses a free writer priority chain by default and records fallback honestly.
- Offers two generation modes, `standard` (default) and `high_quality`. A third,
  `subscription`, is blocked in this version.
- Never writes to an Obsidian/SecondBrain vault unless `--vault` is explicitly used.

## What it does not do

- It does not scrape URLs itself. Install and run [Sipher](https://github.com/stepbyjason-lab/sipher)
  first, or provide an already normalized JSON file.
- It does not turn a hard-contract pass into a guarantee of perfect prose or factual
  interpretation. `verified: True` means the configured deterministic pipeline
  completed and its source-preservation gates passed.
- The public starter configuration contains only free Gemini and optional OpenRouter
  free routes. If you manually add a provider whose account bills, that is your
  explicit configuration and can incur charges.
- `--allow-paid-fallback` is a developer-only local CLI-subscription integration,
  not a portable API-key fallback. It requires the matching local provider tooling
  in addition to Node.js, which is also required for the public default API routes.
- It does not run subscription mode in this version. `--mode subscription` stops with a
  notice and exit code 1 before any model call.
- It does not bypass provider quotas or automate multiple-account rotation.

## Quick start

### 0. Prepare Node.js and the dispatcher

The dispatcher is part of the public [second-opinion plugin](https://github.com/stepbyjason-lab/second-opinion) (MIT).
Install it in Claude Code with `/plugin marketplace add stepbyjason-lab/second-opinion`
and `/plugin install second-opinion@second-opinion`, or clone it with
`git clone https://github.com/stepbyjason-lab/second-opinion`.
In the repository, the dispatcher is `plugins/second-opinion/scripts/dispatch.mjs`;
after a plugin install, it is `~/.claude/plugins/cache/second-opinion/second-opinion/<version>/scripts/dispatch.mjs`.

Install Node.js. NoteFactory finds the dispatcher on its own, in this order:

1. the process environment variable `SECOND_OPINION_DISPATCH`, if set;
2. the highest installed version under `$CODEX_HOME/plugins/cache/second-opinion/second-opinion/`
   (`~/.codex/...` when `CODEX_HOME` is unset);
3. the highest installed version under `~/.claude/plugins/cache/second-opinion/second-opinion/`;
4. the Claude Code marketplace copy of the plugin.

With a plugin install you need nothing else. If you use a cloned repository instead,
point `SECOND_OPINION_DISPATCH` at it in the shell used to run NoteFactory
(a process environment variable, not a `.env.local` value):

```powershell
# Windows PowerShell
$env:SECOND_OPINION_DISPATCH = "/path/to/second-opinion/scripts/dispatch.mjs"
```

```bash
# macOS / Linux
export SECOND_OPINION_DISPATCH="/path/to/second-opinion/scripts/dispatch.mjs"
```

If none of these exist, every API call stops with "second-opinion 디스패처를 찾을 수 없다"
and the location it searched.

### 1. Clone and install

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

The setup script creates `.venv`, installs the small runtime dependency set, and
copies `.env.example` to `.env.local` when no local configuration exists.

### 2. Configure a free writer route

Add a Gemini API key to `.env.local`:

```dotenv
GEMINI_API_KEY=your_key_here
```

The default free configuration is:

```text
Writer
1. gemini/gemini-3.5-flash-lite
2. gemini/gemini-3.1-flash-lite
3. openrouter/google/gemma-4-31b-it:free   # only when configured

Critic
1. gemini/gemma-4-31b-it
2. gemini/gemini-3.1-flash-lite
3. gemini/gemini-3.5-flash-lite
```

You can reorder `WRITER_CANDIDATES` and `CRITIC_CANDIDATES` in `.env.local`.
They are comma-separated `provider:model` lists, so no source-code edit is needed
to change priority.

All API routes, including the default Gemini route and OpenRouter, use the
second-opinion dispatcher and require Node.js and a dispatcher that step 0 can
find. NVIDIA NIM calls also use this
path; provide `NVIDIA_NIM_API_KEY` to use a NIM route.

### 3. Collect a source with Sipher

```bash
# Run this in the Sipher checkout.
python -m core fetch "https://www.threads.net/@someone/post/POST_ID" --json --out source.json
```

Use Sipher's current public documentation for platform-specific options such as OCR,
transcription, Threads continuation collection, or authenticated sources.

NoteFactory handles Sipher v0.1.8 output, including `transcript_label` values `no_audio`, `not_requested`, `no_speech`,
and `skipped_ambient_audio`, and `ocr_label=not_requested`.

### 4. Generate a note

```bash
# Windows
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux
.venv/bin/python note_pipe.py source.json --out notes_out
```

`note_pipe.py` prints the saved path. The note file contains only Markdown note content;
its companion `<note>.run.json` run record stores `"verified": true` only when the final
production gates pass (vault targets store their run records outside the vault under
`%LOCALAPPDATA%/NoteFactory/runs/`). When all repair attempts finish with only non-blocking
retry-tier findings remaining, the note is saved with `"verified": false` in its run
record and `note_pipe.py` exits with code 0 so you can inspect the output and remaining
findings instead of losing evidence. Blocking failures (schema errors, provider failures,
suspected truncation, size-inflation stops, or blocking gate findings) exit with code 1 and
record `"verified": false` alongside `blocking_failure` when a note file was written.

If a Sipher result has `transcript_label=no_speech` and `transcript` along with all usable authored `text_post` inputs (`body_text`, `author_thread`, and authored `ocr_text`) are empty or whitespace-only, `note_pipe.py` exits with code 3
(no source to synthesize), without a note or any model call. This is not a failure; rerunning the same input gives the same result.
Other processing failures still exit with code 1. `note_batch` counts these no-source items separately as `no_synthesis_source`.

If Sipher reported `challenge` or `failed` in `meta.verdict` or `meta.content_label`, the
collected text is not reliable enough to write from. `note_pipe.py` adds the item to
`recollect.jsonl` in the `--out` directory (`--recollect-list` changes the path), makes no
model call, and exits with code 5. Collect the source again before retrying.

| Exit code | Meaning |
|---|---|
| 0 | Note saved (check `verified` in the run record) |
| 1 | Processing failure, an invalid or missing high-quality route, or `--mode subscription` (blocked in this version) |
| 2 | Invalid command-line arguments |
| 3 | No source to synthesize |
| 4 | High-quality daily limit reached and switching to `standard` was not approved |
| 5 | Input must be collected again |

`note_batch.py` has its own exit codes: 0 when no item failed or stayed unverified, 1 when
some notes are unverified, 2 when any item failed or the batch settings are invalid. `recollect_required` and
`deferred_quota` items do not change the exit code, so check `summary.json`. A batch
started with `--mode subscription` also exits with 1, even with `--dry-run`, but before it
reads the queue and without writing `summary.json`.

## Generation modes

| Mode | Models | Cost | How it writes |
|---|---|---|---|
| `standard` (default) | Free chain in `WRITER_CANDIDATES` / `CRITIC_CANDIDATES` | Free routes only, unless you add others | Chunks long transcripts and falls back through the chain |
| `high_quality` | One writer and an ordered critic list you configure | Depends on the routes you configure | Whole note in one pass, at most one repair |
| `subscription` | None | None | Blocked in this version |

`high_quality` uses only its own routes. It ignores `--provider`, `--model`, `--profile`,
the critic options, and the batch `--providers` list, and it does not fall back to other
writer models.

### High quality

Set the routes in `.env.local`. No route is configured by default, and the mode stops with
an error until both values are present.

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **API routes only:** use an API provider such as `gemini`, `openrouter`, or `nvidia_nim`.
  A subscription vendor (`agy`, `codex`, `claude`, `grok`) in either value is refused before
  any model call and without using the daily limit: `note_pipe.py` prints an error and exits
  with code 1. In a batch each item fails that way, so `note_batch.py` exits with code 2.
- **Writer limit:** 20 requests per day, reset at midnight Pacific time. The count is kept
  on your computer and goes up before each call, so failed calls and repairs also use it.
- **At the limit:** NoteFactory asks whether to continue in `standard` mode.
  `--approve-standard-fallback` answers yes in advance. With `--non-interactive`, or when no
  terminal is attached, it exits with code 4 instead. `note_batch.py` never switches: it
  marks the remaining items `deferred_quota` and stops.
- **Critic list:** tried from left to right. `cap=20` stops using a route after 20 requests
  that day; `cap=429` uses it until the provider reports a rate limit. Without a `cap`, the
  first three routes default to 20 and later ones to 429. You can also list the caps in
  `HIGH_QUALITY_CRITIC_DAILY_CAPS` (for example `20,20,429`).
- **No critic left:** the free pool does not step in. The note is saved with
  `"verified": false`.

### Subscription

Subscription mode is blocked in this version because its note quality has not met the
maintainer's bar yet. `--mode subscription` prints a notice and exits with code 1 in both
`note_pipe.py` and `note_batch.py`. It makes no model call, does not check your quota, and
writes no note. The `--subscription-*` options are still accepted but have no effect, and no
option or environment variable turns the mode on.

## Common commands

```bash
# Explicit writer model, without writer fallback. Useful for a controlled test.
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# Also pin the critic. If the requested critic fails, no other critic model is called.
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# Lightweight pipeline: synthesis + deterministic gates + conditional repair.
python note_pipe.py source.json --out notes_out --profile light

# Preview staging target filenames, source_kind routing, and queue duplicates without fetching,
# calling models, or writing to the vault (writes dry_run_manifest.jsonl and dry_run_summary.json under --out).
# Use --vault --batch-out-log-dir <dir> to preview vault naming rules and vault name collisions.
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out

```

Run `python note_pipe.py --help` for the complete CLI contract.

`--vault` is an internal development integration: its destination is
currently tied to the maintainer's local Windows layout and is not portable. Public
users should always choose an explicit `--out` directory.

## Source preservation rules

Some source material must remain available to the reader instead of being summarized
away. NoteFactory treats these as explicit preservation contracts where a benchmark
or a configured fixture requires them:

- URLs remain as URLs and need nearby explanations.
- Numbered source sequences keep their number and order.
- Long prompts, templates, and code can be preserved as copyable material while the
  surrounding explanation is rewritten as a note.
- Buttons, menus, and tabs copied from a screenshot are not source material. A section that
  only repeats them is reported and sent to repair.

The project separates this deterministic preservation layer from semantic evaluation.
A natural paraphrase should not fail merely because it uses different words, while an
actually missing URL, number, or required source artifact must still fail loudly.

## Reliability and limits

Free provider availability changes. A busy response, timeout, rate limit, malformed
structured critic response, and a bad final note are different failures and are
recorded separately. NoteFactory retries bounded transient failures and can use the
next configured free route; it does not claim that a provider quota is unlimited.

The current benchmark harness records hard preservation contracts, semantic advisory
signals, execution time, routes, and final artifacts. Its automatic qualification is
a screening signal for known routes, not a substitute for human review when promoting
an entirely new model to a production recommendation.

Transcript notes have known limitations: a qualifier can be dropped,
timestamps point to the vicinity of a statement, step-by-step lectures can lose
per-step detail, chunk-boundary content can repeat, and restated chunk notices or
real-format URLs not in the source are not removed. See `CHANGELOG.md`.

## Privacy and security

- Send only public content or material whose provider-data risk you accept.
- Keep keys in `.env.local`; it is ignored by Git.
- Do not paste keys into terminal commands, issue reports, or benchmark artifacts.
- Review provider terms and quotas before sustained use, especially if you add a
  provider outside the free public starter configuration.
- The public release intentionally excludes development handoffs, benchmark inputs,
  local agent configuration, test fixtures, and cached outputs.

## Development and benchmarking

The development repository contains additional internal evidence and benchmark tools.
The public archive intentionally omits those materials. If you are evaluating a new
model, keep the input JSON, prompts, fixture, final note, route provenance, elapsed
time, and failure records together. Do not compare scores produced by different
harness inputs or configurations as though they were the same experiment.

## License

MIT. See [LICENSE](LICENSE).
