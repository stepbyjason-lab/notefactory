# Changelog

All notable public-release changes are documented here.

## [0.1.9] - 2026-12-30

### 새로 되는 것

- Claude Code·Codex·Antigravity 세 벤더에서 플러그인으로 설치해 쓸 수 있습니다.
- 설정(`.env.local`)·한도·실행 기록을 플러그인 폴더 밖(`NOTEFACTORY_HOME`, 기본 `~/.notefactory`)에 보관하고, 기존 데이터를 안전하게 복사하는 이관 도구(`scripts/migrate_to_home.py`)를 쓸 수 있습니다.
- `--ai-supplement`로 원문과 분리된 AI 보충 상자를 노트에 붙일 수 있습니다.
- `--rework-note`와 `--rework-strategy`로 이미 만든 노트를 다시 검수하거나 전체 1회 다시 쓸 수 있습니다.
- `--mode subscription` 또는 `--prefer-subscription`으로 Antigravity(`agy`) 구독을 사용할 수 있습니다(Claude·Codex·Grok 구독은 잠겨 있습니다).
- 검수 단계에서 이유·목적·대비 표현을 원문과 대조하고, 반드시 고쳐야 할 지적과 참고 지적을 구분해 남길 수 있습니다.
- 무료 기본 경로에서 Helium이 일시 오류로 실패하면 해당 편만 Hydrogen으로 자동 전환하고, 전환 여부를 실행 기록에 남깁니다.

### 바뀐 것

- 0.1.8과 달리 --vault를 쓰려면 NOTEFACTORY_VAULT_ROOT 또는 NOTEFACTORY_VAULT_INBOX를 직접 설정해야 합니다.
- 기본 실행 모드가 고품질 모드(`high_quality`)로 바뀌었고, 무료 Helium 20편·Hydrogen 20편(하루 40편)을 먼저 쓴 뒤 무료 한도가 다하면 하위 모델 전환 여부를 묻고 전환 시 노트 상단에 저품질 안내 줄을 붙입니다.
- 기본 검사 모델은 `gemini-3.8-flash` → `gemini-3.7-flash` → `gemini-3.6-flash` 순서로 넘어갑니다.
- 기본·구독·재수정 모두 한 편에 한 번 쓰기를 기본으로 합니다.
- 노트가 주제·키워드·서브키워드·설명의 계층 모양으로 만들어지며, 원문에서 빠진 사항은 노트 끝 `원문에서 다루지 않은 사항:` 한 줄로 모읍니다.
- 큰 원문 검수는 최대 4구간으로 나누어 확인하며, 원문에 있는 명령어·URL·수치·단계를 없다고 적은 거짓 누락 표시를 잡아냅니다.
- `scripts/setup.{sh,ps1}`가 플러그인 전용 가상환경을 만들고 기존 설정 파일을 그대로 보존합니다.
- `README.md`·`README.ko.md`·`.env.example`·`docs/high-quality-agy.md`에 세 벤더 설치 절차, 외부 데이터 보관, 기본 모드 구성을 반영했습니다.

### 고친 것

- 본문이 비어 있고 제목에 조회수·좋아요·댓글·공유 같은 지표와 작성자 표기가 붙은 긴 SNS 설명글이 들어 있을 때 지표와 꼬리를 떼어 본문으로 사용합니다.
- 긴 전사를 나눌 때 제목에서 옮긴 설명글이 첫 구간에만 들어가도록 고쳤습니다.
- 출처 줄 제목의 지표 머리말과 앞쪽 이모지를 정리하고, 지나치게 긴 설명글은 첫 문장만 쓰며, 같은 출처가 중복으로 붙지 않도록 고쳤습니다.
- 노트를 고치는 과정에서 원문 사실·숫자·단위가 사라지거나 문장이 반복되는 문제를 줄였습니다.
- `agy` 평문 JSON 응답 처리, 따옴표·이스케이프 처리, 시간 초과·대체 경로의 요청 제한(429) 처리, URL 비교 정규화를 고쳤습니다.
- `--vault`를 쓰지 않는 실행은 잘못된 볼트 설정이 있어도 경고 한 번만 남기고 정상적으로 끝납니다.

## [0.1.8] - 2026-12-26

### Fixed

