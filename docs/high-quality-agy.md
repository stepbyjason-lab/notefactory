<!-- Language: Korean · English technical identifiers kept alongside -->

# 고품질 모드 Antigravity(`agy`) 구독 경로 기술 명세

> **현재 공개 버전: v0.1.9**
>
> 사용자 설명서([README.ko.md](../README.ko.md) · [README.md](../README.md))에서 분리한 내부 규칙·상수·가드·기록 필드·오류 코드 정본입니다.

## 1. 개요 및 모드 잠금 정책

- `--mode subscription`은 벤더별 잠금(`SUBSCRIPTION_VENDOR_LOCKS`)으로 제어합니다. **지금은 Antigravity(`agy`, 기본 `gemini-helium` 쓰기 + `gemini-4-hydrogen-high` 교차 검사) 구독만 열려 있으며**, `claude`·`codex`·`grok`는 잠겨 호출 `0회`·종료 코드 `1`로 차단됩니다(환경변수·옵션·토글 우회 불가).
- 기본 모드(`--mode` 미지정 또는 `high_quality`)는 `.env.local`에 `agy`가 적혀 있어도 무료 API `Helium 20편 → Hydrogen 20편` 자동 이어가기(총 `40편`)를 먼저 사용합니다. 무료 한도가 남아 있을 때 바로 구독으로 만들려면 `--prefer-subscription`을 지정합니다(기존 승인 가드 필수).
- 무료·구독 `Helium`·`Hydrogen`은 크리틱 슬롯만 제외하고 지시문·추론 강도 요청값(`reasoning_effort_requested="high"`)·절차(`plan=False`, 한 편에 한 번 쓰기 `repair_budget=0`, 다회 수리/재검사 기본 비활성)·합격 기준을 `build_unified_helium_hydrogen_harness_options` 한 벌로 공유합니다. 단, 현행 `second-opinion` request schema v1(무료 API)는 `reasoning_effort` 필드를 지원하지 않으므로 무료 API에서는 `reasoning_effort_status="unsupported_by_transport"`로 기록하고(임의 필드 미전송), `agy` `-high` 슬러그 경로는 `"applied_via_model_slug"`로 기록합니다.
- 기본 검사(크리틱) 체인은 `HIGH_QUALITY_CRITIC_ROUTES` / `NOTEFACTORY_CRITIC_MODEL_SLOT` 미설정 시 **`gemini-3.8-flash → gemini-3.7-flash → gemini-3.6-flash`**(로컬 상한 각 20회/일이며, 공급자 무료 RPD 버킷 공유 시 조기 429로 하위 슬롯 전환·소진될 수 있음)를 사용합니다. **무료 `Helium`/`Hydrogen` 하루 몫은 쓰기 전용이며 검사 슬롯에서 차단됩니다**(단, `agy:` 구독 경로는 교차 검사 허용). 검사 전 슬롯이 503·타임아웃·한도 소진 등으로 실패하면 노트를 버리지 않고 보존하며 `verified=False`와 사유(`critic_status="exhausted_no_fallback"`, `critic_exhausted_reason`)를 `.run.json`에 남깁니다. 재수정 전략(`NOTEFACTORY_REPAIR_STRATEGY`) 슬롯의 기본값은 **`미지정`**이며, `b2` 동시 수정 방식은 결과 불량으로 전 모드에서 거부됩니다. `Flash-Lite` 검수 슬롯은 `|cap=20` 또는 `HIGH_QUALITY_CRITIC_DAILY_CAPS=20`이 남아 있어도 무시하고 HTTP 429 응답 시 멈춥니다.
- 무료 40편 소진 뒤 구독 없이 `Flash 3.8 이하`로 전환 승인한 노트는 헤더 아래 `[저품질]` 경고 줄과 `.run.json`의 `low_quality_warning: true`, `low_quality_reason: "free_high_quality_40_exhausted_flash_fallback"`을 기록합니다.
- `agy` 영수증은 백엔드 실측 모델명이 미보고(`model_reported="none"`)이므로 기록(`model_label_kind="requested"`, `model_display_label="요청한 모델: <model>"`)과 출력에서 **`「요청한 모델」`**로 표기합니다.

