<!-- Language: Korean · [English](README.md) -->

# NoteFactory

> **현재 공개 버전: v0.1.6**

Sipher가 정규화한 JSON을 한국어 지식노트 Markdown으로 바꾸는 로컬 파이프라인입니다.

```text
URL / 파일 ── Sipher ──> 정규화 JSON ── NoteFactory ──> 지식노트
```

Sipher는 원문을 수집하고 수집 상태를 정직하게 라벨링합니다. NoteFactory는 그 자료를
학습 가능한 노트로 재구성하고, URL·번호·복사용 프롬프트처럼 빠지면 쓸 수 없는 정보를
보전하며, 최종 gate 상태를 노트 밖 실행 기록(`<노트>.run.json`)에 남깁니다.

기본 경로는 무료 모델입니다. 직접 설정한 API 경로를 쓰는 고품질 모드는 [생성 모드](#생성-모드)에서 설명합니다.

## 할 수 있는 일

- Sipher 8-key 정규화 JSON을 파일 또는 stdin으로 읽습니다.
- 기본 모드는 writer → 결정적 gate → critic → 필요 시 repair 순서로 노트를 만듭니다. `body_text`·`author_thread`와 캡션 없는 다중 슬라이드 원저자 `ocr_text` 카드뉴스를 `text_post`로 처리하며, 피인용 게시물(`quoted[]`)을 분리하고 타인 댓글 OCR을 제외합니다.
- 기본 모드에서 1만 2천 자가 넘는 영상 전사는 구간마다 노트를 만든 뒤 주제별로 다시 묶습니다. 이 전사 경로에서는
  critic 지적을 진단으로 남기고 같은 모델로 고쳐 쓰지 않습니다.
- URL과 설명, 원문 번호 순서, 긴 프롬프트·템플릿·코드 같은 복사용 자료(닫힌 코드 펜스 또는 `prompt:`·`프롬프트:` 라벨 뒤 블록)를 보전하며, 폴백 경로에서도 전체 블록 동등성을 검증합니다.
- writer에게 문맥으로 확실한 전사 오류만 바로잡고 전사에 나온 숫자는 그대로 두라고 지시합니다. writer가 보고한 고친 목록은 실행 기록에 남깁니다.
- Sipher가 `challenge`나 `failed`로 표시한 입력은 노트로 만들지 않고 재수집 목록에 따로 적습니다.
- 노트 Markdown 본문에는 주석 블록을 넣지 않고, 외부 실행 기록(`--out`은 옆 `<노트>.run.json`, 볼트 대상은 Windows `%LOCALAPPDATA%/NoteFactory/runs/` · POSIX `~/.local/state/notefactory/runs/`)에 source, writer·critic 모델 route, 실행 패스, 토큰 보고, 블록 밀도, 진단, `verified` 상태를 남깁니다.
- 무료 writer 후보 목록을 순서대로 시도하고 실제 fallback을 정직하게 기록합니다.
- 생성 모드는 `standard`(일반품질, 기본값)와 `high_quality`(고품질) 두 가지입니다. 세 번째인 `subscription`(구독)은 이 버전에서 막혀 있습니다.
- `--vault`를 명시하지 않으면 SecondBrain/Obsidian 볼트에 쓰지 않습니다.

## 하지 않는 일

- URL을 직접 수집하지 않습니다. 먼저 [Sipher](https://github.com/stepbyjason-lab/sipher)를
  설치하거나 이미 정규화된 JSON을 넣어야 합니다.
- `verified: True`가 모든 의미 해석과 산문 품질이 완벽하다는 보증은 아닙니다. 이는 설정된
  production pipeline과 결정적 원문 보전 gate가 통과했다는 뜻입니다.
- 공개 starter 설정에는 무료 Gemini와 선택적 OpenRouter free route만 들어 있습니다. 사용자가
  과금되는 provider를 직접 후보 목록에 추가하면 그것은 사용자의 명시 설정이며 비용이 발생할 수
  있습니다.
- `--allow-paid-fallback`은 portable API-key fallback이 아니라 개발자 로컬 CLI 구독 연동입니다.
  해당 provider 도구가 추가로 필요합니다. Node.js는 공개 기본 API 경로에도 필요합니다.
- 이 버전에서는 구독 모드가 돌지 않습니다. `--mode subscription`을 주면 모델을 부르기 전에 안내를 내고
  종료 코드 1로 끝납니다.
- 여러 계정이나 여러 키로 무료 한도를 우회하지 않습니다.

## 빠른 시작

### 0. Node.js와 디스패처 준비

디스패처는 공개 플러그인 [second-opinion](https://github.com/stepbyjason-lab/second-opinion)(MIT)에 들어 있습니다.
Claude Code에서 `/plugin marketplace add stepbyjason-lab/second-opinion` 다음
`/plugin install second-opinion@second-opinion`으로 설치하거나,
`git clone https://github.com/stepbyjason-lab/second-opinion`으로 저장소를 받습니다.
저장소에서는 `plugins/second-opinion/scripts/dispatch.mjs`, 플러그인 설치 후에는
`~/.claude/plugins/cache/second-opinion/second-opinion/<버전>/scripts/dispatch.mjs`에 있습니다.

Node.js를 설치합니다. NoteFactory는 디스패처를 다음 순서로 스스로 찾습니다.

1. 프로세스 환경변수 `SECOND_OPINION_DISPATCH`가 있으면 그 경로
2. `$CODEX_HOME/plugins/cache/second-opinion/second-opinion/` 아래 가장 높은 판
   (`CODEX_HOME`이 없으면 `~/.codex/...`)
3. `~/.claude/plugins/cache/second-opinion/second-opinion/` 아래 가장 높은 판
4. Claude Code marketplace에 받아 둔 플러그인 사본

플러그인으로 설치했다면 따로 할 일이 없습니다. 저장소를 clone해 쓴다면 NoteFactory를
실행할 셸에서 `SECOND_OPINION_DISPATCH`에 그 경로를 지정합니다(`.env.local`에 넣는 값이
아니라 프로세스 환경변수입니다).

```powershell
# Windows PowerShell
$env:SECOND_OPINION_DISPATCH = "/path/to/second-opinion/scripts/dispatch.mjs"
```

```bash
# macOS / Linux
export SECOND_OPINION_DISPATCH="/path/to/second-opinion/scripts/dispatch.mjs"
```

어디에도 없으면 모든 API 호출이 「second-opinion 디스패처를 찾을 수 없다」와 찾아본 자리를
남기고 멈춥니다.

### 1. 설치

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

설치 스크립트는 `.venv`를 만들고, 필요한 Python 의존성을 설치하며, `.env.local`이 없으면
`.env.example`을 복사합니다.

### 2. 무료 기본 writer 설정

`.env.local`에 Gemini 키를 입력합니다.

```dotenv
GEMINI_API_KEY=your_key_here
```

기본 무료 순서는 다음과 같습니다.

```text
Writer
1. gemini/gemini-3.5-flash-lite
2. gemini/gemini-3.1-flash-lite
3. openrouter/google/gemma-4-31b-it:free   # 설정했을 때만

Critic
1. gemini/gemma-4-31b-it
2. gemini/gemini-3.1-flash-lite
3. gemini/gemini-3.5-flash-lite
```

`WRITER_CANDIDATES`, `CRITIC_CANDIDATES`는 콤마 구분 `provider:model` 목록입니다.
`.env.local`의 순서만 바꾸면 코드 수정 없이 우선순위를 바꿀 수 있습니다.

기본 Gemini와 OpenRouter를 포함한 모든 API 경로는 second-opinion 디스패처를 거치며,
Node.js와 0단계의 순서로 찾을 수 있는 디스패처가 필요합니다.
NVIDIA NIM 호출도 같은 경로를 사용합니다. NIM 경로를 쓰려면
`NVIDIA_NIM_API_KEY`를 입력합니다.

### 3. Sipher로 입력 수집

```bash
# Sipher 체크아웃에서 실행합니다.
python -m core fetch "https://www.threads.net/@someone/post/POST_ID" --json --out source.json
```

OCR, 전사, Threads 연속글, 로그인 플랫폼은 Sipher의 최신 공개 문서를 따르세요.

Sipher v0.1.8 출력의 `transcript_label` 값 `no_audio`·`not_requested`·`no_speech`·`skipped_ambient_audio`와
`ocr_label=not_requested`를 처리합니다.

### 4. 노트 생성

```bash
# Windows
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux
.venv/bin/python note_pipe.py source.json --out notes_out
```

저장 경로가 출력됩니다. 노트 파일에는 순수 노트 내용만 저장되며, 대응 실행 기록(`<노트>.run.json`, 볼트 대상은 볼트 밖 `%LOCALAPPDATA%/NoteFactory/runs/`)의 `"verified": true`는 최종 production gate가 통과했다는 뜻입니다. 수리 예산 소진 뒤 비차단 retry-tier 지적만 남으면 `"verified": false`를 기록한 채 종료 코드 0으로 노트를 보존합니다. 스키마 오류, provider 실패, truncation 의심, 팽창 차단, blocking 지적 잔존 등 차단 실패는 종료 코드 1로 끝내며, 노트가 기록된 경우에는 실행 기록에 `"verified": false`와 `blocking_failure`를 남깁니다.

Sipher 결과가 `transcript_label=no_speech`이고 `transcript`와 유효한 원저자 `text_post` 입력(`body_text`·`author_thread`·원저자 `ocr_text`)이 모두 비었거나 공백뿐이면 `note_pipe.py`는 노트와 모델 호출 없이
종료 코드 3(합성할 소스 없음)으로 끝납니다. 실패가 아니며 같은 입력으로 다시 실행해도 결과가 같습니다.
다른 처리 실패는 기존대로 종료 코드 1입니다. `note_batch`는 이런 항목을 `no_synthesis_source` 결과로 따로 셉니다.

Sipher가 `meta.verdict`나 `meta.content_label`에 `challenge` 또는 `failed`를 남겼다면 수집한 글을
믿고 노트를 쓸 수 없습니다. `note_pipe.py`는 그 항목을 `--out` 폴더의 `recollect.jsonl`에 적고
(`--recollect-list`로 경로 변경) 모델을 부르지 않은 채 종료 코드 5로 끝납니다. 다시 수집한 뒤 실행하세요.

| 종료 코드 | 뜻 |
|---|---|
| 0 | 노트를 저장함(`verified`는 실행 기록에서 확인) |
| 1 | 처리 실패, 고품질 경로가 없거나 잘못됨, 또는 `--mode subscription`(이 버전에서 막힘) |
| 2 | 잘못된 명령줄 인자 |
| 3 | 합성할 소스 없음 |
| 4 | 고품질 하루 한도에 닿았고 일반품질 전환을 승인하지 않음 |
| 5 | 입력을 다시 수집해야 함 |

`note_batch.py`의 종료 코드는 따로 있습니다. 실패하거나 미검증으로 남은 항목이 없으면 0, 미검증 노트가
있으면 1, 실패한 항목이 있거나 배치 설정이 잘못됐으면 2입니다. `recollect_required`와 `deferred_quota` 항목은 종료 코드를 바꾸지
않으므로 `summary.json`에서 확인하세요. 배치에 `--mode subscription`을 주면 `--dry-run`이어도
역시 1로 끝나지만, 이때는 큐를 읽지 않고 `summary.json`도 쓰지 않습니다.

## 생성 모드

| 모드 | 모델 | 비용 | 쓰는 방식 |
|---|---|---|---|
| `standard`(일반품질, 기본값) | `WRITER_CANDIDATES`·`CRITIC_CANDIDATES`의 무료 목록 | 직접 추가하지 않는 한 무료 경로만 | 긴 전사를 나눠 쓰고 목록 순서대로 폴백 |
| `high_quality`(고품질) | 직접 설정한 writer 하나와 critic 목록 | 설정한 경로에 따라 다름 | 노트 전체를 한 번에 쓰고 수리는 최대 1회 |
| `subscription`(구독) | 없음 | 없음 | 이 버전에서 막혀 있음 |

`high_quality`는 자기 경로만 씁니다. `--provider`, `--model`, `--profile`, critic 옵션, 배치의 `--providers` 목록은 무시하며, 다른 writer 모델로 폴백하지 않습니다.

### 고품질

`.env.local`에 경로를 넣습니다. 처음에는 비어 있고, 두 값이 모두 있어야 실행됩니다.

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **API 경로만:** `gemini`·`openrouter`·`nvidia_nim` 같은 API provider를 적습니다. 두 값 어디든 구독 벤더
  (`agy`·`codex`·`claude`·`grok`)를 적으면 모델을 부르기 전에 거부하고 하루 한도도 쓰지 않습니다.
  `note_pipe.py`는 오류를 내고 종료 코드 1로 끝납니다. 배치에서는 항목마다 이렇게 실패하므로
  `note_batch.py`는 종료 코드 2로 끝납니다.
- **쓰기 한도:** 하루 20회이고 태평양 시간 자정에 초기화됩니다. 횟수는 이 컴퓨터에 기록하며 호출 직전에
  올리므로 실패한 호출과 수리도 한도에 들어갑니다.
- **한도에 닿으면:** 일반품질로 이어서 만들지 묻습니다. `--approve-standard-fallback`은 미리 승인하는
  옵션입니다. `--non-interactive`를 주었거나 터미널이 없으면 종료 코드 4로 끝납니다. `note_batch.py`는
  일반품질로 바꾸지 않고 남은 항목을 `deferred_quota`로 적은 뒤 멈춥니다.
- **critic 목록:** 왼쪽부터 시도합니다. `cap=20`은 그날 20회를 쓰면 그 경로를 건너뛰고, `cap=429`는
  provider가 한도 초과를 알릴 때까지 씁니다. `cap`을 생략하면 앞의 세 경로는 20, 그 뒤는 429로 봅니다.
  `HIGH_QUALITY_CRITIC_DAILY_CAPS`에 `20,20,429`처럼 한꺼번에 적을 수도 있습니다.
- **쓸 critic이 없으면:** 무료 목록이 대신하지 않습니다. 노트는 `"verified": false`로 저장됩니다.

### 구독

구독 모드는 노트 품질이 아직 관리자의 기준에 닿지 못해 이 버전에서 막혀 있습니다. `note_pipe.py`와
`note_batch.py` 모두 `--mode subscription`을 주면 안내를 내고 종료 코드 1로 끝납니다. 모델을 부르지 않고,
사용량을 조회하지 않고, 노트도 만들지 않습니다. `--subscription-*` 옵션은 그대로 받지만 효과가 없고,
이 모드를 켜는 옵션이나 환경변수도 없습니다.

## 자주 쓰는 명령

```bash
# 특정 writer만 고정해 실험할 때
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# critic까지 고정할 때. 요청한 critic이 실패해도 다른 critic 모델을 부르지 않습니다.
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# 빠른 경량 경로
python note_pipe.py source.json --out notes_out --profile light

# 수집·모델 호출·실볼트 쓰기 없이 --out 스테이징 대상 파일명·source_kind·큐 중복 미리 점검
# (dry_run_out 아래 dry_run_manifest.jsonl과 dry_run_summary.json 생성; 볼트 이름·충돌 점검은 --vault --batch-out-log-dir 사용)
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out

```

전체 옵션은 `python note_pipe.py --help`를 확인하세요.

`--vault`는 maintainer의 로컬 Windows 경로에 연결된 내부 개발 통합입니다.
공개 사용자는 항상 명시적인 `--out` 디렉터리를 사용하세요.

## 원문 보전 원칙

노트는 전사지가 아니지만, 아래 정보는 요약 과정에서 사라지면 안 됩니다.

- 원문 URL과 그 URL의 역할 설명
- 원저자가 붙인 번호와 순서
- 복사해 써야 하는 프롬프트·템플릿·코드

화면 캡처의 버튼·메뉴·탭 글자는 원문 자료로 보지 않습니다. 그 글자만 옮긴 절은 지적하고 수리로 보냅니다.

NoteFactory는 실제 누락과 자연스러운 표현 차이를 분리합니다. 다른 말로 잘 설명한 것을
단어 불일치만으로 탈락시키지 않지만, URL·번호·필수 원문 자료가 실제로 빠지면 명시적으로
실패시킵니다.

## 한계와 안전

- 무료 provider의 busy, timeout, quota는 언제든 달라질 수 있습니다.
- `verified`는 원문 보전 gate 상태이지 새로운 모델의 의미 품질을 자동 보증하는 점수가 아닙니다.
- 전사 노트의 알려진 제약 사항: 한정어가 빠질 수 있고, 시각은 발언 부근을
  가리키며, 단계형 강의는 단계별 내용이 줄 수 있고, 구간 경계의 내용이 두 번 나올 수 있습니다.
  표지 없이 구간 안내를 되받은 문장과 원문에 없는 실제 형식의 주소는 지우지 않습니다.
  `CHANGELOG.md`를 참고하세요.
- 공개 콘텐츠 또는 provider 전송 위험을 수용할 수 있는 자료만 넣으세요.
- 키는 `.env.local`에만 두고 커밋·터미널·결과 파일에 넣지 마세요. starter 설정 밖의
  provider를 직접 추가할 때는 해당 provider의 과금·약관도 별도로 확인하세요.
- 공개 배포판에는 내부 handoff, benchmark 입력·결과, 로컬 agent 설정, 테스트 fixture를 넣지
  않습니다.

## 라이선스

MIT. [LICENSE](LICENSE)를 참고하세요.