- Fixed saving daily quota and run-record files across Windows drive or app-virtualization boundaries (for example, inside the Windows Claude desktop app where a cross-drive move error such as `WinError 17` can occur). When a normal atomic replace cannot cross boundaries, NoteFactory now falls back through a verified backup and restore path so write or verification errors do not corrupt existing records and failed saves still stop before calling a model.
- Stopped resetting the daily high-quality counter to zero when the quota file is unreadable, corrupted, missing required fields, or contains a future, invalid, or non-ASCII date. Such files now fail closed with an error instead of silently granting extra calls.
- Fixed the restore-failure error message so it reports a backup path only when the backup file still exists.

### Documentation

- Added guidance for Windows desktop apps: if the quota file is first created inside the app, counts may be tracked separately from a regular terminal. Set the OS environment variable `NOTEFACTORY_QUOTA_STATE_PATH` outside `%LOCALAPPDATA%` to share one counter.

## [0.1.7] - 2026-12-26

For technical rules, thresholds, run-record fields, and error codes, see [docs/high-quality-agy.md](docs/high-quality-agy.md).

### Added

- Selective Antigravity (`agy`) subscription support inside `--mode high_quality`: alongside API routes, you can configure approved Hydrogen and Helium models with an effort suffix while all other subscription vendors, aliases, and models remain blocked. `--mode subscription` stays blocked in this version.
- Approval, usage check, estimate preview, and safety-guard flow for `high_quality` `agy` runs: requires `--subscription-approval-text` and ISO-8601 `--subscription-approved-at` (optional `--subscription-approved-vendor` and `--subscription-approved-model` checks), checks live remaining usage before consuming quota or calling the model, prints pre-run estimates and post-run comparisons to `stderr`, adds single-note `--subscription-estimate-only` (0 calls, no quota used; unsupported in `note_batch.py`), requires `--subscription-max-notes` for `agy` batches (stopping remaining items with zero extra calls when reached), records approval and usage comparison in `.run.json`, and stops before calling when an assembled brief exceeds the CLI size or model context limit.
- Non-blocking suspicion classification alongside blocking residual findings after repair so uncertain candidates are surfaced for review instead of silently dropped or blocking every edit.
- Startup check in `note_batch.py` that catches blocked subscription vendors, aliases, or unapproved `agy` routes before calling any item.
- Expanded critic splitting for long notes (up to 4 slices) and lowered the 2-slice note-length threshold for large inputs.

### Changed

- Updated `.env.example` and CLI `--subscription-*` help text to explain that those options apply only to approved `agy` Hydrogen/Helium routes inside `--mode high_quality`, while `--mode subscription` remains blocked.
- Blocked the `antigravity` alias in high-quality configuration checks and moved batch startup validation for blocked routes and missing `agy` approval or max-notes options ahead of item execution (exiting with code 1 before any call).
- Avoided appending a duplicate `-medium` suffix to `agy` models that already include an effort suffix, and wrote dispatcher briefs with explicit LF line endings.
- Applied the size guard, critic-exhaustion check, and daily quota check before repair on `high_quality` `agy` writers, preserving the draft note when repair is skipped.
- Updated pre-run subscription estimates to model up to 4 critic slices on large inputs, 2 slices for smaller `agy` inputs, critic-only estimation when only critic slots use `agy`, and a conditional 1-time repair upper bound for `agy` writers. Helium provisionally reuses Hydrogen estimation coefficients until separately measured.
- Extended post-repair residual checking to cover non-transcription advisory findings sent to repair, improved separator/tag normalization, reduced false matches on short words across word boundaries, and separated source-absence disclaimers from unchanged claims.
- Tightened synthesis, critic, and repair prompts to discourage ungrounded tier/program/fee names and guessed English abbreviations or tickers, preserve preceding Q&A context plus subset and frequency qualifiers, avoid compressing separate statements into parentheticals or merging cause statements with numbers, avoid over-deleting accurate adjacent conditions during repair, and sync adopted numeric edits across sections.

### Fixed

- Recognized numbered list items written after Markdown bullet markers (`- 1.`, `* 2)`, `+ 3.`) so they are no longer falsely flagged as missing source numbers.
- Retried transient Windows file-lock conflicts when updating the local quota state file.
- Preserved the completed note when post-run `agy` usage lookup fails, recording the actual weekly usage drop as unmeasured.

### Known limitations

