<!-- Language: Korean · [English](README.md) -->

# NoteFactory

> **현재 공개 버전: v0.1.9** ([CHANGELOG.md](CHANGELOG.md) 참고)

Sipher가 정규화한 JSON을 한국어 지식노트 Markdown으로 바꾸는 로컬 파이프라인입니다.

```text
URL / 파일 ── Sipher ──> 정규화 JSON ── NoteFactory ──> 지식노트
```

Sipher는 원문을 수집해 상태를 정직하게 라벨링합니다. NoteFactory는 그 자료를 학습 가능한 노트로 정리하고, 복사해 써야 할 정보를 보전하며, 원문 보전 검사 결과를 노트 옆 실행 기록(`<노트>.run.json`)에 남깁니다.

기본 모드(`high_quality`)는 무료 `Helium 20편 → Hydrogen 20편` API 풀(일 40편)을 먼저 쓰며, `--prefer-subscription`·40편 소진 후 이어가기·`HIGH_QUALITY_CRITIC_ROUTES`를 통해 승인된 Antigravity(`agy`) Hydrogen·Helium 구독 경로도 지원합니다. `high_quality` `agy` 세부 규칙·상한·기록 필드는 [docs/high-quality-agy.md](docs/high-quality-agy.md)에서 확인하세요.

## 할 수 있는 일

- Sipher 8-key 정규화 JSON을 파일 또는 stdin으로 읽습니다.
- `body_text`·`author_thread`와 캡션 없는 다중 슬라이드 원저자 `ocr_text` 카드뉴스를 writer → 결정적 검사 → critic → 조건부 repair 순서로 처리하며, 피인용 게시물은 분리하고 타인 댓글 OCR은 제외합니다.
- 기본 모드에서 1만 2천 자가 넘는 영상 전사를 구간별로 만든 뒤 주제별로 다시 묶습니다. 이 경로에서는 critic 지적을 진단으로만 남기고 같은 모델로 고쳐 쓰지 않습니다.
- URL과 역할 설명, 원문 번호 목록(글머리표 뒤에 붙은 번호 포함), 복사해 써야 하는 프롬프트·템플릿·코드를 보전합니다.
- Sipher가 `challenge`나 `failed`로 표시한 입력은 모델 호출 없이 `recollect.jsonl`에 따로 기록합니다.
- 노트 Markdown에는 메타데이터 주석을 넣지 않고, 출처·실행 경로·토큰 보고·`verified` 상태를 `<노트>.run.json`(볼트 대상은 볼트 밖 경로)에 저장합니다.
- `high_quality`(기본값)·`standard`(일반품질)·`subscription`(구독 — 지금은 Antigravity `agy` 구독만 열려 있으며 `Claude`·`Codex`·`Grok`는 잠금 유지) 세 모드를 제공합니다.
- `--vault`를 직접 주지 않으면 Obsidian/SecondBrain 볼트에 쓰지 않습니다.

## 하지 않는 일

