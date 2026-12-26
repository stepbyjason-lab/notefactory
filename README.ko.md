<!-- Language: Korean · [English](README.md) -->

# NoteFactory

> **현재 공개 버전: v0.1.8** ([CHANGELOG.md](CHANGELOG.md) 참고)

Sipher가 정규화한 JSON을 한국어 지식노트 Markdown으로 바꾸는 로컬 파이프라인입니다.

```text
URL / 파일 ── Sipher ──> 정규화 JSON ── NoteFactory ──> 지식노트
```

Sipher는 원문을 수집해 상태를 정직하게 라벨링합니다. NoteFactory는 그 자료를 학습 가능한 노트로 정리하고, 복사해 써야 할 정보를 보전하며, 원문 보전 검사 결과를 노트 옆 실행 기록(`<노트>.run.json`)에 남깁니다.

기본 경로는 무료 API 모델입니다. 선택적으로 쓸 수 있는 고품질 모드는 직접 설정한 API 경로 또는 승인된 Antigravity(`agy`) Hydrogen·Helium 구독 경로를 지원합니다. `high_quality` `agy` 세부 규칙·상한·기록 필드는 [docs/high-quality-agy.md](docs/high-quality-agy.md)에서 확인하세요.

## 할 수 있는 일

- Sipher 8-key 정규화 JSON을 파일 또는 stdin으로 읽습니다.
- `body_text`·`author_thread`와 캡션 없는 다중 슬라이드 원저자 `ocr_text` 카드뉴스를 writer → 결정적 검사 → critic → 조건부 repair 순서로 처리하며, 피인용 게시물은 분리하고 타인 댓글 OCR은 제외합니다.
- 기본 모드에서 1만 2천 자가 넘는 영상 전사를 구간별로 만든 뒤 주제별로 다시 묶습니다. 이 경로에서는 critic 지적을 진단으로만 남기고 같은 모델로 고쳐 쓰지 않습니다.
- URL과 역할 설명, 원문 번호 목록(글머리표 뒤에 붙은 번호 포함), 복사해 써야 하는 프롬프트·템플릿·코드를 보전합니다.
- Sipher가 `challenge`나 `failed`로 표시한 입력은 모델 호출 없이 `recollect.jsonl`에 따로 기록합니다.
- 노트 Markdown에는 메타데이터 주석을 넣지 않고, 출처·실행 경로·토큰 보고·`verified` 상태를 `<노트>.run.json`(볼트 대상은 볼트 밖 경로)에 저장합니다.
- `standard`(기본값)와 `high_quality` 두 모드를 제공하며, `subscription` 모드는 이 버전에서 막혀 있습니다.
- `--vault`를 직접 주지 않으면 Obsidian/SecondBrain 볼트에 쓰지 않습니다.

## 하지 않는 일