- `--mode subscription` remains blocked. In `--mode high_quality`, only approved `agy` Hydrogen/Helium routes with effort suffixes are allowed among subscription vendors.
- Rewritten claims ending with an out-of-parentheses absence disclaimer and derived single-word or body cooccurrence hits without local-clause overlap are kept as non-blocking suspicion flags rather than blocking verification.
- Long audio materials can still carry transcription or compression drift in amounts, names, or hedging expressions; verify important numbers against the original timestamp.
- High-quality `agy` runs use the CLI dispatcher only and stop with exit code 1 when the assembled brief exceeds the size or context limit.
- Pre-run estimates for `agy` Helium models provisionally reuse Hydrogen estimation coefficients until separate measurements exist.
- `--subscription-estimate-only` is supported only in `note_pipe.py` (passing it to `note_batch.py` exits with code 2). When writer and critic use different `agy` models, pinning `--subscription-approved-model` to one model fails validation.

## [0.1.6] - 2026-12-25

### Added

- Note-generation modes, selected with `--mode` in both `note_pipe.py` and
  `note_batch.py`. `standard` is the default and keeps the free writer chain,
  long-transcript chunking, and `long-material` handling. `high_quality` writes the whole
  note in one pass, uses only its own routes, and ignores `--provider`, `--model`,
  `--profile`, `--critic-provider`, `--critic-model`, and the batch `--providers` list.
  A third value, `subscription`, is present but blocked in this version. `.run.json`
  records `generation_mode`.
- `--mode high_quality`: one writer route and an ordered critic list that you configure
  privately (`HIGH_QUALITY_WRITER_ROUTE`, `HIGH_QUALITY_CRITIC_ROUTES`, optional
  `HIGH_QUALITY_CRITIC_DAILY_CAPS`). It ships unconfigured and stops with an error until
  both routes are set. Writer requests are capped at 20 per Pacific-time day, counted
  locally before each call, so failed calls and repairs also count. When the cap is
  reached, `note_pipe.py` asks before switching to `standard`
  (`--approve-standard-fallback` answers yes in advance); without consent, or with
  `--non-interactive`, it exits with code 4 and makes no call. The free pool never
  replaces an exhausted critic list; the note is saved with `"verified": false`. The routes
  accept API providers only: a subscription vendor (`agy`, `codex`, `claude`, `grok`) is
  refused with exit code 1 before any model call and without using the daily cap.
- Recollection routing: input whose Sipher `meta.verdict` or `meta.content_label` is
  `challenge` or `failed` no longer becomes a note. `note_pipe.py` appends the item to
  `recollect.jsonl` (`--recollect-list` overrides the path) and exits with code 5 before
  any model call; `note_batch.py` records it as `recollect_required`.
- `NOTEFACTORY_QUOTA_STATE_PATH` overrides the daily counter file, which otherwise lives
  at `%LOCALAPPDATA%/NoteFactory/quota_state.json` on Windows or under
  `$XDG_STATE_HOME` / `~/.local/state/notefactory/` on POSIX.
- `note_batch.py --dry-run` (for `--out` staging queues, resolving `--batch-out-log-dir` before `--out`)
  and `--vault` without `--commit-vault` (for vault queues) preview target filenames,
  unified `source_kind`, round-robin provider assignments, and queue duplicates (plus vault
  name rules and collisions in `--vault` mode) without fetching, calling models, or writing
  to the vault, writing `dry_run_manifest.jsonl` and `dry_run_summary.json` when `--out` or
  `--batch-out-log-dir` is given.
- External JSON run record layer (`note_run_record.py`, schema `notefactory-run-record/v1`)
  with `validate_run_record_payload` schema, version, path, and SHA-256 checks.
- Separate critic provenance fields in `.run.json` (`critic_provider`, `critic_model`,
  `critic_model_reported`, `critic_finish_reason`, `critic_requested_provider`,
  `critic_requested_model`, `critic_fallback_policy`, and `critic_receipts`) independent
  from writer provenance.
- Optional `lens` (`source_fidelity`, `grammar`, `humanizer`) and `rule_id` structured fields
  on `text_post` critic findings while rejecting unknown `lens` strings on validation.

### Changed

- In `high_quality` mode, critic findings are checked against the
  source before they count. Of the critic's findings, only those confirmed as unsupported,
  or a dense cluster of borderline ones, can trigger the single repair pass (failed gates
  still can); other borderline findings are reported without editing the note. After a repair, a source-based check without a model call looks for
  rejected wording that is still in the note. The critic reviews long notes in up to three
  sections (over 150 KB of source) or two (long notes).