- URL을 직접 수집하지 않습니다. 먼저 [Sipher](https://github.com/stepbyjason-lab/sipher)로 수집하거나 정규화된 JSON을 넣어야 합니다.
- 모든 문장과 사실 해석이 완벽하다는 보장은 하지 않습니다. `verified: true`는 원문 보전 검사를 통과했다는 뜻입니다.
- 공개 기본 설정에는 무료 Gemini와 선택적 OpenRouter 무료 경로만 들어 있습니다. 유료 경로 또는 승인된 구독 경로 추가는 사용자의 명시 선택입니다.
- 이 버전에서 `--mode subscription`은 Antigravity(`agy`) 구독만 열려 있으며, `Claude`·`Codex`·`Grok`는 모델을 부르기 전에 종료 코드 1로 멈춥니다.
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

### 1. 설치 (3벤더 공용 플러그인 또는 직접 clone)

NoteFactory는 단일 저장소에서 Claude Code·Codex·Antigravity 3벤더 공용 플러그인 구조를 제공합니다(훅·MCP 서버·에이전트 자동 켜짐 `0개`).

#### Claude Code

```text
# 설치
/plugin marketplace add stepbyjason-lab/notefactory
/plugin install notefactory@notefactory

# 업데이트
/plugin marketplace update notefactory
/plugin update notefactory@notefactory
```

- **업데이트 후**: 새 `<plugin-root>` 캐시 폴더에서 `scripts/setup.ps1`(Windows) 또는 `scripts/setup.sh`(macOS/Linux)를 다시 실행해 `<plugin-root>/.venv`와 의존성을 맞춥니다(Sipher와 같은 플러그인 내부 `.venv` 방식이며, 기존 `$NOTEFACTORY_HOME/.env.local`은 덮어쓰지 않고 보존됩니다).
- **확인**: `/skills`(스킬 목록)에 `notefactory`가 보이는지, 캐시 경로(`~/.claude/plugins/cache/notefactory/notefactory/<version>/VERSION`)가 `0.1.9`인지, `hooks/`·`hooks.json`·`.mcp.json`·`mcp_config.json`·`commands/`·`agents/`가 `0건`이고 `.claude-plugin/plugin.json`에 `"mcpServers": {}`가 있는지 확인한 뒤, 플러그인 루트에서 짧은 무료 노트 1편을 생성해 보세요(업데이트 시 `<version>/` 캐시 교체로 산출물·`recollect.jsonl`이 사라지지 않도록 `--out`은 플러그인 폴더 밖 절대 경로를 권장합니다).

#### Codex

```bash
# 설치
codex plugin marketplace add stepbyjason-lab/notefactory
codex plugin add notefactory@notefactory

# 업데이트
codex plugin marketplace upgrade notefactory
codex plugin add notefactory@notefactory
```

- **업데이트 후**: 새 `<plugin-root>` 캐시 폴더에서 `scripts/setup.ps1`(Windows) 또는 `scripts/setup.sh`(macOS/Linux)를 다시 실행해 `<plugin-root>/.venv`와 의존성을 맞춥니다(기존 `$NOTEFACTORY_HOME/.env.local`은 보존됩니다).
- **확인**: `codex plugin list --json`과 `~/.codex/plugins/cache/notefactory/notefactory/<version>/skills/notefactory/SKILL.md` 및 `VERSION`(`0.1.9`)을 확인하고, Codex 재시작 뒤 스킬 목록 노출·추가 hook `0건`·플러그인 루트에서 짧은 무료 노트 1편 생성을 확인하세요(`--out`은 플러그인 폴더 밖 절대 경로를 권장합니다).

#### Antigravity

```bash
# 설치 (Windows PowerShell은 ~/.gemini/config/plugins/notefactory 경로를 $HOME\.gemini\config\plugins\notefactory 로 사용)
git clone https://github.com/stepbyjason-lab/notefactory.git ~/.gemini/config/plugins/notefactory

# 업데이트
git -C ~/.gemini/config/plugins/notefactory pull --ff-only
```

*(또는 `agy plugin install https://github.com/stepbyjason-lab/notefactory` 사용 가능)*

- **업데이트 후**: `~/.gemini/config/plugins/notefactory`에서 `scripts/setup.ps1`(Windows) 또는 `scripts/setup.sh`(macOS/Linux)를 다시 실행합니다(기존 `.venv`는 재사용되며 의존성이 갱신되고, 기존 `$NOTEFACTORY_HOME/.env.local`은 보존됩니다).
- **확인**: 새 대화의 Available skills 목록에 `notefactory`가 노출되는지, `~/.gemini/config/plugins/notefactory/VERSION`이 `0.1.9`인지, 루트 `hooks.json`이 없는지(`0건`) 확인한 뒤 짧은 무료 노트 1편을 생성해 보세요(`--out`은 플러그인 폴더 밖 절대 경로를 권장합니다).

#### 직접 clone 및 Python 가상환경 준비

```bash
git clone https://github.com/stepbyjason-lab/notefactory.git
cd notefactory

# Windows PowerShell
scripts/setup.ps1

# macOS / Linux
scripts/setup.sh
```

설치 스크립트는 `<plugin-root>/.venv`(Sipher와 같은 플러그인 내부 방식, 재실행 시 기존 `.venv` 재사용)를 만들고 필요한 패키지를 설치합니다. 플러그인 폴더와 `$NOTEFACTORY_HOME`(기본 `~/.notefactory`) 둘 다에 `.env.local`이 없으면 `$NOTEFACTORY_HOME` 폴더를 만들고 `.env.example`을 **`$NOTEFACTORY_HOME/.env.local`**에 복사해 업데이트 후에도 설정이 유지되도록 합니다. 기존 `$NOTEFACTORY_HOME/.env.local`은 덮어쓰지 않고, 레거시 `<plugin-root>/.env.local`이 이미 있으면 삭제·덮어쓰기 없이 보존하며 `migrate_to_home.py` 이관 안내를 출력합니다. 두 파일이 동시에 존재하면 현재 레거시 `<plugin-root>/.env.local`이 우선 사용되므로, 두 파일을 수동으로 비교해 필요한 키를 `$NOTEFACTORY_HOME/.env.local`에 옮긴 뒤 레거시 파일을 정리하세요.

### 1-1. 데이터 영속성(`NOTEFACTORY_HOME`) 및 옛 설치 이관

Claude Code와 Codex는 플러그인을 업데이트할 때마다 새 `<version>/` 캐시 폴더를 만들기 때문에, 플러그인 폴더 안에 `.env.local`·상태 파일을 두면 업데이트 시 사라집니다.

- **영속 홈 경로**: `NOTEFACTORY_HOME` 환경변수(기본값: **`~/.notefactory`**).
- **`.env.local` 탐색 순서**: 명시 경로 → `<plugin-root>/.env.local`(기존 체크아웃 호환) → `$NOTEFACTORY_HOME/.env.local`.
- **한도·실행 기록 격리**: `NOTEFACTORY_QUOTA_STATE_PATH` / `NOTEFACTORY_RUNS_DIR`가 최우선이며, **`NOTEFACTORY_HOME`을 환경변수로 명시 설정**하면 `$NOTEFACTORY_HOME/quota_state.json` 및 `$NOTEFACTORY_HOME/runs/`를 사용합니다(미설정 시 기존 OS 기본값 `%LOCALAPPDATA%\NoteFactory` / `$XDG_STATE_HOME/notefactory` 유지).
- **옛 클론 안전 이관 (`scripts/migrate_to_home.py`)**:

```bash
# 1. 미리보기 (기본 --dry-run, 쓰기 0건)
python scripts/migrate_to_home.py --source "<옛-notefactory-클론>"

# 2. 실제 복사 (--execute, 원본 삭제/이동 없음, SHA-256 일치 확인, 비밀값 출력 0건)
python scripts/migrate_to_home.py --source "<옛-notefactory-클론>" --execute
```

- `--source`를 생략하면 기본 옛 설치 후보(`~/.claude/skills/notefactory/repo`, `~/.codex/skills/notefactory/repo`, `~/.gemini/config/skills/notefactory/repo`)를 탐색합니다.
- 대상 파일이 이미 있으면 `--force` 없이는 덮어쓰지 않고 건너뛰며, OS 기본 위치에 이미 있는 `quota_state.json`·`runs/`는 중복 복사하지 않습니다.
- **옛 클론 삭제 시점**: 플러그인 설치 → 이관 결과 `sha256_match=True` 확인 → 각 벤더 플러그인 경로에서 무료 노트 1편 생성 정상 확인을 **모두 마친 뒤에만** 옛 클론 폴더를 정리하세요.

### 2. 무료 기본 writer 설정

`$NOTEFACTORY_HOME/.env.local`(기본 `~/.notefactory/.env.local`, `scripts/setup.ps1`·`scripts/setup.sh`가 초기 생성)에 Gemini API 키를 넣습니다.

```dotenv
GEMINI_API_KEY=your_key_here
```

`standard`(일반품질) 모드 폴백 풀의 기본 무료 순서는 아래와 같으며, `.env.local`의 `WRITER_CANDIDATES`·`CRITIC_CANDIDATES`(콤마 구분)로 바꿀 수 있습니다.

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
# Windows (플러그인 캐시에서 실행 시 플러그인 폴더 밖 절대 경로 권장)
.venv\Scripts\python.exe note_pipe.py source.json --out notes_out

# macOS / Linux (플러그인 캐시에서 실행 시 플러그인 폴더 밖 절대 경로 권장)
.venv/bin/python note_pipe.py source.json --out notes_out
```

플러그인 `<version>/` 캐시 안에서 상대 `--out notes_out`을 쓰면 업데이트와 함께 산출물과 `recollect.jsonl`이 교체될 수 있으므로, 플러그인 폴더 밖 절대 경로(예: `"$HOME\notes_out"`, `"$HOME/notes_out"`) 지정을 권장합니다.

저장된 노트 경로가 출력됩니다. 검증 통과 여부는 옆 `<노트>.run.json`의 `"verified"`에서 확인하세요. 수리 후 비차단 retry 등급 지적만 남으면 `"verified": false`로 노트를 저장하고 종료 코드 0으로 끝납니다. 차단 실패는 종료 코드 1입니다.

`transcript_label=no_speech`이고 유효한 원저자 텍스트가 없으면 모델 호출 없이 종료 코드 3으로 끝납니다. Sipher가 `challenge`나 `failed`로 표시한 입력은 `recollect.jsonl`(`--recollect-list`로 경로 변경)에 기록하고 종료 코드 5로 끝납니다.

| 종료 코드 | 뜻 (`note_pipe.py`) |
|---|---|
| 0 | 노트 저장 완료(`verified`는 `.run.json` 확인), 또는 `--subscription-estimate-only` 미리보기 출력 |
| 1 | 처리 실패, 고품질 경로 누락·오류·차단, 승인 누락, 사용량 조회 실패, 입력 크기 초과, `b2` 전략 거부, 또는 잠긴 구독 벤더 |
| 2 | 잘못된 명령줄 인자 |
| 3 | 합성할 소스 없음 |
| 4 | 고품질 하루 한도 도달 및 일반품질 전환 미승인 |
| 5 | 입력을 다시 수집해야 함 |

`note_batch.py`는 실패·미검증 없음 `0`, 미검증 노트 있음·`b2` 전략 거부·잠긴 구독 벤더·시작 시 차단 경로나 `agy` 승인 누락 `1`, 실패 항목 있음 또는 잘못된 배치 옵션 `2`로 끝납니다. `recollect_required`·`deferred_quota`·`no_synthesis_source`는 `summary.json`에서 확인하세요.

## 생성 모드

| 모드 | 모델 | 비용 | 쓰는 방식 |
|---|---|---|---|
| `high_quality`(기본값) | 무료 `Helium 20편 → Hydrogen 20편` 자동 이어가기(총 40편), 기본 크리틱 체인 `3.8 Flash → 3.7 Flash → 3.6 Flash`(무료 `Helium`/`Hydrogen` 검사 제외), 재수정 전략 슬롯 기본값 `미지정`(`b2` 제외) | 무료 40편 우선 | 한 편에 한 번 쓰기(다회 수리/재검사 기본 비활성) |
| `standard`(일반품질) | `Flash 3.8 이하`(`3.8` 포함) 저품질 폴백 풀(`WRITER_CANDIDATES`·`CRITIC_CANDIDATES`) | 무료 경로 | 40편 소진 + 저품질 경고·승인 후 전환(노트에 `[저품질]` 경고 부착) |
| `subscription`(구독) | 지금은 Antigravity(`agy`, 기본 `Helium` 쓰기 + `Hydrogen` 검사) 구독만 열림; `Claude`·`Codex`·`Grok` 잠금 | 구독 한도 | 무료 40편 소진 뒤 이어가기 또는 `--prefer-subscription` |

`high_quality`는 `--provider`, `--model`, `--profile`, critic 옵션, 배치 `--providers`를 무시하며 다른 writer 모델로 폴백하지 않습니다.

### 고품질

기본 모드(`high_quality`)는 `.env.local`이 비어 있거나 `HIGH_QUALITY_WRITER_ROUTE`에 단일 라우트(`agy:` 포함)가 적혀 있어도 무료 `Helium 20편 → Hydrogen 20편` 풀을 먼저 소진합니다(형식 검사는 계속 수행). `HIGH_QUALITY_CRITIC_ROUTES`와 `NOTEFACTORY_CRITIC_MODEL_SLOT`을 비워 두면 확정 기본 크리틱 체인 **`gemini-3.8-flash → gemini-3.7-flash → gemini-3.6-flash`**(로컬 상한 각 20회/일이며, 공급자 무료 RPD 버킷 공유 시 조기 429로 하위 슬롯 전환·소진될 수 있음)를 사용하며, 다른 경로가 필요할 때만 `.env.local`에 지정하세요.

```dotenv
HIGH_QUALITY_WRITER_ROUTE=provider:model
HIGH_QUALITY_CRITIC_ROUTES=provider:model|cap=20,provider:model|cap=429
```

```bash
python note_pipe.py source.json --out notes_out --mode high_quality
```

- **하루 무료 한도:** 태평양 시간 자정 기준 무료 `Helium 20편 → Hydrogen 20편` 자동 이어가기(총 40편)이며 호출 직전에 차감합니다. `Helium` 20편 소진 시 묻지 않고 `Hydrogen` 20편으로 자동 이어갑니다. 40편이 모두 소진되면 안티(`agy`) 구독 승인 시 **`Helium` 쓰기 + `Hydrogen` 검사**(`gemini-helium` → `gemini-4-hydrogen-high`)로 이어가고, 구독이 없으면 **`Flash 3.8 이하(3.8 포함)` `[저품질]` 경고**와 사용자 승인 뒤에만 일반품질로 전환해 생성 노트에 `[저품질]` 경고 줄과 `.run.json`의 `low_quality_warning: true`를 붙입니다(`--approve-standard-fallback`으로 사전 승인, `--non-interactive`는 종료 코드 4). `note_batch.py`는 남은 항목을 `deferred_quota`로 기록하고 멈춥니다.
- **비-한도 런타임 자동 전환:** 기본 무료 `high_quality` 풀에서 `Helium`이 비-한도 런타임 오류(예: HTTP 5xx·타임아웃)로 실패하면 `Helium`을 당일 한도 소진으로 처리하지 않고 그 편만 `Hydrogen`으로 자동 전환하며, `<노트>.run.json`에 `writer_pool_switched`·`writer_pool_switch_reason`·`writer_pool_attempts`를 기록합니다. 설정·인증·입력·한도·모델 불일치 오류는 전환하지 않고 즉시 실패(fail-closed)합니다.
- **바로 구독 / 재수정 길:** 무료 한도가 남아 있어도 `--prefer-subscription`으로 바로 안티(`agy`) 구독 최고 품질 노트를 생성할 수 있습니다(기존 승인 가드 필수). 이미 만든 무료 노트가 품질에 미달하면 `--rework-note <노트.md>`와 `--rework-strategy b3|report_only`(`b2` 제외, `b1` 미구현)로 재작성하거나 검수 보고만 받을 수 있습니다.
- **기본 검사(크리틱) 체인·재수정 전략 슬롯:** `HIGH_QUALITY_CRITIC_ROUTES` / `NOTEFACTORY_CRITIC_MODEL_SLOT` 미설정 시 **`gemini-3.8-flash → gemini-3.7-flash → gemini-3.6-flash`**(다 쓰면 바로 아래 판, 로컬 상한 각 20회/일이며 공급자 무료 RPD 버킷 공유 시 조기 429로 하위 슬롯 전환·소진될 수 있음)를 사용합니다. **무료 `Helium`/`Hydrogen` 하루 몫은 쓰기 전용이며 검사 슬롯에서 차단됩니다.** 재수정 전략 슬롯(`NOTEFACTORY_REPAIR_STRATEGY`)의 기본값은 **`미지정`**이며, `b2` 동시 수정 방식은 결과 불량으로 모든 모드에서 거부됩니다.
- **추론 강도 표기:** `reasoning_effort_requested`는 무료·구독 모두 `"high"`이나, 현행 `second-opinion` request schema v1(무료 API)는 `reasoning_effort` 필드를 지원하지 않으므로 무료 API에서는 `reasoning_effort_status="unsupported_by_transport"`로 정직하게 기록하고(400 유발 임의 필드 미전송), `agy` `-high` 슬러그 경로는 `"applied_via_model_slug"`로 기록합니다.
- **Windows 앱 한도 분리 주의:** Windows 데스크톱 앱 안에서 한도 파일을 처음 만들면 일반 터미널과 횟수가 따로 세어질 수 있습니다. 하나로 세려면 OS 환경변수 `NOTEFACTORY_QUOTA_STATE_PATH`를 `%LOCALAPPDATA%` 밖으로 지정하세요.
- **검수 한도:** 왼쪽부터 시도합니다. 비-Lite 슬롯의 `cap=20`은 일일 상한, `cap=429`는 HTTP 429 응답 시 정지합니다(`cap=` 생략 시 비-Lite 앞 3슬롯은 일 20회, 이후는 429; `HIGH_QUALITY_CRITIC_DAILY_CAPS` 지정 가능). **`Flash-Lite` 계열은 `|cap=20` 또는 `HIGH_QUALITY_CRITIC_DAILY_CAPS=20`이 남아 있어도 무시하고 HTTP 429 응답 시 멈춥니다.**
- **모델 표기 정직성:** `agy` 영수증은 백엔드 실측 모델이 보고되지 않으므로 기록·화면에 **`「요청한 모델」`**로 표기합니다.
- **검사가 안 되거나 쓸 critic이 없으면:** 무료 `Flash-Lite`/`Gemma` 풀이 대신하지 않고 **노트를 버리지 않은 채** `"verified": false`로 저장하며 경고와 사유(`critic_status: "exhausted_no_fallback"`, `critic_exhausted_reason`)를 `.run.json`에 남깁니다.

### 고품질 모드에서 Antigravity 구독 사용하기

`--mode high_quality`에서는 effort 접미사(`-low`·`-medium`·`-high`·`-xhigh`)가 붙은 승인된 Antigravity(`agy`) **Hydrogen**·**Helium** 모델을 쓸 수 있습니다. 다른 구독 벤더와 모델은 모두 막혀 있습니다. 실행 전에는 남은 사용량을 조회하고 예상치를 `stderr`에 보여 줍니다.

`--prefer-subscription` 없이는 기본 `high_quality`에서 하루 무료 40편(`Helium 20편 → Hydrogen 20편`)을 소진하기 전까지 `agy:` writer(`HIGH_QUALITY_WRITER_ROUTE=agy:...`)가 쓰이지 않습니다(40편 소진 후 승인 옵션을 주면 `--subscription-vendor`/`--subscription-model`, 기본 `agy`/`gemini-helium` 쓰기 + `gemini-4-hydrogen-high` 검사로 이어갑니다). 반면 `HIGH_QUALITY_CRITIC_ROUTES`의 `agy:` 슬롯은 무료 한도가 남아 있어도 실행되며 승인 옵션과 사용량 조회가 즉시 적용됩니다. 무료 한도가 남아 있을 때 `agy` writer를 바로 쓰려면 `--prefer-subscription`(필요 시 `--subscription-model`)을 함께 지정하세요.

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

`--mode subscription`에서는 **지금 Antigravity(`agy`, 기본 `Helium` 쓰기 + `Hydrogen` 검사) 구독만 열려 있으며**, `Claude`·`Codex`·`Grok`는 잠겨 종료 코드 1로 차단됩니다. 무료 40편 한도가 남아 있어도 `--prefer-subscription`으로 바로 Antigravity(`agy`) 구독 모드를 쓸 수 있습니다. 기존 승인 가드(`--subscription-approval-text`, `--subscription-approved-at`, `--subscription-max-notes`)는 그대로 필수입니다.

## 자주 쓰는 명령

```bash
# writer 고정 (폴백 없음; 기본 high_quality에서는 무시되므로 --mode standard 필요)
python note_pipe.py source.json --out notes_out --mode standard --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback

# writer와 critic 모두 고정 (--mode standard 필요)
python note_pipe.py source.json --out notes_out --mode standard --provider gemini --model gemini-3.5-flash-lite --no-writer-fallback --critic-provider gemini --critic-model gemma-4-31b-it --no-critic-fallback

# 빠른 경량 경로 (합성 + 검사 + 조건부 수리; --mode standard 필요)
python note_pipe.py source.json --out notes_out --mode standard --profile light

# 모델 호출 없이 배치 파일명·종류·중복 미리 점검
python note_batch.py --queue queue.jsonl --dry-run --out dry_run_out
```

전체 옵션은 `python note_pipe.py --help`로 확인하세요. 기본 출력 경로는 `--out`이며, 선택 사항인 `--vault`는 로컬 Obsidian 볼트 인박스에 직접 저장할 때 환경변수 또는 `$NOTEFACTORY_HOME/.env.local`에 `NOTEFACTORY_VAULT_INBOX`(또는 `NOTEFACTORY_VAULT_ROOT`)를 설정해 사용합니다.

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
| API 키 없음 또는 디스패처를 찾을 수 없음 | `$NOTEFACTORY_HOME/.env.local`(기본 `~/.notefactory/.env.local`)에 `GEMINI_API_KEY`를 넣고 Node.js와 second-opinion 플러그인을 확인하세요(또는 셸에서 `SECOND_OPINION_DISPATCH` 지정). |
| `agy` 승인 옵션 누락 | `--subscription-approval-text`와 ISO-8601 `--subscription-approved-at`을 넘기세요. 배치에서는 `--subscription-max-notes`도 필수입니다. |
| 하루 한도 또는 최대 편 수 초과 | 태평양 시간 자정 초기화를 기다리거나, `--approve-standard-fallback`으로 일반품질로 이어 가거나, 새 승인 배치의 최대 편 수를 조정하세요. |
| 차단된 벤더·모델 | API 경로를 쓰거나 승인된 `agy` Hydrogen·Helium 모델(effort 접미사 `-low`·`-medium`·`-high`·`-xhigh`)을 쓰세요. `--mode subscription`은 지금 Antigravity(`agy`)만 열려 있으며 `Claude`·`Codex`·`Grok`는 잠금(종료 코드 1) 상태입니다. |
| 사용량 조회 실패 | Antigravity 로그인·실행 상태와 `agy` CLI 사용량 조회 가능 여부를 확인한 뒤 다시 실행하세요. 사전 조회 실패 시 한도는 차감되지 않습니다. |
| 입력이 너무 큼(`agy` 경로) | 입력을 줄이거나 API 경로의 `high_quality`·`standard` 모드로 실행하세요. 세부 상한은 [docs/high-quality-agy.md](docs/high-quality-agy.md)를 보세요. |
| 종료 코드 3 또는 5 | 3은 합성할 음성·본문이 없다는 뜻입니다. 5는 Sipher 수집 오류 표시이므로 URL을 다시 수집한 뒤 실행하세요. |
| `"verified": false`로 저장됨 | `<노트>.run.json`에서 남은 지적이나 검수 슬롯 소진 사유를 먼저 확인하세요. |

## 개인정보와 안전

- 공개 자료나 전송 위험을 감수할 수 있는 자료만 입력하세요.
- API 키는 `$NOTEFACTORY_HOME/.env.local`(기본 `~/.notefactory/.env.local`; 레거시 `<plugin-root>/.env.local`은 Git 무시)에만 보관하고 명령어나 이슈에 붙여 넣지 마세요.
- 무료 기본 설정 밖의 유료·구독 경로를 추가할 때는 해당 제공자 약관과 한도를 먼저 확인하세요.
- 공개 배포판에는 내부 handoff, 벤치마크 입력·결과, 로컬 에이전트 설정, 테스트 fixture, 캐시 결과를 넣지 않습니다.

## 라이선스

MIT. [LICENSE](LICENSE)를 참고하세요.