## 2. 허용 모델 정규식 및 제외 대상 모델 목록

### 2.1 허용 `agy` 모델 패턴

- `is_high_quality_allowed_agy_route(provider, model)`는 `provider`가 정확히 `agy`이고 `model`(소문자 정규화)이 아래 정규식에 전체 일치하며 제외 대상 토큰을 포함하지 않을 때만 `True`를 반환합니다.
  - 허용 정규식(`_HIGH_QUALITY_AGY_ALLOWED_MODEL_RE`):
    ```regex
    ^gemini-(?:\d+-hydrogen|helium)-(?:low|medium|high|xhigh)$
    ```
  - Hydrogen은 버전 숫자 접두사(`\d+-hydrogen`)가 필요하며(예: `gemini-4-hydrogen-high`), Helium은 `gemini-helium-<effort>` 형식입니다.
- effort 접미사 정규식(`_AGY_EFFORT_SUFFIX_RE`): `-(?:low|medium|high|xhigh)$`.
  - `_call_subscription_dispatcher`는 이미 effort 접미사가 붙은 `agy` 모델 슬러그에 기본값 `-medium`을 중복 부착하지 않습니다.

### 2.2 차단 벤더·별칭 및 제외 대상 토큰 (9종)

- 차단 구독 벤더(`SUBSCRIPTION_VENDORS`): `codex`, `agy`, `claude`, `grok`
- 차단 별칭(`SUBSCRIPTION_VENDOR_ALIASES`): `antigravity`
  - `agy`만 위 허용 정규식 통과 모델에 한해 `high_quality`에서 예외적으로 허용됩니다. `codex`, `claude`, `grok`, `antigravity` 별칭, 허용 정규식 밖 `agy` 모델은 호출 `0회`·일일 한도 미차감으로 종료 코드 `1`로 거부됩니다.
- 제외 대상 토큰 9종(`PERMANENTLY_EXCLUDED_MODEL_TOKENS`): `sonnet`, `opus`, `fable`, `terra`, `sol`, `carbon`, `neon`, `ultra`, `pro`.
  - 이 토큰 중 하나라도 모델 문자열(소문자)에 부분 일치하면 환경변수로도 우회할 수 없이 거부됩니다.
- `note_batch.py`는 배치 실행 시작 시(`--dry-run` 이후, 항목 호출 전) `raw_high_quality_env_has_subscription_route`로 `HIGH_QUALITY_*` 원시 값에 구독 벤더·별칭이 섞였는지 직접 확인해 파싱 실패 여부와 무관하게 종료 코드 `1`로 멈춥니다.

## 3. 승인 옵션 및 최대 편 수 검증

`HIGH_QUALITY_WRITER_ROUTE` 또는 `HIGH_QUALITY_CRITIC_ROUTES`에 허용된 `agy` 모델이 하나라도 포함되면 실행 전에 아래 검증을 통과해야 합니다(미충족 시 호출 `0회`·종료 코드 `1`).

| 옵션 | 단건 (`note_pipe.py`) | 배치 (`note_batch.py`) | 규칙 |
|---|---|---|---|
| `--subscription-approval-text` | 필수 | 필수 | 비어 있지 않은 승인 문구 |
| `--subscription-approved-at` | 필수 | 필수 | ISO-8601 시각(`Z` 또는 오프셋 허용) |
| `--subscription-approved-vendor` | 선택 | 선택 | 지정 시 `agy`와 일치해야 함 |
| `--subscription-approved-model` | 선택 | 선택 | 지정 시 각 실행 `agy` 모델과 일치해야 함. writer와 critic이 서로 다른 `agy` 모델이면 단일 모델 고정 시 불일치로 실패 |
| `--subscription-max-notes` | 선택(기본 `1`) | 필수 | 1 이상의 정수. 배치 누락 시 항목 호출 전 종료 코드 `1` |
| `--subscription-estimate-only` | 선택(단독 미리보기) | 미지원 | 단건에서 예상치·현재 잔여량만 출력하고 호출 `0회`·한도 미차감으로 종료 코드 `0`. 배치에 전달하면 인자 파싱 오류(종료 코드 `2`) |

배치 최대 편 수 집행 규칙:

- 실제 호출(`pipe_exit_code is not None`)이 이뤄졌고 결과가 `no_synthesis_source`·`recollect_required`가 아닌 항목만 편 수에 포함합니다.
- 지정한 `--subscription-max-notes`에 도달하면 남은 항목은 추가 호출 `0회`로 `hard_failure`(`error_kind="subscription_max_notes_exceeded"`)로 기록하고 종료 코드 `2`로 마칩니다.

## 4. 실시간 사용량 조회·폴백 규칙 및 예상치 산식

### 4.1 잔여량 조회 및 폴백

- `agy` 경로는 한도 차감과 호출 전에 `fetch_subscription_vendor_usage("agy")`로 실시간 잔여량을 먼저 조회합니다.
- 1순위: `tools/vendor_usage.py::snapshot_usage()`의 `providers.antigravity.groups.gemini.windows`(`seven`, `five`).
- 2순위(제한 폴백): 1순위 실패 사유가 `local_rpc_unavailable` 또는 `auth_error`일 때만 `%LOCALAPPDATA%/agy/bin/agy.exe usage --json` 단독 안전 폴백을 실행합니다.
- 사전 조회 실패: fail-closed로 호출 `0회`·한도 미차감·종료 코드 `1` 정지.
- 사후 조회 실패: 완료된 노트는 그대로 보존하고 `usage_comparison`의 실제 주간 감소량을 미측정으로 남깁니다.

### 4.2 사전 예상치 산식 및 임시 준용

`estimate_single_note` / `estimate_subscription_run` / `format_subscription_estimate`는 아래 Hydrogen 실측 기반 추정 계수(`_AGY_HYDROGEN_ESTIMATION`)를 사용합니다.

| 계수 | 값 | 의미 |
|---|---|---|
| `in_base` | `24,600.0` | 호출당 기본 입력 토큰 |
| `in_per_char` | `0.63` | 입력 문자당 추가 입력 토큰 |
| `out_base` | `1,900.0` | 기본 출력 토큰 |
| `out_per_char` | `0.125` | 입력 문자당 추가 출력 토큰 |
| `out_cap` | `14,000` | writer 출력 토큰 상한 |
| `sec_base` | `13.0` | 기본 소요 시간(초) |
| `sec_per_char` | `0.00053` | 입력 문자당 소요 시간(초) |
| `weekly_pct_per_100k_weighted` | `0.04` | 가중 토큰 10만당 주간 창(7일 100%) 감소(%p) |
| `dispatch_overhead_sec` | `3.0` | 디스패처 오버헤드(초) |
| `output_weight` | `4.0` | 가중 토큰 산정 시 출력 가중치(`in + 4 × out`) |

- **Helium 임시 준용:** `build_agy_high_quality_estimation_spec`은 별도 Helium 실측 계수를 확보하기 전까지 `_AGY_HYDROGEN_ESTIMATION`을 임시 준용하며, 명세의 `notes`에 이 사실을 기록합니다.
- **검수 호출 수 가정:**
  - 원문 `> 100,000` UTF-8 B: 최대 `4`회(장문 분할 상한 기준).
  - 원문 `<= 100,000` UTF-8 B: `agy`는 `2`회(노트 `>= 14,000`자 2분할 대응), 타 벤더는 `1`회.
  - writer가 API이고 critic 슬롯만 `agy`일 때는 `include_writer=False`로 검수 전용 예상치를 산출합니다.
  - writer와 critic이 모두 `agy`이고 서로 다른 모델이면 writer와 각 critic 슬롯을 따로 계산하고, writer + 첫 `agy` critic 슬롯 합산치를 대표값으로 출력합니다.
- **조건부 1회 수리 상한:** `include_writer=True`이고 `agy` writer이며 검수 정책이 `none`이 아니면, 검증 실패 시 최대 1회 수리 추가 상한(`conditional_repair_max_tokens`, `conditional_repair_max_weekly_drop_pct`)을 별도로 병기합니다.
- 주간 감소 예상치가 `0.1%p` 미만이면 벤더 표시 해상도 미만일 수 있다는 안내를 덧붙입니다.

## 5. 용량·컨텍스트 가드 (`agy` CLI 전용 경로)