- Critic prompts in every mode now ask for a defect type and a verbatim source quote, and
  target dropped qualifiers, misattributed benefits or tools, and facts added from outside
  the source.
- The writer is told to correct transcription errors that the title, description, or
  context settles, and each correction pair it reports is stored as `stt_normalizations` in
  `.run.json`. It is told to show unclear spellings once with the original and to leave
  numbers, quantities, and multipliers as transcribed.
- Collection-status details now belong in `.run.json`. The writer is told to keep them out
  of the note, except for one closing `> 참고: ...` line about a limit the reader needs.
- Calls made with `--allow-paid-fallback` now report token usage when the dispatcher returns
  it, and run without the host's hooks and instruction files (Codex, Claude) and without its
  MCP servers (Claude).
- Verbatim preservation of copyable material now applies to closed code fences and to
  blocks that follow an explicit `prompt:` / `프롬프트:` label (160 characters or more).
  Site menus and ordinary prose that merely start with words such as "Create" are no
  longer forced into the note.
- A section that only repeats buttons, menus, or tabs from a screenshot is now a gate
  finding (`ocr_ui_dump`) that triggers repair. Sections holding prompts, templates, code,
  or commands are exempt.
- Generated `.md` notes now contain only Markdown note content without leading HTML
  execution/verification metadata comments. Provenance, `verified` status, `blocking_failure`
  details, token totals, collection-status labels, block densities, and structured diagnostics
  are written to an external JSON run record (`notefactory-run-record/v1`): `<note>.run.json`
  next to `--out` notes, or outside the vault (`%LOCALAPPDATA%/NoteFactory/runs/` on Windows,
  `$XDG_STATE_HOME` / `~/.local/state/notefactory/runs/` on POSIX, or `NOTEFACTORY_RUNS_DIR`)
  when writing into an Obsidian vault so only `.md` files enter the vault. Batch
  verification and promotion validate and rebind these run records by `note_path` and
  `note_sha256`.
- `note_pipe.py` now accepts captionless multi-slide authored `ocr_text` card-news and
  `author_thread` inputs as `text_post` when `body_text` is empty. `note_pipe.py` and
  `note_batch.py` share one `is_empty_no_speech_payload` check so `no_speech` skipping/exit 3
  applies only when `transcript` and all usable authored `text_post` fields (`body_text`,
  `author_thread`, and authored `ocr_text`) are empty.
- `text_post` synthesis passes pre-assembled primary prose (`primary_source_text`) and
  structured enumeration source (`enumeration_source_text`) derived from the active
  writer payload (including compact `long-material` cache inputs and restoring original
  primary inputs on fallback) directly to validation and harness gates without re-splitting
  `[인용 글]` or `[OCR 텍스트]` delimiter strings inside body prose, enforces per-block
  density markers (`source-block-density`) when running assembled block inputs, preserves
  OCR slide enumeration for short-caption (`< 100` chars) card-news with substantial OCR
  while isolating supplementary `[OCR 텍스트]` from long-prose plan anchors, separates tail
  `[인용 글]` and `[인용 글 OCR 텍스트]` sections while ignoring fenced code blocks in fallback
  scans, and excludes third-party comment OCR.
- Long-material preservation enforces full normalized literal-block equivalence
  (`extract_preserved_spans` and `verify_preserved_spans`: normalized full text preserving
  first-line indentation, length, SHA-256, and multiplicity) on both cached marker
  rendering (triggering whole-source fallback on mismatch while accumulating initial-pass
  tokens, pass history, `writer_receipts`/`critic_receipts` and requested/reported route lists
  without double-counting elapsed time or double-nesting `mixed(...)` labels, and respecting
  variable-length nested fences during cleanup) and fallback execution, failing with
  `"verified": false` when any preserved block is missing or truncated.
- `note_batch.py` unifies `source_kind` detection by delegating `infer_source_kind`
  directly to `note_pipe.select_source_kind`.
- Public tarball packaging (`make-dist.ps1`, `make-dist.sh`, and `.gitattributes`)
  excludes repository agent instructions (`CLAUDE.md`), requires `long_material.py`,
  `note_quota.py`, and `subscription_mode.py` alongside `note_run_record.py`, forces
  `core.autocrlf=false` and `core.eol=lf` during `git archive`, and verifies zero CRLF files inside every generated archive.