- URL을 직접 수집하지 않습니다. 먼저 [Sipher](https://github.com/stepbyjason-lab/sipher)로 수집하거나 정규화된 JSON을 넣어야 합니다.
- 모든 문장과 사실 해석이 완벽하다는 보장은 하지 않습니다. `verified: true`는 원문 보전 검사를 통과했다는 뜻입니다.
- 공개 기본 설정에는 무료 Gemini와 선택적 OpenRouter 무료 경로만 들어 있습니다. 유료 경로 또는 승인된 구독 경로 추가는 사용자의 명시 선택입니다.
- 이 버전에서 `--mode subscription`은 실행되지 않으며, 모델을 부르기 전에 종료 코드 1로 멈춥니다.
- 여러 계정이나 키로 무료 한도를 우회하지 않습니다.

## 빠른 시작

### 0. Node.js와 디스패처 준비

모든 API 경로에는 Node.js와 공개 플러그인 [second-opinion](https://github.com/stepbyjason-lab/second-opinion)(MIT)이 필요합니다.
Claude Code에서 `/plugin marketplace add stepbyjason-lab/second-opinion` 후 `/plugin install second-opinion@second-opinion`으로 설치하거나 `https://github.com/stepbyjason-lab/second-opinion`을 clone하세요.

NoteFactory는 디스패처를 아래 순서로 자동 탐색합니다.

1. 프로세스 환경변수 `SECOND_OPINION_DISPATCH`
2. `$CODEX_HOME/plugins/cache/second-opinion/second-opinion/` 아래 최신 판(미설정 시 `~/.codex/...`)
3. `~/.claude/plugins/cache/second-opinion/second-opinion/` 아래 최신 판
4. Claude Code marketplace 사본

저장소를 직접 clone했다면 실행할 셸에서 `SECOND_OPINION_DISPATCH`를 지정하세요(`.env.local`이 아닙니다).

```powershell
# Windows PowerShell
$env:SECOND_OPINION_DISPATCH = "/path/to/second-opinion/scripts/dispatch.mjs"
```

```bash
# macOS / Linux
export SECOND_OPINION_DISPATCH="/path/to/second-opinion/scripts/dispatch.mjs"
```

### 1. 설치

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

설치 스크립트는 `.venv`를 만들고 필요한 패키지를 설치하며, `.env.local`이 없으면 `.env.example`을 복사합니다.

### 2. 무료 기본 writer 설정

`.env.local`에 Gemini API 키를 넣습니다.

```dotenv
GEMINI_API_KEY=your_key_here
```

기본 무료 순서는 아래와 같으며, `.env.local`의 `WRITER_CANDIDATES`·`CRITIC_CANDIDATES`(콤마 구분)로 바꿀 수 있습니다.

```text
Writer: 1. gemini/gemini-3.5-flash-lite  2. gemini/gemini-3.1-flash-lite  3. openrouter/google/gemma-4-31b-it:free (선택)
Critic: 1. gemini/gemma-4-31b-it         2. gemini/gemini-3.1-flash-lite  3. gemini/gemini-3.5-flash-lite
```

NVIDIA NIM 경로를 쓰려면 `NVIDIA_NIM_API_KEY`도 추가하세요. 모든 API 경로는 Node.js와 second-opinion 디스패처를 거칩니다.

### 3. Sipher로 입력 수집

```bash
# Sipher 폴더에서 실행
python -m core fetch "https://www.threads.net/@someone/post/POST_ID" --json --out source.json
```

Sipher v0.1.8의 `transcript_label`(`no_audio`·`not_requested`·`no_speech`·`skipped_ambient_audio`)과 `ocr_label=not_requested`를 지원합니다.

### 4. 노트 생성

```bash
# Windows
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux
.venv/bin/python note_pipe.py source.json --out notes_out
```

저장된 노트 경로가 출력됩니다. 검증 통과 여부는 옆 `<노트>.run.json`의 `"verified"`에서 확인하세요. 수리 후 비차단 retry 등급 지적만 남으면 `"verified": false`로 노트를 저장하고 종료 코드 0으로 끝납니다. 차단 실패는 종료 코드 1입니다.

`transcript_label=no_speech`이고 유효한 원저자 텍스트가 없으면 모델 호출 없이 종료 코드 3으로 끝납니다. Sipher가 `challenge`나 `failed`로 표시한 입력은 `recollect.jsonl`(`--recollect-list`로 경로 변경)에 기록하고 종료 코드 5로 끝납니다.

| 종료 코드 | 뜻 (`note_pipe.py`) |
|---|---|
| 0 | 노트 저장 완료(`verified`는 `.run.json` 확인), 또는 `--subscription-estimate-only` 미리보기 출력 |
| 1 | 처리 실패, 고품질 경로 누락·오류·차단, 승인 누락, 사용량 조회 실패, 입력 크기 초과, 또는 `--mode subscription` |
| 2 | 잘못된 명령줄 인자 |
| 3 | 합성할 소스 없음 |
| 4 | 고품질 하루 한도 도달 및 일반품질 전환 미승인 |
| 5 | 입력을 다시 수집해야 함 |

`note_batch.py`는 실패·미검증 없음 `0`, 미검증 노트 있음·`--mode subscription`·시작 시 차단 경로나 `agy` 승인 누락 `1`, 실패 항목 있음 또는 잘못된 배치 옵션 `2`로 끝납니다. `recollect_required`·`deferred_quota`·`no_synthesis_source`는 `summary.json`에서 확인하세요.

## 생성 모드

| 모드 | 모델 | 비용 | 쓰는 방식 |
|---|---|---|---|
| `standard`(기본값) | `WRITER_CANDIDATES`·`CRITIC_CANDIDATES` 무료 목록 | 직접 추가하지 않는 한 무료 경로만 | 긴 전사를 나눠 쓰고 목록 순서대로 폴백 |
| `high_quality`(고품질) | 직접 설정한 writer 하나와 critic 목록(API 또는 승인된 `agy` Hydrogen·Helium) | 설정한 경로에 따라 다름 | 노트 전체를 한 번에 쓰고 장문은 분할 검수, 수리 최대 1회 |
| `subscription`(구독) | 없음 | 없음 | 이 버전에서 막혀 있음 |

`high_quality`는 `--provider`, `--model`, `--profile`, critic 옵션, 배치 `--providers`를 무시하며 다른 writer 모델로 폴백하지 않습니다.

### 고품질

`.env.local`에 두 경로를 모두 넣어야 합니다(기본값은 비어 있음).

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **하루 한도:** 태평양 시간 자정 기준 writer 하루 20회이며 호출 직전에 차감합니다(실패·수리 포함). 한도에 닿으면 일반품질 전환 여부를 묻고(`--approve-standard-fallback`으로 사전 승인, `--non-interactive`는 종료 코드 4), `note_batch.py`는 남은 항목을 `deferred_quota`로 기록하고 멈춥니다.
- **Windows 앱 한도 분리 주의:** Windows 데스크톱 앱 안에서 한도 파일을 처음 만들면 일반 터미널과 횟수가 따로 세어질 수 있습니다. 하나로 세려면 OS 환경변수 `NOTEFACTORY_QUOTA_STATE_PATH`를 `%LOCALAPPDATA%` 밖으로 지정하세요.
- **검수 한도:** 왼쪽부터 시도합니다. `cap=20`은 당일 20회까지, `cap=429`는 한도 초과 응답까지 사용합니다. 생략하면 앞 3개는 20회, 이후는 429로 봅니다(`HIGH_QUALITY_CRITIC_DAILY_CAPS`로 일괄 지정 가능).
- **쓸 critic이 없으면:** 무료 목록이 대신하지 않고 `"verified": false`로 노트를 저장합니다.

### 고품질 모드에서 Antigravity 구독 사용하기

`--mode high_quality`에서는 effort 접미사(`-low`·`-medium`·`-high`·`-xhigh`)가 붙은 승인된 Antigravity(`agy`) **Hydrogen**·**Helium** 모델을 쓸 수 있습니다. 다른 구독 벤더와 모델은 모두 막혀 있습니다. 실행 전에는 남은 사용량을 조회하고 예상치를 `stderr`에 보여 줍니다.

`.env.local` 설정 예:

```dotenv
HIGH_QUALITY_WRITER_ROUTE=agy:gemini-4-hydrogen-high
HIGH_QUALITY_CRITIC_ROUTES=agy:gemini-4-hydrogen-high|cap=20,gemini:gemma-4-31b-it|cap=429
```

실행할 때는 승인 문구와 시각을 꼭 넘겨야 하며, 배치 실행은 `--subscription-max-notes`도 필수입니다(선택적으로 `--subscription-approved-vendor`·`--subscription-approved-model`로 일치 확인 가능).

```bash
# 1. 단건 실행
python note_pipe.py source.json --out notes_out --mode high_quality \
  --subscription-approval-text "1편 실행 승인" \
  --subscription-approved-at "2026-12-26T10:00:00Z"

# 2. 배치 실행 (--subscription-max-notes 필수)
python note_batch.py --queue queue.jsonl --out notes_out --mode high_quality \
  --subscription-approval-text "최대 3편 실행 승인" \
  --subscription-approved-at "2026-12-26T10:00:00Z" \
  --subscription-max-notes 3

# 3. 예상치만 보기 (단건 전용: 호출 0회·한도 미차감)
python note_pipe.py source.json --out notes_out --mode high_quality \
  --subscription-estimate-only
```

- 먼저 예상치만 보기 명령으로 예상 토큰과 현재 잔여량을 확인한 뒤 승인하세요.
- `--subscription-estimate-only`는 단건 `note_pipe.py` 전용이며, `note_batch.py`에 주면 종료 코드 2로 끝납니다.
- 배치가 `--subscription-max-notes`에 닿으면 남은 항목은 추가 호출 없이 멈춥니다.
- 모델 허용·차단 목록, 컨텍스트 가드, 분할 기준, 실행 기록 필드는 [docs/high-quality-agy.md](docs/high-quality-agy.md)에 정리되어 있습니다.

### 구독

`--mode subscription`은 노트 품질이 아직 관리자 기준에 닿지 못해 이 버전에서 막혀 있습니다. `note_pipe.py`와 `note_batch.py`(`--dry-run` 포함) 모두 모델 호출·사용량 조회·노트 생성 없이 안내를 내고 종료 코드 1로 끝납니다. 푸는 옵션이나 환경변수는 없습니다.

## 자주 쓰는 명령

```bash
# writer 고정 (폴백 없음)
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# writer와 critic 모두 고정
python note_pipe.py source.json --out notes_out --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# 빠른 경량 경로 (합성 + 검사 + 조건부 수리)
python note_pipe.py source.json --out notes_out --profile light

# 모델 호출 없이 배치 파일명·종류·중복 미리 점검
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out
```

전체 옵션은 `python note_pipe.py --help`로 확인하세요. `--vault`는 관리자 로컬 Windows 환경용 내부 통합이므로 공개 사용자는 항상 `--out`을 쓰세요.

## 원문 보전 원칙

- 원문 URL과 그 역할 설명을 함께 남깁니다.
- 원저자가 붙인 번호와 순서를 지킵니다(`- 1.`, `* 2)`, `+ 3.`처럼 글머리표 뒤 번호도 인식).
- 복사해 써야 하는 프롬프트·템플릿·코드 블록을 그대로 보전합니다.
- 화면 캡처의 버튼·메뉴·탭 글자만 옮긴 절은 원문 자료로 보지 않고 수리로 보냅니다.

## 긴 자료와 한계

- **긴 음성·영상 자료:** 긴 음성 자료에서는 금액·이름·「아마 안 될 것」 같은 유보 표현이 전사 오류나 압축 때문에 다르게 적힐 수 있으므로, 중요한 숫자는 반드시 원본 시각으로 확인하세요.
- **전사 노트 한계:** 한정어가 빠지거나 시각이 발언 부근만 가리킬 수 있고, 단계형 강의는 단계별 내용이 줄거나 구간 경계가 두 번 나올 수 있습니다.
- **제공자 한계:** 무료 제공자의 응답 지연·한도는 언제든 바뀔 수 있습니다. `verified: true`는 원문 보전 검사 통과이지 의미 품질 보증이 아닙니다.
- `high_quality` `agy` 경로의 크기 상한, Helium 임시 추정치, 잔존 검사 규칙은 [docs/high-quality-agy.md](docs/high-quality-agy.md)를 참고하세요.

## 실패했을 때 할 일

| 증상 | 할 일 |
|---|---|
| API 키 없음 또는 디스패처를 찾을 수 없음 | `.env.local`에 `GEMINI_API_KEY`를 넣고 Node.js와 second-opinion 플러그인을 확인하세요(또는 셸에서 `SECOND_OPINION_DISPATCH` 지정). |
| `agy` 승인 옵션 누락 | `--subscription-approval-text`와 ISO-8601 `--subscription-approved-at`을 넘기세요. 배치에서는 `--subscription-max-notes`도 필수입니다. |
| 하루 한도 또는 최대 편 수 초과 | 태평양 시간 자정 초기화를 기다리거나, `--approve-standard-fallback`으로 일반품질로 이어 가거나, 새 승인 배치의 최대 편 수를 조정하세요. |
| 차단된 벤더·모델 | API 경로를 쓰거나 effort 접미사(`-low`·`-medium`·`-high`·`-xhigh`)가 붙은 승인 `agy` Hydrogen·Helium 모델을 쓰세요. `--mode subscription`은 쓸 수 없습니다. |
| 사용량 조회 실패 | Antigravity 로그인·실행 상태와 `agy` CLI 사용량 조회 가능 여부를 확인한 뒤 다시 실행하세요. 사전 조회 실패 시 한도는 차감되지 않습니다. |
| 입력이 너무 큼(`agy` 경로) | 입력을 줄이거나 API 경로의 `high_quality`·`standard` 모드로 실행하세요. 세부 상한은 [docs/high-quality-agy.md](docs/high-quality-agy.md)를 보세요. |
| 종료 코드 3 또는 5 | 3은 합성할 음성·본문이 없다는 뜻입니다. 5는 Sipher 수집 오류 표시이므로 URL을 다시 수집한 뒤 실행하세요. |
| `"verified": false`로 저장됨 | `<노트>.run.json`에서 남은 지적이나 검수 슬롯 소진 사유를 먼저 확인하세요. |

## 개인정보와 안전

- 공개 자료나 전송 위험을 감수할 수 있는 자료만 입력하세요.
- API 키는 `.env.local`(Git 무시)에만 보관하고 명령어나 이슈에 붙여 넣지 마세요.
- 무료 기본 설정 밖의 유료·구독 경로를 추가할 때는 해당 제공자 약관과 한도를 먼저 확인하세요.
- 공개 배포판에는 내부 handoff, 벤치마크 입력·결과, 로컬 에이전트 설정, 테스트 fixture, 캐시 결과를 넣지 않습니다.

## 라이선스

MIT. [LICENSE](LICENSE)를 참고하세요.