- 고품질 `agy` 경로는 로컬 Cascade RPC가 아니라 `second-opinion` CLI 디스패처로만 실행됩니다. `brief.md`는 명시적 LF(`newline="\n"`)로 기록합니다.
- 조립 브리프 형식(`compose_subscription_brief_text`):
  ```text
  <system>
  {system_prompt}
  </system>

  <user>
  {user_prompt}
  </user>
  ```
- 안전 상한(`_assert_agy_hq_cli_brief_within_limit`):
  - UTF-8 바이트 상한(`AG_CASCADE_THRESHOLD_BYTES`): `180,000` B. 초과 시 즉시 `SubscriptionInputTooLargeError`(종료 코드 `1`).
  - `agy` 모델 컨텍스트 상한(`AG_HYDROGEN_CONTEXT_LIMIT_TOKENS`): `1,000,000` tokens.
  - 시스템·출력 예약분(`AG_CONTEXT_RESERVE_TOKENS`): `65,536` tokens → 허용 입력 상한(`AG_MAX_INPUT_TOKENS`) `934,464` tokens.
  - 토큰 환산(`AG_BYTES_PER_TOKEN_FACTOR`): `3.0 B/tok`, `maxTokensPerUserInputStep = max(64,000, ceil(brief_bytes / 3.0) + 4,096)`.
  - 참고: `--mode subscription` 레지스트리에 정의된 `codex`(`475,000`, 예약 `32,768`; 잠금)·`claude`(`200,000`, 예약 `16,384`; 잠금) 기본값은 잠금 해제 전에는 호출할 수 없습니다.
- 검사 시점:
  1. 사용량 조회·한도 차감 전: writer 브리프와 critic 최소 브리프 사전 검사.
  2. 각 critic 슬롯 호출 직전: 실제 `source_text` + `note`가 결합된 브리프 재검사.
  3. writer 및 조건부 repair 발송 직전: 최종 조립 브리프 재검사.
- 어느 지점에서든 초과하면 fail-closed로 종료 코드 `1`로 멈춥니다.

## 6. 일일 한도·상태 파일 원자 저장 및 Windows 재시도

- **초기화 기준:** 태평양 시간(`America/Los_Angeles`) 자정. Windows에서 `tzdata`가 없어도 표준 라이브러리로 미국 현행 DST 규칙(3월 둘째 일요일 02:00 PST ~ 11월 첫째 일요일 02:00 PDT)을 직접 계산합니다.
- **writer 한도:** 하루 `20`회(`HIGH_QUALITY_WRITER_DAILY_LIMIT`). 실패·타임아웃·수리도 실제 요청이므로 호출 직전에 선차감(`+1`)합니다.
- **critic 슬롯 상한:** 왼쪽부터 순차 시도합니다.
  - 인라인 `|cap=20` → 당일 `20`회까지 사용.
  - 인라인 `|cap=429` → HTTP 429 / rate-limit 감지 시 당일 소진 처리.
  - `HIGH_QUALITY_CRITIC_DAILY_CAPS`(예: `20,20,429`)로 인라인 생략 슬롯 상한 지정 가능.
  - 둘 다 생략하면 **Flash-Lite** 계열은 `http_429`(남아 있는 `|cap=20`·`HIGH_QUALITY_CRITIC_DAILY_CAPS=20` 무시), 비-Lite 슬롯은 앞의 3개만 `daily` 20회이고 4번째 이후는 `http_429`.