### Fixed

- Timestamps written as `[HH:MM:SS]` or `[MM:SS]` are normalized and verified like
  `[t=...]`, and removing an unverifiable timestamp no longer leaves empty backticks,
  dangling range marks, or empty parentheses. Code fences and Markdown links are untouched.
- File names such as `eslint.config.js` are no longer treated as URLs, and a file name
  listed in a link section is now reported for repair.
- Excluded each post's own metadata `source` URL from `[원문 URL]` synthesis input
  injection and automatic required-URL contracts, and excluded `quoted` blocks from short
  unrelated-transcript suppression evidence so valid short transcripts are not dropped.
- Recorded `"verified": false` and `blocking_failure` in `.run.json` before raising
  `InflationDetectedError` or blocking `UnverifiedNoteError`, and blocked such exit-1 items
  from batch vault promotion even with `--allow-unverified-vault`.
- Rolled back promoted vault files and tracked `VaultPromotionError.file_left_in_vault` in
  `note_batch.py` when copy or `rebind_run_record` fails so missing-file rollbacks do not
  consume vault write caps while unremoved partial vault files consume caps and set
  `vault_written: true`.
- Isolated `repair` trigger filtering so cross-axis critic findings do not contaminate
  repair passes, rejected unhashable/non-string arbiter `verdict` values as `invalid_schema`
  instead of raising `TypeError`, and preserved full `critic_findings` diagnostics in `.run.json`.

### Known limitations

- Subscription mode is blocked: its note quality has not met the maintainer's bar yet.
  `--mode subscription` prints a notice and exits with code 1 in `note_pipe.py` and
  `note_batch.py` (including `--dry-run` and `--subscription-estimate-only`), with no model
  call, quota lookup, or note. The `--subscription-*` options are accepted but have no
  effect, and no option or environment variable unlocks the mode.
- The daily counter covers one computer's state file. It does not see requests made with
  the same key elsewhere.
- `note_batch.py` does not raise its exit code for `recollect_required` or
  `deferred_quota` items. Check `summary.json` for them.

## [0.1.5] - 2026-11-18

Fix-only release: the dispatcher path fix below. Without `SECOND_OPINION_DISPATCH`,
0.1.4 produced no notes. Note generation is unchanged, so note quality is the same
as in 0.1.4.

### Fixed

- The second-opinion dispatcher no longer needs `SECOND_OPINION_DISPATCH`. NoteFactory
  looks for it in this order: that variable, the highest installed version under
  `$CODEX_HOME` (or `~/.codex`), the highest under `~/.claude`, then the Claude Code
  marketplace copy. A machine-specific default path that no longer existed made every
  API call fail without the variable. The writer route and the premium arbiter now use
  the same lookup.

## [0.1.4] - 2026-11-16

### Changed

- Transcript (video) notes now receive the video description and metadata (title,
  channel, publish date) in their synthesis source. The transcript writer prompt
  forbids claims, applications, or dates that are not in the source, and asks the
  writer to keep qualifiers, required thresholds, speaker attribution, and the unit
  of each statement.
- Transcripts longer than 12,000 characters are split into chunks of about 10,000
  characters (a transcript without line breaks is split at sentence ends). Each
  chunk runs through the note harness and is told it is chunk n of N. The chunk
  notes are then regrouped into one note by topic: a model call, asked three times,
  proposes topic groups, an opening summary, and which sections belong to the
  operations/announcements section (only sections all three answers agree on move
  there). Code copies the chunk body sentences verbatim and orders groups by the
  earliest source timestamp. If regrouping fails, the chunk notes are merged in
  source order.
- On the transcript path the same-model repair pass is off: critic findings and a
  number-qualifier check are kept as run diagnostics and do not rewrite the note.
  `text_post` still uses up to two repair passes.
- Transcript-only timestamp and structure checks read the original transcript
  instead of the combined source.
- The shared timestamp gate pads one-digit minutes (`[t=1:6:07]` becomes
  `[t=01:06:07]`), keeps the time part of comma-joined values, and drops truncated
  values.
- Chunked notes: the header `passes_run` lists each chunk's passes plus `regroup`
  when regrouping succeeds, token totals include regroup calls (also calls made
  before a regroup failure), and `model_reported` is a single value or a readable
  `mixed(...)` label.