- **수리 생략 보존:** `agy` writer 수리 직전에 하루 한도가 소진되었거나 쓸 critic 슬롯이 없으면 `RepairSkippedError`로 수리를 건너뛰고 초안 노트를 보존합니다(`critic_status="report_only_quota_exhausted"`, `verified=false`).
- **상태 파일 경로:** `%LOCALAPPDATA%/NoteFactory/quota_state.json`(POSIX: `$XDG_STATE_HOME/notefactory/quota_state.json` 또는 `~/.local/state/notefactory/quota_state.json`, 환경변수 `NOTEFACTORY_QUOTA_STATE_PATH`로 재지정).
- **원자 저장·Windows 재시도·교차 경계(`EXDEV` / `WinError 17`) 폴백:** 임시 파일에 Pure LF UTF-8 JSON을 `fsync` 후 `os.replace()`로 교체하며, Windows 일시적 `PermissionError`(`winerror` `None`·`5`·`32`)는 `(0.02, 0.04, 0.08, 0.16)`초 간격으로 최대 `4`회 재시도합니다. 드라이브·앱 가상화 경계로 `EXDEV`/`WinError 17`이 발생하면 신규 파일은 배타 생성·검증, 기존 파일은 `.bak` 백업·검증과 폴백 교체(실패 시 복원, 복원 실패 시 백업 실재 시에만 보존 경로 안내)로 처리합니다.
- **손상·비정상 한도 파일 차단:** 파일이 없을 때(`FileNotFoundError`)와 유효한 과거 태평양 날짜일 때만 `0회`로 초기화하며, 읽기/JSON/UTF-8 오류, 스키마·필수 카운터 키 누락, 미래·달력 무효·전각 날짜는 `0회` 리셋 없이 fail-closed 오류로 멈춥니다.
- **Windows 앱 한도 분리 주의:** Windows 데스크톱 앱 안에서 한도 파일을 처음 만들면 일반 터미널과 횟수가 따로 세어질 수 있습니다. 하나로 세려면 OS 환경변수 `NOTEFACTORY_QUOTA_STATE_PATH`를 `%LOCALAPPDATA%` 밖으로 지정하십시오.

## 7. 장문 분할 검수 기준 (`resolve_critic_split_plan`)

고품질 모드는 노트와 원문 크기에 따라 검수 요청을 구간별로 나눠 실행합니다(최대 4구간, 단일 섹션 분할 최소 기준 `6,000`자).

| 우선순위 | 조건 | 최대 슬라이스 수 | 사유 코드 |
|---|---|---|---|
| 1 | 원문 `> 100,000` B **그리고** 노트 `>= 14,000`자 | `4` | `long_note_4slice` |
| 2 | 원문 `> 150,000` B | `3` | `source_bytes_3slice` |
| 3 | (원문 `> 100,000` B **그리고** 노트 `>= 10,000`자) **또는** 노트 `>= 14,000`자 | `2` | `long_note_2slice` |
| 4 | 그 외 | `1` | `none` |

## 8. 수리 후 잔존 검사와 `.run.json` 세부 기록 필드

### 8.1 결정적 잔존 검사 (`detect_post_repair_residual_claims` · `classify_post_repair_residual`)

- 검사 4축:
  1. `absent_phrase`: `evidence`의 원문 부재 절에 인용된(또는 `claim`의 비병기 괄호 속) 미존재 구문 잔존.
  2. `absent_token`: 숫자 미포함 명사형 금지 구문의 실질 토큰이 원문에 0회 등장하는데 노트에 잔존.
  3. `absent_cooccurrence`: 숫자 미포함 복합 금지 구문의 인접 토큰 쌍이 원문에서 근접 공기하지 않는데 동일 줄에 근접 공기.
  4. `verbatim_claim_unchanged`: 길이 24자 이상의 지적 `claim` 원문이 수리 노트에 그대로 잔존.
- `safe_advisory_only=True`: 실제 수리에 투입된 비-STT 권고 지적(`advisory_uncertain_findings`)에 대해서는 `verbatim_claim_unchanged`와, 표기 병기 괄호가 없는 `claim`의 `absent_phrase`만 선택 검사합니다.
- 정규화(`_normalize_residual_ws`): `<br>` 태그와 어절 구분 기호(`·•/—–()[]`)는 공백으로 치환하고 인라인 HTML·강조/따옴표를 제거해 어절 경계를 유지합니다. 길이 `3`자 이하 짧은 단일 토큰은 `_single_token_matches_contiguous`로 교차 어절 오탐을 막습니다.
- 확정 vs 의심 분류(삭제하지 않고 등급만 분리):
  - **확정(`confirmed` → `post_repair_residual`, `retry` 등급, 검증 차단):** 지적 원문이 줄에 그대로 남아 있거나 아래 의심 조건에 해당하지 않는 항목.
  - **의심(`suspect` → `post_repair_residual_suspect`, `flag` 등급, 비차단 참고):**
    - 미수리 원문이 줄에 없고 괄호 밖 문장 끝이 `미명시`·`미확인`·`미기재` 부재 종결인 경우(`가능성`·`추정`이 함께 있으면 확정 유지).
    - **S1:** `body` 구간의 `absent_cooccurrence`(`heading`/`summary`는 확정 유지).
    - **S2:** `body`/`caveat`의 단일 어절 `absent_phrase`가 `claim`에서 용언 어미가 붙은 어간 조각으로만 나타나고 국소 절에 다른 핵심 토큰 중복이 0개.
    - **S3:** `body`/`caveat`의 `absent_token` 또는 단일 어절 `absent_phrase`가 항목명 자리가 아니고 국소 절 핵심 토큰 중복이 0개이거나, 동일 부재 절의 다어절 인용구 속 동반 토큰이 제거된 경우.

### 8.2 `.run.json` 주요 필드

| 필드 | 값 / 설명 |
|---|---|
| `generation_mode` | `standard`, `high_quality` 등 실행 모드 |
| `paid_fallback_policy` | 고품질 `agy` 승인 실행 시 `explicit_high_quality_agy_approved`, 그 외 `disabled` |
| `subscription_approval` | `approved`, `vendor`, `model`, `models`(전체 사용 `agy` 모델 목록), `max_notes`, `approval_text`, `approved_at`, `critic_policy` |
| `diagnostics.usage_comparison` | 사전 예상치 대 실사용량·실제 주간 감소(%p)·경과 시간 대조 |
| `diagnostics.repair_iterations[].post_repair_residual_count` | 수리 후 확정 잔존 건수(차단) |
| `diagnostics.repair_iterations[].post_repair_residual_suspect_count` | 수리 후 비차단 의심 잔존 건수(`flag` 등급) |
| `critic_status` | `completed`, `completed_with_uncertain_warning`, `repaired`, `exhausted_no_fallback`, `report_only_quota_exhausted` |
| `critic_disposition` | `grounded_filter_clean`, `grounded_filter_uncertain_warning`, `grounded_repair_1shot`, `report_only` |
| `critic_exhausted_reason` | (`diagnostics`) 고품질/구독 검수 전 슬롯 실패·소진 사유 |
| `low_quality_warning` | 무료 40편 소진 후 `Flash 3.8 이하` 전환 승인 시 `true` |
| `low_quality_reason` | `free_high_quality_40_exhausted_flash_fallback` |
| `blocking_failure` | 차단 실패(`verified: false`, 종료 코드 `1`) 발생 시 사유 |
| `stt_normalizations` | writer가 문맥으로 교정했다고 보고한 전사 오표기 쌍 |

## 9. 프롬프트 강화 규칙 및 알려진 한계

### 9.1 프롬프트 강화 요약 (전사·`text_post` 합성·검수·수리)

- 근거 없는 티어·등급·프로그램·시스템·수수료 명칭(괄호 밖 포함) 및 추측한 공식 영문 약어·티커·코드 생성 금지.
- 직전 질의응답 맥락, 부분집합 한정(`~중에`, `일부`, `예시로`), 빈도 완화 단서(`~까지는 아니고`, `가끔`) 보존.
- 서로 다른 기간과 빈도·수량 진술을 `A(B)` 괄호로 압축 병기하거나 현재 상태 수치와 변동 원인 문장을 병합하지 않음.
- 인접 항목을 수치 대상 목록에 잘못 붙이지 않음.
- 수리 시 정확한 인접 조건 과삭제를 막고, `[보조 수리 권고]`에서 채택한 수치 조합·범위 교정은 소제목·요약·유의사항까지 동기화.
- 원문 번호 보전 정규식(`_NOTE_NUMBERED_ITEM_RE`)은 글머리표 뒤 번호 목록(`- 1.`, `* 2)`, `+ 3.`)도 인식합니다.

### 9.2 알려진 한계