- After merging, cleanup removes only sentences that literally contain the chunk
  notice NoteFactory inserted (`[구간 안내]` or its fixed sentence) and link lines
  whose only URL is an ellipsis placeholder such as `watch?v=...`. Timestamps in
  section titles and repeated link lines are tidied, and a link line whose only
  description says none was given keeps just the URL.

### Known limitations

These apply to transcript notes on the default free writer route and were accepted
for this release:

- Qualifiers can still be dropped (one or two in a long lecture note); the
  diagnostic check catches only some of them.
- Timestamps point to the vicinity of a statement; several statements can share one.
- In step-by-step lectures, the chunk plan can merge several steps into one topic,
  which shortens per-step detail. Results vary between runs.
- Content on a chunk boundary can appear twice.
- Repetitive "the speaker says" phrasing and a few operational remarks inside content
  sections can remain.
- Sentences that restate the chunk notice without its literal marker, and real-format
  URLs that are not in the source, are not removed.

## [0.1.3] - 2026-10-24

### Added

- Sipher v0.1.8 label values are recognized in the collection-status block:
  `transcript_label` values `no_audio`, `not_requested`, `no_speech`, and
  `skipped_ambient_audio`, and `ocr_label` value `not_requested` now print their
  meaning without being counted as deficits. The `not_requested`, `no_speech`,
  and ambient-audio lines state that the corresponding content is not in the note.
- `.env.example` includes the optional `NVIDIA_NIM_API_KEY` entry.

### Fixed

- Those five label values previously fell through to unreadable-status messages
  (`TRANSCRIPT_UNREADABLE` or `OCR_UNREADABLE`).
- Corrected the v0.1.2 README guidance: all API routes, including default Gemini
  and OpenRouter, require Node.js and `SECOND_OPINION_DISPATCH`. Quick start now
  begins with step 0 to prepare Node.js and the dispatcher.

### Changed

- A Sipher result with `transcript_label=no_speech` and empty `transcript` and
  `body_text` now ends without a note or any model call, with exit code 3
  ("no source to synthesize"; rerunning the same input gives the same result),
  instead of an error. `note_batch` records these items as a separate
  `no_synthesis_source` outcome: not a failure, never reassigned or promoted,
  counted in `summary.json` and the completion log, and not used to set the batch
  exit code.
- NVIDIA NIM calls now also go through the second-opinion dispatcher;
  `SECOND_OPINION_DISPATCH` is required for NIM routes. NoteFactory's own NIM
  rate limiter (30 RPM, two concurrent calls) and retry loop have been removed;
  rate limiting and retries are handled by the dispatcher.

## [0.1.2] - 2026-10-08

### Added

- `--no-critic-fallback` pins the critic for controlled benchmarks. With the flag, the
  critic client holds only the requested critic model. If that critic fails, NoteFactory
  does not call another free critic, the paid critic tail, or the premium arbiter. The
  long-material retry keeps the same setting. Without the flag, critic fallback and
  default generation behave as in v0.1.1.

## [0.1.1] - 2026-09-10

### Added

- Public release surface: setup scripts, safe archive builder, version file, example
  environment configuration, English and Korean READMEs, and MIT license.
- Gemini Lite-first writer/critic configuration documented as the default free path.
- A harness engineering playbook and benchmark-case catalog for development users.

### Changed

- Source-preservation evaluation now separates deterministic URL/number/literal
  contracts from semantic advisories, so natural paraphrases are not rejected solely
  for keyword mismatch.
- The production number gate preserves sequence and order without requiring titles to
  repeat the source's exact wording.
- Critic structured-output parsing retries bounded transient format failures and
  benchmark subprocesses preserve UTF-8 diagnostics without opening a Windows console.

### Fixed

- URL comparison accepts optional schemes, Markdown backticks, and a later repeated
  URL occurrence that supplies its explanation.
- A failed Gemini anchor note is classified as a harness investigation signal instead
  of silently becoming a model-quality verdict.
- Public documentation now distinguishes the free portable starter configuration from
  the maintainer-only local CLI-subscription fallback, and keeps the non-portable
  `--vault` integration out of public quick-start guidance.
- Public archives exclude benchmark/probe tooling and test-only vendor JavaScript.
- A fresh public checkout can run CLI help before `.env.local` exists; generation
  still fails later with the normal inactive-provider diagnostic until configured.

## [0.1.0]

- Initial private development archive baseline.