- 잔존 검사는 괄호 밖 문장 끝이 `미명시`·`미확인`·`미기재`로 끝나는 재작성 문장(`가능성`·`추정` 제외)과 국소 절 중복 없는 파생 단일 어절·본문 미공기를 검증 차단 대신 비차단 `post_repair_residual_suspect`로만 남깁니다.
- 프롬프트 강화만으로 의미 오차나 압축 왜곡을 0으로 보장할 수는 없습니다. 긴 전사 자료에서는 금액·이름·「아마 안 될 것」 같은 유보 표현이 전사 오류나 압축 때문에 달라질 수 있으므로 중요한 수치는 원본 시각으로 직접 대조해야 합니다.
- 고품질 `agy` 경로는 CLI 디스패처 전용이므로 조립 브리프가 `180,000` UTF-8 B 또는 모델 컨텍스트 상한을 넘으면 종료 코드 `1`로 멈춥니다.
- Helium 사전 예상치는 실측 계수 확보 전까지 Hydrogen 계수를 임시 준용합니다.
- writer와 critic이 서로 다른 `agy` 모델이면 `--subscription-approved-model`로 단일 모델을 고정할 때 검증이 실패합니다.
- `--subscription-estimate-only`는 단건 `note_pipe.py` 전용입니다.
- **Windows 앱 한도 파일 분리 가능성:** 한도 파일을 앱 안에서 처음 만들면 터미널과 횟수가 따로 세어질 수 있습니다. 하나로 세려면 OS 환경변수 `NOTEFACTORY_QUOTA_STATE_PATH`를 `%LOCALAPPDATA%` 밖으로 지정하십시오. 교차 경계 폴백 중 강제 종료(`SIGKILL`/정전)되면 대상 파일이 반쪽 상태로 남을 수 있으나 직전 검증된 `.bak`이 남고 다음 읽기는 fail-closed로 차단됩니다.

## 10. 종료 코드 및 주요 오류 코드

### 10.1 단건 (`note_pipe.py`) · 배치 (`note_batch.py`) 종료 코드

| 도구 | 코드 | 의미 |
|---|---|---|
| `note_pipe.py` | `0` | 노트 저장 완료(검증 여부는 `.run.json`의 `verified` 확인), 또는 `--subscription-estimate-only` 미리보기 출력 완료 |
| `note_pipe.py` | `1` | 처리 실패, 고품질 경로 누락/오류, 차단된 벤더·모델, 승인 누락·불일치, 사용량 조회 실패, `180,000` B·컨텍스트 상한 초과, `--mode subscription` 잠금 |
| `note_pipe.py` | `2` | 잘못된 CLI 인자 |
| `note_pipe.py` | `3` | 합성할 소스 없음(`no_speech` 및 유효 원저자 텍스트 부재) |
| `note_pipe.py` | `4` | 무료 고품질 기본 40편(`Helium 20 + Hydrogen 20`) 소진 후 `Flash 3.8 이하` 저품질 경고 미승인/비대화형 |
| `note_pipe.py` | `5` | 재수집 필요(`challenge`/`failed`, `recollect.jsonl` 기록) |
| `note_batch.py` | `0` | 실패·미검증 항목 없음 |
| `note_batch.py` | `1` | 미검증 노트 존재, `--mode subscription` 잠금(`--dry-run` 포함), 시작 시 차단 경로 또는 `agy` 승인·`--subscription-max-notes` 누락 |
| `note_batch.py` | `2` | 실패 항목 존재(최대 편 수 초과 포함) 또는 잘못된 배치 설정(`--subscription-estimate-only` 전달 포함) |

`note_batch.py`에서 `recollect_required`, `deferred_quota`, `no_synthesis_source`는 종료 코드를 올리지 않으므로 `summary.json`에서 확인합니다.

### 10.2 주요 내부 오류·상태 코드

| 코드 | 발생 위치 | 동작 |
|---|---|---|
| `local_rpc_unavailable` | 사용량 조회 | `agy.exe usage --json` 단독 안전 폴백 허용 |
| `auth_error` | 사용량 조회 | `agy.exe usage --json` 단독 안전 폴백 허용 |
| `subscription_max_notes_exceeded` | 배치 최대 편 수 초과 | 남은 항목 추가 호출 `0회`, `hard_failure` 기록(종료 코드 `2`) |
| `exhausted_no_fallback` | 고품질 critic 전 슬롯 소진/실패 | 무료 풀 미대체, 노트 저장(`verified: false`) |
| `report_only_quota_exhausted` | `agy` writer 수리 직전 한도 소진 | 수리 생략 후 초안 보존(`verified: false`) |
