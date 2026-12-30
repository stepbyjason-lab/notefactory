"""note_batch.py — sipher fetch → note_pipe.py 배치 실행 러너.

경계(제3 저장소 직접 import 금지):
이 모듈은 `sipher`를 import하지 않는다. fetch는 외부 command(기본
`python -m core fetch {url} --json --with-transcript`, `--fetch-cmd`로
오버라이드 가능)를 subprocess로 실행해 stdout의 8-key JSON만 소비한다.

## 책임 분리

- **단건 처리는 `note_pipe.py`에 위임한다.** 이 모듈은 그 CLI를 subprocess로
  호출해 기존 exit code 계약(§8 forbidden — 단건 semantic 변경 금지)을
  그대로 재사용한다.
- **이 모듈의 책임**: orchestration(URL/큐 순회), 항목 격리(각 항목 독립
  작업 디렉터리), manifest 기록, retry(제한된 대상만), vault 안전장치
  (`--commit-vault`+`--max-vault-writes`+dry-run).

## 항목 결과 분류

`note_pipe.py`의 실측 exit 시맨틱은 `verified=False`와 hard failure를
모두 exit 1로 합류시킨다(`UnverifiedNoteError`⊂`NotePipeError`→
`SystemExit(1)`, `note_pipe.py main()` 참조) — exit code만으로는 두 상황을
구분할 수 없다. 따라서 이 모듈은 다음 규칙으로 분류한다:

- `exit 0`: `verified=True`(성공).
- `exit 1` + 예상 산출 노트 파일 존재: 노트는 기록됐고 헤더의
  `verified: False`를 파싱해 재확인 — unverified.
- `exit 1` + 노트 파일 부재: hard failure(입력/provider/truncation 등,
  노트가 기록되지 않음).
- `exit 2` 또는 그 외: 배치 구성 버그(usage 오류) — hard failure.

예상 산출 경로는 배치가 `--out`/`--name`(또는 `--vault`/`--name`)을
결정적으로 넘기므로 배치 스스로 계산 가능하다(`note_pipe.resolve_output_path`
호출 없이, note_pipe.py와 동일한 명명 규칙을 이 모듈이 재현한다 — 실제로는
note_pipe에 항상 `--name`을 넘기므로 `<out_dir>/<sanitized-name>.md`로
결정적이다).

## Retry 정책(계약 §4)

기본 retry 횟수는 **1**(즉 최초 시도 + 1회 재시도 = 최대 2 attempt)로 한다
— fetch 실패는 흔히 일시적 네트워크 문제이므로 0보다는 안전하지만, 무한
재시도는 배치 전체를 느리게 만들 위험이 있어 1로 제한한다(계약 §4 "0 또는 1
중 구현자가 선택하되 문서화").

retry 대상: fetch command nonzero exit, fetch timeout, transient subprocess
launch failure(예: `FileNotFoundError` — 실행 파일 자체를 못 찾음).

retry 비대상(계약 §4): `note_pipe.py exit 1`(verified=False 포함),
deterministic gate failure, truncation suspected, malformed 8-key JSON —
이들은 재시도해도 같은 결과가 나올 결정적 실패이므로 attempt를 낭비하지
않는다.

## Vault 안전장치(계약 §4)

배치 기본 실행은 실볼트에 쓰지 않는다(`--out` staging이 기본). `--vault`
모드로 실볼트에 쓰려면 다음을 모두 통과해야 한다:

- `--commit-vault` 명시(단순 `--vault`만으로는 dry-run/preview에 머문다).
- `--max-vault-writes N` 명시(기본 1 — 대량 오염 방지).
- queue JSONL 각 항목에 `name` 필수(URL 목록 입력은 실볼트 모드에서 거부).
- `verified=False` 항목은 `--allow-unverified-vault` 없이는 실볼트에
  쓰지 않는다(이 플래그가 있어도 `--max-vault-writes` cap은 우회 불가).

`--max-vault-writes` 캡은 이 배치 계층이 강제한다(note_pipe의 TOCTOU
방어는 건수 개념이 없는 per-invocation 덮어쓰기 방지일 뿐이다). 캡 검사는 각 항목의 실볼트 subprocess 기동 **직전**에 수행하고,
카운터는 **확인된 신규 파일 실쓰기 성공 시에만** 증가한다(fetch/pipe hard
failure는 증가시키지 않되, retry로 인한 실쓰기 성공은 증가시킨다).

⚠️ 실볼트 쓰기는 사용자가 명시적으로 `--vault --commit-vault`와 환경변수를 지정한 경우에만 수행한다.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from note_pipe import (  # noqa: E402
    ENV_FILE,
    EXIT_CODE_HIGH_QUALITY_QUOTA_EXHAUSTED,
    EXIT_CODE_RECOLLECT_REQUIRED,
    NotePipeError,
    VAULT_INBOX_ENV_KEY,
    VAULT_ROOT_ENV_KEY,
    VaultNameError,
    _VALID_GENERATION_MODES,
    append_recollect_entry,
    get_recollect_reasons,
    is_empty_no_speech_payload,
    sanitize_for_filename,
    sanitize_vault_note_name,
    select_source_kind,
)
from note_quota import (  # noqa: E402
    HIGH_QUALITY_EXHAUSTED_PROMPT,
    HighQualityConfigError,
    load_high_quality_config,
    load_high_quality_critic_slots,
    raw_high_quality_env_has_subscription_route,
    resolve_repair_strategy,
)
from note_run_record import (  # noqa: E402
    RunRecordError,
    VaultConfigError,
    find_verified_run_record_or_none,
    load_and_verify_run_record,
    rebind_run_record,
    resolve_env_file,
    resolve_run_record_path,
    resolve_vault_paths,
)
from subscription_mode import (  # noqa: E402
    DEFAULT_SUBSCRIPTION_CRITIC_POLICY,
    DEFAULT_SUBSCRIPTION_MODEL,
    DEFAULT_SUBSCRIPTION_VENDOR,
    VALID_SUBSCRIPTION_CRITIC_POLICIES,
    SubscriptionApprovalRequiredError,
    SubscriptionMaxNotesExceededError,
    SubscriptionModeError,
    build_agy_high_quality_estimation_spec,
    require_subscription_mode_unlocked,
    resolve_effective_subscription_critic_policy,
    resolve_subscription_model,
    validate_subscription_approval,
)

logger = logging.getLogger(__name__)

#: 테스트에서 monkeypatch할 수 있는 선택적 볼트 인박스 오버라이드(기본 미지정).
#: 운영 시에는 환경변수 또는 `.env.local`의 `NOTEFACTORY_VAULT_INBOX`(또는 `NOTEFACTORY_VAULT_ROOT`)를 사용한다.
DEFAULT_VAULT_INBOX: Path | None = None


def _resolve_vault_inbox(
    *,
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    if DEFAULT_VAULT_INBOX is not None:
        return DEFAULT_VAULT_INBOX
    target_env = env_file if env_file is not None else _active_env_file()
    try:
        paths = resolve_vault_paths(env_file=target_env, environ=environ)
    except VaultConfigError as exc:
        raise BatchConfigError(str(exc)) from exc
    return paths.vault_inbox if paths is not None else None


def _require_vault_inbox() -> Path:
    vault_inbox = _resolve_vault_inbox()
    if vault_inbox is None:
        raise BatchConfigError(
            "--vault를 사용하려면 환경변수 또는 .env.local에 "
            f"{VAULT_INBOX_ENV_KEY}(또는 {VAULT_ROOT_ENV_KEY})를 지정하세요."
        )
    return vault_inbox

#: 기본 fetch command 템플릿(계약 §3) — {url} 자리에 항목 URL이 들어간다.
DEFAULT_FETCH_CMD_TEMPLATE = ["python", "-m", "core", "fetch", "{url}", "--json", "--with-transcript"]

#: fetch subprocess 타임아웃(초). sipher 수집은 트랜스크립션을 포함하면
#: 수 분이 걸릴 수 있어 넉넉히 잡는다.
FETCH_TIMEOUT_SECONDS = 900.0

#: note_pipe.py subprocess 타임아웃(초) — LONG_FORM 설정(note_pipe.py) 준용,
#: 배치는 하네스 전체 패스(plan+synthesis+critic+repair)를 감안해 더 넉넉히.
PIPE_TIMEOUT_SECONDS = 1800.0

#: retry 정책(모듈 docstring 참조) — 최초 시도 + 이 값만큼 추가 재시도.
DEFAULT_RETRY_COUNT = 1

#: --max-vault-writes 기본값(계약 §4 "권장 1").
DEFAULT_MAX_VAULT_WRITES = 1

_NOTE_PIPE_SCRIPT = REPO_ROOT / "note_pipe.py"
_DEFAULT_ENV_FILE = REPO_ROOT / ".env.local"


def _active_env_file() -> Path:
    """테스트 monkeypatch된 ENV_FILE을 존중하면서 영속 NOTEFACTORY_HOME 폴백을 적용한다."""
    if ENV_FILE != _DEFAULT_ENV_FILE:
        return ENV_FILE
    return resolve_env_file(REPO_ROOT)

_VERIFIED_HEADER_RE = re.compile(r"^verified:\s*(True|False)\s*$", re.MULTILINE)


# ---------------------------------------------------------------------------
# 예외
# ---------------------------------------------------------------------------


class BatchConfigError(RuntimeError):
    """배치 구성 자체가 잘못된 경우(usage 오류) — 배치 시작 전 하드 실패."""


class QueueParseError(RuntimeError):
    """JSONL 큐 파싱 실패. line number를 포함해 진단 가능하게 한다(계약 §3)."""


# ---------------------------------------------------------------------------
# 큐 항목
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QueueItem:
    """배치 처리 대상 항목 하나(URL 목록 또는 JSONL 큐에서 파생).

    Attributes:
        index: 1-based 순번(item_id/작업 디렉터리 명명에 사용).
        url: fetch 대상 URL.
        name: 산출 노트 파일명 stem(선택). URL 목록 입력은 None —
            item_id 기반 stable id로 대체한다. 실볼트 모드는 필수.
        profile: note_pipe.py `--profile`(기본 "default").
        source_kind: 선택적 기대값(`transcript|text_post`). fetch payload에서
            추론한 실제 값과 일치할 때만 note_pipe.py로 전파한다.
    """

    index: int
    url: str
    name: str | None
    profile: str
    source_kind: str | None = None


#: 백업 전용 카탈로그 provider는 --providers 분산 후보에서 절대 제외한다
#: — "백업 슬롯"은 free_llm.py 내부 폴백 체인 최하위만을 의미하며, 분산
#: CLI를 통한 배정은 그 경계를 위반한다. gemini(기술 비호환)와는 별도 사유이므로
#: 에러 메시지도 구분한다.
_BACKUP_ONLY_PROVIDERS = frozenset({"github_models", "zhipu"})

#: 저RPM 백업 provider 목록 —
#: --providers에 넣으면 배치 전체 처리 속도가 이 RPM으로 하향 평준화된다.
#: 하드 블록 대상은 아니다(기술 비호환인 gemini만 하드 블록) — 경고만 출력.
_LOW_RPM_WARNING_PROVIDERS = frozenset({"mistral"})


class ProviderSpecError(RuntimeError):
    """`--providers` 파싱 실패(usage 오류) — 배치 시작 전 하드 실패."""


def parse_providers_spec(spec: str) -> list[tuple[str, str]]:
    """`--providers "provider:model,provider:model"` 문자열을 파싱한다.

    모델 ID 안에 `:`가 포함될 수 있으므로
    (예: `openrouter:google/gemma-4-31b-it:free`) 각 항목에서
    **첫 번째 `:`만** provider/model 구분자로 쓴다(`str.split(":", 1)`).

    빈 항목, provider 누락, model 누락은 명확한 `ProviderSpecError`로
    거부한다. Gemini도 현행 통합 dispatcher streaming 경로를 사용하므로 허용한다.
    """
    if not spec or not spec.strip():
        raise ProviderSpecError("--providers 값이 비어 있습니다.")

    entries: list[tuple[str, str]] = []
    for raw_item in spec.split(","):
        item = raw_item.strip()
        if not item:
            raise ProviderSpecError(
                f"--providers에 빈 항목이 있습니다(콤마 연속 또는 trailing comma): {spec!r}"
            )
        if ":" not in item:
            raise ProviderSpecError(
                f"--providers 항목은 'provider:model' 형식이어야 합니다(':' 없음): {item!r}"
            )
        provider, model = item.split(":", 1)
        provider = provider.strip()
        model = model.strip()
        if not provider:
            raise ProviderSpecError(f"--providers 항목에 provider가 비어 있습니다: {item!r}")
        if not model:
            raise ProviderSpecError(f"--providers 항목에 model이 비어 있습니다: {item!r}")
        if provider.lower() in _BACKUP_ONLY_PROVIDERS:
            raise ProviderSpecError(
                f"--providers에 {provider!r}는 지정할 수 없습니다("
                "백업 전용 카탈로그 provider는 free_llm.py 내부 폴백 체인의 백업 슬롯 "
                f"전용이며 --providers 분산 후보로 승격하지 않습니다): {item!r}"
            )
        entries.append((provider, model))

    if not entries:
        raise ProviderSpecError(f"--providers에 유효한 provider:model 항목이 없습니다: {spec!r}")

    return entries


def low_rpm_warning_message(providers: list[tuple[str, str]]) -> str | None:
    """저RPM 백업 provider가 --providers 목록에 있으면 경고 문구를 반환한다
    없으면 None."""
    flagged = sorted({p for p, _ in providers if p.lower() in _LOW_RPM_WARNING_PROVIDERS})
    if not flagged:
        return None
    return (
        f"[경고] --providers에 저RPM 백업 provider({', '.join(flagged)})가 포함되어 있습니다 — "
        "배치 전체 처리 속도가 해당 provider의 RPM으로 하향 평준화됩니다."
    )


def assign_providers_round_robin(
    items: list[QueueItem], providers: list[tuple[str, str]]
) -> dict[int, tuple[str, str]]:
    """항목별 provider/model을 입력 순서 기준 라운드로빈으로 결정적 배정한다
    (배정 방식 고정, 구현 선택지
    없음). 결정성 스코프: 같은 큐 파일 + 같은 --providers 목록 -> 같은 배정.

    반환: {item.index: (provider, model)} — item.index(1-based)를 키로 써서
    큐 순서가 재구성돼도 항목별 배정 결과를 추적 가능하게 한다.
    """
    if not providers:
        return {}
    return {item.index: providers[i % len(providers)] for i, item in enumerate(items)}


def next_provider_in_cycle(
    providers: list[tuple[str, str]], current: tuple[str, str]
) -> tuple[str, str] | None:
    """재배정 대상 provider를 목록에서 다음 순번(순환)으로 결정적으로 정한다
    provider 목록이 1개뿐이면
    재배정 대상이 없으므로 None을 반환한다."""
    if len(providers) <= 1:
        return None
    try:
        current_idx = providers.index(current)
    except ValueError:
        return None
    return providers[(current_idx + 1) % len(providers)]


def _stable_id_from_url(url: str, index: int) -> str:
    """URL 목록 입력(이름 없음)의 기본 stable id를 만든다.

    ASCII-safe하고 파일시스템 안전해야 하므로 note_pipe의 ASCII sanitizer를
    재사용한다(계약 §3 "URL 기반 stable id").
    """
    safe = sanitize_for_filename(url)
    # 파일시스템 세그먼트 길이 방어 — 매우 긴 URL이 그대로 디렉터리명이 되는
    # 것을 막는다(Windows MAX_PATH 여유 확보).
    safe = safe[:80] if safe else "unknown-url"
    return f"{index:04d}-{safe}"


def parse_url_list(path: Path) -> list[QueueItem]:
    """`--urls` 파일(한 줄에 URL 하나, 빈 줄/`#` 주석 무시)을 큐 항목으로 변환한다."""
    if not path.exists():
        raise BatchConfigError(f"--urls 파일을 찾을 수 없습니다: {path}")

    items: list[QueueItem] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    index = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        index += 1
        items.append(QueueItem(index=index, url=stripped, name=None, profile="default"))

    if not items:
        raise BatchConfigError(f"--urls 파일에 유효한 URL이 없습니다: {path}")

    return items


def parse_queue_jsonl(path: Path) -> list[QueueItem]:
    """`--queue` JSONL 파일을 큐 항목으로 변환한다.

    각 줄은 `{"url": str, "name": str(선택), "profile": str(선택)}` 형태의
    JSON object여야 한다. 파싱/스키마 실패는 line number를 포함한
    `QueueParseError`로 즉시 중단한다(계약 §3 "line number 포함 오류") —
    이는 배치 시작 전 구성 검증이므로 부분 진행을 허용하지 않는다.
    """
    if not path.exists():
        raise BatchConfigError(f"--queue 파일을 찾을 수 없습니다: {path}")

    items: list[QueueItem] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    index = 0
    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise QueueParseError(f"{path}:{line_no}: 유효한 JSON이 아닙니다: {exc}") from exc

        if not isinstance(payload, dict):
            raise QueueParseError(
                f"{path}:{line_no}: 최상위가 object가 아닙니다: {type(payload).__name__}"
            )
        if "url" not in payload or not isinstance(payload["url"], str) or not payload["url"].strip():
            raise QueueParseError(f"{path}:{line_no}: 'url'(non-empty str)이 없습니다.")

        name = payload.get("name")
        if name is not None and not isinstance(name, str):
            raise QueueParseError(f"{path}:{line_no}: 'name'은 문자열이어야 합니다.")

        profile = payload.get("profile", "default")
        if profile not in ("default", "light"):
            raise QueueParseError(
                f"{path}:{line_no}: 'profile'은 'default' 또는 'light'여야 합니다: {profile!r}"
            )

        source_kind = payload.get("source_kind")
        if source_kind is not None and source_kind not in {"transcript", "text_post"}:
            raise QueueParseError(
                f"{path}:{line_no}: 'source_kind'는 'transcript' 또는 'text_post'여야 합니다: "
                f"{source_kind!r}"
            )

        index += 1
        items.append(
            QueueItem(
                index=index,
                url=payload["url"].strip(),
                name=name,
                profile=profile,
                source_kind=source_kind,
            )
        )

    if not items:
        raise BatchConfigError(f"--queue 파일에 유효한 항목이 없습니다: {path}")

    return items


# ---------------------------------------------------------------------------
# manifest 레코드
# ---------------------------------------------------------------------------


@dataclass
class ManifestRecord:
    """`manifest.jsonl`의 항목 1개(계약 §4 필드 목록)."""

    item_id: str
    url: str
    name: str | None
    profile: str
    attempt: int
    fetch_status: str
    pipe_exit_code: int | None
    verified: bool | None
    note_path: str | None
    error_kind: str | None
    error_message: str | None
    usage_measured: bool
    usage_estimated: bool
    started_at: str
    finished_at: str
    vault_written: bool = False
    #: provider 가로분산
    #: 배정 필드. 기본값 None의 Optional로 추가해 하위호환을 보존한다 —
    #: `--providers` 미지정 시(기존 배치 동작) 항상 None으로 기록된다.
    assigned_provider: str | None = None
    assigned_model: str | None = None
    #: 재배정(1회 한정) 발생 시에만 채운다. `attempt`는 fetch retry 전용
    #: 의미를 유지하고, 재배정은 이 별도 필드로 기록한다.
    reassigned_provider: str | None = None
    reassigned_model: str | None = None
    #: 재배정이 실제 발생한 경우에만 최초 시도의
    #: pipe exit code/error_message를 보존한다(계약 §scope 3 재배정 기록 요건
    #: "최초 배정, 실패, 재배정 provider/model, 최종 상태를 기록"). 재배정
    #: 없이 하드 실패로 끝난 항목은 두 번째 필드가 필요 없으므로 None을
    #: 유지한다(기존 필드가 이미 최초=유일 시도 정보를 담고 있다). 기본값
    #: None의 Optional로 추가해 하위호환을 보존한다.
    initial_pipe_exit_code: int | None = None
    initial_error_message: str | None = None
    source_kind: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "item_id": self.item_id,
            "url": self.url,
            "name": self.name,
            "profile": self.profile,
            "attempt": self.attempt,
            "fetch_status": self.fetch_status,
            "pipe_exit_code": self.pipe_exit_code,
            "verified": self.verified,
            "note_path": self.note_path,
            "error_kind": self.error_kind,
            "error_message": self.error_message,
            "usage_measured": self.usage_measured,
            "usage_estimated": self.usage_estimated,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "vault_written": self.vault_written,
            "assigned_provider": self.assigned_provider,
            "assigned_model": self.assigned_model,
            "reassigned_provider": self.reassigned_provider,
            "reassigned_model": self.reassigned_model,
            "initial_pipe_exit_code": self.initial_pipe_exit_code,
            "initial_error_message": self.initial_error_message,
            "source_kind": self.source_kind,
        }


#: 항목 최종 분류(계약 §3) — manifest/summary 집계에 쓰인다.
_OUTCOME_VERIFIED = "verified"
_OUTCOME_UNVERIFIED = "unverified"
_OUTCOME_HARD_FAILURE = "hard_failure"
#: 빈 no_speech 수집물의 「합성할 소스 없음」. 실패가 아니며
#: 재배정·승격하지 않고 배치 exit code를 정하지 않는다(`_aggregate_exit_code`).
_OUTCOME_NO_SYNTHESIS_SOURCE = "no_synthesis_source"
#: challenge/failed 수집본은 노트를 만들지 않고 재수집 목록에 분리한다.
_OUTCOME_RECOLLECT_REQUIRED = "recollect_required"
#: 무료 고품질 기본 40편(Helium 20 + Hydrogen 20) 소진으로 다음 날(태평양 자정 초기화) 재개 대기.
_OUTCOME_DEFERRED_QUOTA = "deferred_quota"


@dataclass
class ItemResult:
    """항목 1개의 최종 처리 결과(재시도 전부 소진 후)."""

    item: QueueItem
    item_id: str
    outcome: str  # _OUTCOME_* 중 하나
    note_path: Path | None
    records: list[ManifestRecord] = field(default_factory=list)
    vault_written: bool = False


# ---------------------------------------------------------------------------
# fetch 실행
# ---------------------------------------------------------------------------


class FetchError(RuntimeError):
    """fetch subprocess가 실패했을 때(retry 대상 — 모듈 docstring 참조)."""


def build_fetch_argv(template: list[str], url: str) -> list[str]:
    """fetch command 템플릿에 URL을 안전하게 치환한다.

    list argv 기반이라 shell injection 위험이 없다(계약 §3 "가능하면 list
    argv 기반으로 구현") — `{url}` 토큰이 있는 원소만 URL로 치환하고, 그 외
    원소는 그대로 둔다. 셸을 거치지 않으므로 URL에 어떤 특수문자가 있어도
    별도 인자로 그대로 전달된다.
    """
    return [part.replace("{url}", url) for part in template]


def run_fetch(argv: list[str], *, timeout_seconds: float = FETCH_TIMEOUT_SECONDS) -> dict:
    """fetch subprocess를 실행하고 stdout의 8-key JSON을 파싱해 반환한다.

    Raises:
        FetchError: nonzero exit, timeout, 실행 파일 부재, 또는 stdout이
            유효한 JSON이 아닌 경우(retry 대상 — malformed JSON은 8-key
            스키마 위반과 달리 "fetch 자체가 덜 끝났을 수 있다"는 신호라
            retry 대상으로 분류한다. sipher가 완전한 8-key dict를 내지만
            내용이 스키마 위반인 경우는 note_pipe.py가 이미 하드 에러로
            잡는다 — 여기서는 순수 JSON 파싱 가능 여부만 본다).
    """
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout_seconds,
            text=False,
        )
    except FileNotFoundError as exc:
        raise FetchError(f"fetch 실행 파일을 찾을 수 없습니다: {argv[0]} ({exc})") from exc
    except subprocess.TimeoutExpired as exc:
        raise FetchError(f"fetch가 {timeout_seconds}초 내에 끝나지 않았습니다: {argv}") from exc

    if completed.returncode != 0:
        stderr_tail = completed.stderr.decode("utf-8", errors="replace")[-2000:]
        raise FetchError(
            f"fetch가 exit {completed.returncode}로 실패했습니다: {argv}\nstderr: {stderr_tail}"
        )

    try:
        stdout_text = completed.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchError(f"fetch stdout이 UTF-8이 아닙니다: {exc}") from exc

    try:
        payload = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise FetchError(f"fetch stdout이 유효한 JSON이 아닙니다: {exc}") from exc

    if not isinstance(payload, dict):
        raise FetchError(f"fetch stdout 최상위가 dict가 아닙니다: {type(payload).__name__}")

    return payload


# ---------------------------------------------------------------------------
# note_pipe.py 호출
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PipeInvocationResult:
    """`note_pipe.py` subprocess 1회 호출 결과."""

    exit_code: int
    stdout: str
    stderr: str


def build_pipe_argv(
    *,
    input_json_path: Path,
    profile: str,
    out_dir: Path,
    name: str,
    python_executable: str = sys.executable,
    provider: str | None = None,
    model: str | None = None,
    source_kind: str | None = None,
    mode: str = "standard",
    prefer_subscription: bool = False,
    rework_note: str | None = None,
    rework_strategy: str | None = None,
    subscription_vendor: str | None = None,
    subscription_model: str | None = None,
    subscription_critic_policy: str | None = None,
    subscription_approval_text: str | None = None,
    subscription_approved_at: str | None = None,
    subscription_approved_vendor: str | None = None,
    subscription_approved_model: str | None = None,
) -> list[str]:
    """note_pipe.py subprocess 호출 argv를 구성한다.

    stage-then-promote: 배치는 vault 모드에서도 note_pipe.py를
    **항상 `--out <staging>`으로** 호출한다 — `--vault`는 절대 넘기지 않는다
    (note_pipe.py가 verified 판정 전에 실볼트에 쓰는 것을 원천 차단). 실볼트
    승격은 outcome 판정 후 `promote_to_vault`가 원자적으로 수행한다.

    항상 `--name`을 넘긴다 — 배치는 예상 산출 경로를 결정적으로 계산해야
    항목 분류(계약 §3)가 가능하므로, provider/model 기반 기본 stem에
    의존하지 않는다. staging은 machine path이므로 note_pipe.py의 ASCII
    sanitizer가 name을 처리한다(`_expected_note_path`가 동일 규칙 재현).

    `provider`/`model`이 주어지면(가로분산 모드)
    `note_pipe.py --provider --model`로 그대로 관통시킨다. 둘 다 None이면
    (=`--providers` 미지정 — 기존 동작 보존) 기존과 동일하게 note_pipe.py의
    기본값(DEFAULT_PROVIDER/DEFAULT_MODEL)에 맡기고 argv에 추가하지 않는다.
    """
    argv = [
        python_executable,
        str(_NOTE_PIPE_SCRIPT),
        str(input_json_path),
        "--profile",
        profile,
        "--name",
        name,
        "--out",
        str(out_dir),
    ]
    if provider is not None:
        argv.extend(["--provider", provider])
    if model is not None:
        argv.extend(["--model", model])
    if source_kind is not None:
        if source_kind not in {"transcript", "text_post"}:
            raise BatchConfigError(f"유효하지 않은 source_kind: {source_kind!r}")
        argv.extend(["--source-kind", source_kind])
    if prefer_subscription:
        argv.append("--prefer-subscription")
    if rework_note:
        argv.extend(["--rework-note", rework_note])
    if rework_strategy:
        argv.extend(["--rework-strategy", rework_strategy])
    if mode and mode != "standard":
        argv.extend(["--mode", mode])
        if mode == "high_quality":
            argv.append("--non-interactive")
    has_approval_arg = bool(
        subscription_approval_text
        or subscription_approved_at
        or subscription_approved_vendor
        or subscription_approved_model
    )
    if mode == "subscription" or prefer_subscription or has_approval_arg:
        if subscription_vendor:
            argv.extend(["--subscription-vendor", subscription_vendor])
        if subscription_model:
            argv.extend(["--subscription-model", subscription_model])
        if subscription_critic_policy:
            argv.extend(["--subscription-critic-policy", subscription_critic_policy])
        if subscription_approval_text:
            argv.extend(["--subscription-approval-text", subscription_approval_text])
        if subscription_approved_at:
            argv.extend(["--subscription-approved-at", subscription_approved_at])
        if subscription_approved_vendor:
            argv.extend(["--subscription-approved-vendor", subscription_approved_vendor])
        if subscription_approved_model:
            argv.extend(["--subscription-approved-model", subscription_approved_model])
        argv.extend(["--subscription-max-notes", "1"])
    return argv


def run_note_pipe(argv: list[str], *, timeout_seconds: float = PIPE_TIMEOUT_SECONDS) -> PipeInvocationResult:
    """note_pipe.py subprocess를 실행하고 exit code/stdout/stderr를 반환한다.

    이 함수 자체는 예외를 raise하지 않는다(timeout/실행 파일 부재 제외) —
    note_pipe.py의 exit code(0/1/2)는 배치 계층이 노트 파일 존재 여부와
    함께 해석해야 할 정상적 신호이지, 배치의 예외 상황이 아니다.
    """
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout_seconds,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        # timeout은 note_pipe.py 자체의 실패이지 fetch의 transient 실패가
        # 아니다 — retry 비대상(계약 §4, "note_pipe.py exit 1"과 동일 취급).
        return PipeInvocationResult(exit_code=1, stdout="", stderr=f"note_pipe.py timeout: {exc}")
    except FileNotFoundError as exc:
        return PipeInvocationResult(exit_code=2, stdout="", stderr=f"note_pipe.py 실행 실패: {exc}")

    return PipeInvocationResult(
        exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr
    )


def parse_verified_header(note_text: str) -> bool | None:
    """노트 파일 헤더의 `verified: True|False` 줄을 파싱한다.

    찾지 못하면 None(호출자가 구조 이상으로 처리해야 함 — 조용히 False로
    간주하지 않는다, 계약 §3 "노트 헤더의 verified 필드를 파싱해 재확인").
    """
    match = _VERIFIED_HEADER_RE.search(note_text)
    if match is None:
        return None
    return match.group(1) == "True"


def infer_source_kind(fetch_payload: dict) -> str:
    """Infer the same effective source kind that note_pipe uses."""
    try:
        return select_source_kind(fetch_payload)
    except NotePipeError as exc:
        raise BatchConfigError(str(exc)) from exc


def resolve_item_source_kind(item: QueueItem, fetch_payload: dict) -> str:
    """Validate an optional queue declaration against the fetched payload."""
    inferred = infer_source_kind(fetch_payload)
    if item.source_kind is not None and item.source_kind != inferred:
        raise BatchConfigError(
            f"queue source_kind={item.source_kind!r}와 fetch payload 실제값={inferred!r}가 다릅니다."
        )
    return inferred


# ---------------------------------------------------------------------------
# 항목 단위 실행 — fetch(+retry) → note_pipe(+retry) → 분류
# ---------------------------------------------------------------------------


@dataclass
class RunnerConfig:
    """배치 실행 1회의 구성(CLI 인자에서 도출)."""

    out_dir: Path | None
    vault: bool
    commit_vault: bool
    max_vault_writes: int
    allow_unverified_vault: bool
    fetch_cmd_template: list[str]
    retry_count: int
    batch_out_dir: Path
    #: `--providers` 파싱 결과([(provider, model), ...]).
    #: None/빈 리스트면 가로분산 미사용(기존 동작 보존 — note_pipe.py 기본값 사용).
    providers: list[tuple[str, str]] | None = None
    #: 3모드 구성(CLI 기본은 high_quality, RunnerConfig 기본값은 기존 테스트 하위호환 standard 유지).
    mode: str = "standard"
    prefer_subscription: bool = False
    rework_note: str | None = None
    rework_strategy: str | None = None
    subscription_vendor: str = DEFAULT_SUBSCRIPTION_VENDOR
    subscription_model: str = DEFAULT_SUBSCRIPTION_MODEL
    subscription_critic_policy: str = DEFAULT_SUBSCRIPTION_CRITIC_POLICY
    subscription_approval_text: str | None = None
    subscription_approved_at: str | None = None
    subscription_approved_vendor: str | None = None
    subscription_approved_model: str | None = None
    subscription_max_notes: int | None = None


def _pipe_out_dir_for_staging(config: RunnerConfig) -> Path:
    """note_pipe.py에 항상 넘기는 `--out` staging 디렉터리(stage-then-promote —
    stage-then-promote).

    **vault 모드에서도** note_pipe.py는 이 staging 디렉터리로만 쓴다 —
    `--vault`를 note_pipe.py에 넘기지 않는다. note_pipe.py는 verified 판정
    **이전**에 파일을 쓰므로, `--vault`로 직접 호출하면
    unverified 노트가 `--allow-unverified-vault` 없이도 실볼트에 유입되고
    max-vault-writes 캡을 우회한다. 배치는 항상 staging에 먼저 쓰고,
    outcome 판정 후 캡 여유가 있을 때만 실볼트로 원자적 승격한다
    (`promote_to_vault`).

    `config.out_dir`(사용자 `--out`) 대신 `batch_out_dir/notes`로 고정하는
    이유는 기존과 동일(배치 산출물을 batch_out_dir 하나에 모은다).
    `_expected_note_path`가 이 함수와 반드시 동일 디렉터리를 참조해야
    배치의 "예상 경로 존재 여부" 판정이 note_pipe.py 실쓰기 위치와 어긋나지
    않는다(단일 진실 원천).
    """
    return config.batch_out_dir / "notes"


def _expected_note_path(config: RunnerConfig, *, name: str) -> Path:
    """note_pipe.py가 이 항목에 대해 **staging에** 만들 예상 산출 경로를 배치가
    결정적으로 계산한다(계약 §3 — exit code만으로 unverified/hard failure를
    구분할 수 없으므로 파일 존재 여부가 1차 판정 근거).

    vault 모드에서도 staging 경로를 반환한다 — note_pipe.py는
    이제 항상 `--out staging`으로 호출되기 때문이다. 실볼트 최종 경로는
    `_vault_dest_path`가 별도로 계산한다(승격 대상). 두 경로가 서로 다른
    sanitizer를 쓰는 이유: staging은 machine path이므로 ASCII-safe
    `sanitize_for_filename`, 실볼트 표시명은 Unicode 보존
    `sanitize_vault_note_name`(T4).
    """
    stem = sanitize_for_filename(name)
    return _pipe_out_dir_for_staging(config) / f"{stem}.md"


def _vault_dest_path(name: str) -> Path:
    """staged 노트를 승격할 실볼트(`0-inbox`) 최종 경로.

    Unicode 보존 sanitizer(`sanitize_vault_note_name`, T4)를 써서 한글 노트명을
    보존한다. 이 함수는 `DEFAULT_VAULT_INBOX`를 모듈 전역으로 참조하므로
    테스트는 그 상수를 monkeypatch해 실볼트를 절대 건드리지 않는다.
    """
    stem = sanitize_vault_note_name(name)
    return _require_vault_inbox() / f"{stem}.md"


class VaultPromotionError(RuntimeError):
    """staged 노트를 실볼트로 승격하는 중 실패(대상 이미 존재 등)."""

    def __init__(self, message: str, *, file_left_in_vault: bool = False) -> None:
        super().__init__(message)
        self.file_left_in_vault = file_left_in_vault


def promote_to_vault(staged_note: Path, dest: Path) -> None:
    """staged 노트 파일을 실볼트 대상 경로로 **원자적 create-or-fail** 승격한다.

    note_pipe.py의 덮어쓰기 방어는 이제
    staging에만 걸리므로, 실볼트 덮어쓰기는 배치가 직접 막아야 한다.
    `os.rename`은 cross-drive(예: C: staging → D: 볼트)에서 실패하므로
    `os.open(dest, O_CREAT|O_EXCL|O_WRONLY)`로 대상 파일을 원자적으로
    "새로 만들 수 있을 때만" 열고, 열리면 staged 바이트를 복사한다. 대상이
    이미 존재하면 `os.open`이 `FileExistsError`를 던진다 — TOCTOU 창 없이
    덮어쓰기를 원천 차단한다(존재 검사와 생성이 단일 원자 연산).

    Raises:
        VaultPromotionError: 대상이 이미 존재하거나(덮어쓰기 금지) 그 외
            OS 오류로 승격에 실패한 경우(`file_left_in_vault` 포함).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = staged_note.read_bytes()
    try:
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise VaultPromotionError(
            f"승격 대상이 이미 실볼트에 존재합니다(덮어쓰기 절대 금지): {dest}"
        ) from exc
    except OSError as exc:
        raise VaultPromotionError(f"실볼트 승격 실패({dest}): {exc}") from exc
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except OSError as exc:  # 쓰기 도중 실패 — 부분 파일을 남기지 않도록 정리 시도.
        left_in_vault = False
        try:
            os.unlink(dest)
        except FileNotFoundError:
            left_in_vault = False
        except OSError:
            left_in_vault = dest.exists()
        raise VaultPromotionError(
            f"실볼트 승격 중 쓰기 실패({dest}): {exc}",
            file_left_in_vault=left_in_vault,
        ) from exc


def process_item(
    item: QueueItem,
    *,
    config: RunnerConfig,
    fetch_fn: Callable[[list[str]], dict] | None = None,
    pipe_fn: Callable[[list[str]], PipeInvocationResult] | None = None,
    vault_write_count: list[int],
    assigned_provider: str | None = None,
    assigned_model: str | None = None,
    providers: list[tuple[str, str]] | None = None,
) -> ItemResult:
    """항목 1개를 처리한다(fetch → note_pipe → 분류), retry 정책 적용.

    Args:
        fetch_fn: `run_fetch`를 대체할 테스트용 fake(인자: argv, 반환: 8-key
            dict). None이면 `run_fetch`를 실제 subprocess로 호출한다.
        pipe_fn: `run_note_pipe`를 대체할 테스트용 fake. None이면 실제
            subprocess.
        vault_write_count: 배치 전체에서 공유하는 [count] 1-원소 리스트 —
            실볼트 신규 쓰기 성공 시에만 증가시킨다(계약 §4 "카운터는
            확인된 신규 파일 실쓰기 성공 시에만 증가"). list로 넘기는 이유는
            여러 항목 호출 사이에서 mutable 공유 상태가 필요하기 때문이다
            (모듈 최상위 전역 대신 호출자가 명시적으로 생성/전달).
        assigned_provider/assigned_model: 라운드로빈
            배정 결과. 둘 다 None이면 `--providers` 미지정(기존 동작 보존):
            note_pipe.py에 --provider/--model을 넘기지 않는다.
        providers: 재배정 대상 계산에 쓰이는 --providers 전체 목록("다음 순번(순환)"). assigned_*가
            None이면 사용되지 않는다.
    """
    item_id = f"{item.index:04d}-{sanitize_for_filename(item.name or _stable_id_from_url(item.url, item.index))}"
    item_dir = config.batch_out_dir / "items" / item_id
    item_dir.mkdir(parents=True, exist_ok=True)

    name = item.name or _stable_id_from_url(item.url, item.index)

    fetch_argv = build_fetch_argv(config.fetch_cmd_template, item.url)
    _fetch_fn = fetch_fn or run_fetch

    records: list[ManifestRecord] = []
    fetch_payload: dict | None = None
    fetch_error: str | None = None

    max_fetch_attempts = 1 + config.retry_count
    for attempt in range(1, max_fetch_attempts + 1):
        started_at = _now_iso()
        try:
            fetch_payload = _fetch_fn(fetch_argv)
            fetch_status = "ok"
            fetch_error = None
        except FetchError as exc:
            fetch_status = "failed"
            fetch_error = str(exc)
            fetch_payload = None

        if fetch_payload is not None:
            break

        # fetch 실패 — retry 대상(모듈 docstring). 마지막 attempt가 아니면 계속.
        finished_at = _now_iso()
        records.append(
            ManifestRecord(
                item_id=item_id,
                url=item.url,
                name=item.name,
                profile=item.profile,
                attempt=attempt,
                fetch_status=fetch_status,
                pipe_exit_code=None,
                verified=None,
                note_path=None,
                error_kind="fetch_failed",
                error_message=fetch_error,
                usage_measured=False,
                usage_estimated=False,
                started_at=started_at,
                finished_at=finished_at,
                assigned_provider=assigned_provider,
                assigned_model=assigned_model,
                source_kind=item.source_kind,
            )
        )
        if attempt >= max_fetch_attempts:
            return ItemResult(
                item=item, item_id=item_id, outcome=_OUTCOME_HARD_FAILURE, note_path=None, records=records
            )

    assert fetch_payload is not None
    # challenge/failed 수집 상태는 노트를 만들지 않고 재수집 목록으로 분리한다.
    recollect_reasons = get_recollect_reasons(fetch_payload)
    if recollect_reasons:
        recollect_path = config.batch_out_dir / "recollect.jsonl"
        append_recollect_entry(
            recollect_path,
            data=fetch_payload,
            reasons=recollect_reasons,
        )
        now = _now_iso()
        records.append(
            ManifestRecord(
                item_id=item_id,
                url=item.url,
                name=item.name,
                profile=item.profile,
                attempt=1,
                fetch_status="recollect",
                pipe_exit_code=None,
                verified=None,
                note_path=None,
                error_kind=_OUTCOME_RECOLLECT_REQUIRED,
                error_message=(
                    f"수집 상태 재수집 대상({', '.join(recollect_reasons)}) — "
                    f"노트를 만들지 않고 {recollect_path}에 추가했습니다."
                ),
                usage_measured=False,
                usage_estimated=False,
                started_at=now,
                finished_at=now,
                assigned_provider=assigned_provider,
                assigned_model=assigned_model,
                source_kind=item.source_kind,
            )
        )
        return ItemResult(
            item=item,
            item_id=item_id,
            outcome=_OUTCOME_RECOLLECT_REQUIRED,
            note_path=None,
            records=records,
        )
    # 단건과 동일한 판정(is_empty_no_speech_payload)을 공유해
    # 원저자 OCR 카드뉴스·연속글이 no_speech에서 누락되지 않도록 한다.
    no_source_outcome = _OUTCOME_NO_SYNTHESIS_SOURCE
    if is_empty_no_speech_payload(fetch_payload):
        now = _now_iso()
        records.append(
            ManifestRecord(
                item_id=item_id,
                url=item.url,
                name=item.name,
                profile=item.profile,
                attempt=1,
                fetch_status="ok",
                pipe_exit_code=None,
                verified=None,
                note_path=None,
                error_kind=no_source_outcome,
                error_message=(
                    "합성할 소스 없음 — 전사는 성공했지만 말소리가 없고 본문도 비어 있어 "
                    "노트를 만들지 않았습니다(실패 아님)."
                ),
                usage_measured=False,
                usage_estimated=False,
                started_at=now,
                finished_at=now,
                assigned_provider=assigned_provider,
                assigned_model=assigned_model,
                source_kind=item.source_kind,
            )
        )
        return ItemResult(
            item=item,
            item_id=item_id,
            outcome=no_source_outcome,
            note_path=None,
            records=records,
        )
    source_kind = resolve_item_source_kind(item, fetch_payload)
    # 앞선 transient fetch 실패 attempt도 동일 항목의 실제 payload 종류가
    # 뒤늦게 확인되면 backfill한다. manifest의 재시도 행이 null로 남아
    # 최종 pipe 입력과 어긋나는 일을 막는다.
    for record in records:
        if record.source_kind is None:
            record.source_kind = source_kind
    input_json_path = item_dir / "fetch_output.json"
    input_json_path.write_text(
        json.dumps(fetch_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # stage-then-promote: note_pipe.py는 vault 모드여도
    # 항상 staging(`--out`)으로만 쓴다. 캡 검사·실볼트 쓰기는 pipe 실행
    # 이후로 미룬다 — verified는 실행 후에만 알 수 있어 사전 가드가 원리상
    # 불가능하기 때문이다(기존 코드의 "사전 차단" 주석은 사실이 아니었다).
    staging_note_path = _expected_note_path(config, name=name)
    pipe_out_dir = _pipe_out_dir_for_staging(config)
    pipe_out_dir.mkdir(parents=True, exist_ok=True)

    pipe_argv = build_pipe_argv(
        input_json_path=input_json_path,
        profile=item.profile,
        out_dir=pipe_out_dir,
        name=name,
        provider=assigned_provider,
        model=assigned_model,
        source_kind=source_kind,
        mode=config.mode,
        prefer_subscription=config.prefer_subscription,
        rework_note=config.rework_note,
        rework_strategy=config.rework_strategy,
        subscription_vendor=config.subscription_vendor,
        subscription_model=config.subscription_model,
        subscription_critic_policy=config.subscription_critic_policy,
        subscription_approval_text=config.subscription_approval_text,
        subscription_approved_at=config.subscription_approved_at,
        subscription_approved_vendor=config.subscription_approved_vendor,
        subscription_approved_model=config.subscription_approved_model,
    )
    _pipe_fn = pipe_fn or run_note_pipe

    started_at = _now_iso()
    staging_record_path = resolve_run_record_path(staging_note_path)
    pre_note_bytes = staging_note_path.read_bytes() if staging_note_path.is_file() else None
    pre_record_bytes = staging_record_path.read_bytes() if staging_record_path.is_file() else None

    pipe_result = _pipe_fn(pipe_argv)  # note_pipe.py exit 1/2는 retry 비대상(계약 §4).

    (
        outcome,
        note_path_result,
        error_kind,
        error_message,
        verified,
        (usage_measured, usage_estimated),
        verified_record,
    ) = _classify_pipe_attempt(
        pipe_result,
        staging_note_path,
        pre_note_bytes=pre_note_bytes,
        pre_record_bytes=pre_record_bytes,
        reassigned=False,
    )
    note_exists = staging_note_path.is_file()

    # ---- 1.5) 가로분산 재배정 ----
    # 트리거는 pipe_hard_failure(exit 1 + 노트 부재)뿐이다 — unverified(exit 1 +
    # 노트 존재), invalid_run_record, exit 2(usage 오류)는 provider를 바꿔도
    # 무의미하므로 재배정하지 않는다("결정적 실패는 재시도하지 않는다" 유지).
    # 타 모드 자동 전환 0회 불변식: subscription·high_quality 모드에서는
    # 1차 pipe가 exit 1 하드 실패로 끝나도 타 provider·일반품질(standard) 재배정을
    # 절대 수행하지 않는다(standard 모드 전용).
    reassigned_provider: str | None = None
    reassigned_model: str | None = None
    initial_pipe_exit_code: int | None = None
    initial_error_message: str | None = None
    if (
        config.mode == "standard"
        and error_kind == "pipe_hard_failure"
        and assigned_provider is not None
        and assigned_model is not None
        and providers
    ):
        next_pm = next_provider_in_cycle(providers, (assigned_provider, assigned_model))
        if next_pm is not None:
            initial_pipe_exit_code = pipe_result.exit_code
            initial_error_message = error_message
            reassigned_provider, reassigned_model = next_pm
            retry_pipe_argv = build_pipe_argv(
                input_json_path=input_json_path,
                profile=item.profile,
                out_dir=pipe_out_dir,
                name=name,
                provider=reassigned_provider,
                model=reassigned_model,
                source_kind=source_kind,
                mode=config.mode,
            )
            retry_pre_note = staging_note_path.read_bytes() if staging_note_path.is_file() else None
            retry_pre_rec = staging_record_path.read_bytes() if staging_record_path.is_file() else None
            pipe_result = _pipe_fn(retry_pipe_argv)

            (
                outcome,
                note_path_result,
                error_kind,
                error_message,
                verified,
                (usage_measured, usage_estimated),
                verified_record,
            ) = _classify_pipe_attempt(
                pipe_result,
                staging_note_path,
                pre_note_bytes=retry_pre_note,
                pre_record_bytes=retry_pre_rec,
                reassigned=True,
            )
            note_exists = staging_note_path.is_file()

    # ---- 2) 실볼트 승격(stage-then-promote) ----
    vault_written_this_item = False
    promote_eligible = (
        config.vault
        and config.commit_vault
        and note_exists
        and verified_record is not None
        and (
            outcome == _OUTCOME_VERIFIED
            or (outcome == _OUTCOME_UNVERIFIED and config.allow_unverified_vault)
        )
    )
    if promote_eligible:
        if vault_write_count[0] >= config.max_vault_writes:
            error_kind = error_kind or "vault_write_cap_reached"
            error_message = (
                f"--max-vault-writes({config.max_vault_writes}) 도달 — "
                "이 항목은 실볼트로 승격하지 않고 staging에만 남깁니다."
            )
        else:
            dest = _vault_dest_path(name)
            try:
                promote_to_vault(staging_note_path, dest)
                try:
                    rebind_run_record(
                        staging_note_path,
                        dest,
                        target_explicit_vault=True,
                        verified_source_record=verified_record,
                    )
                except (RunRecordError, OSError) as exc:
                    try:
                        os.unlink(dest)
                    except FileNotFoundError as missing_exc:
                        raise VaultPromotionError(
                            f"실행 기록 재결속 실패({exc}) — 볼트 대상 파일은 이미 부재({missing_exc}): {dest}",
                            file_left_in_vault=False,
                        ) from exc
                    except OSError as unlink_exc:
                        left = dest.exists()
                        raise VaultPromotionError(
                            f"실행 기록 재결속 실패({exc}) 및 볼트 파일 롤백 실패({unlink_exc}): {dest}",
                            file_left_in_vault=left,
                        ) from exc
                    raise VaultPromotionError(
                        f"실행 기록 재결속 실패로 볼트 승격을 롤백했습니다({dest}): {exc}",
                        file_left_in_vault=False,
                    ) from exc
                vault_write_count[0] += 1
                vault_written_this_item = True
                note_path_result = dest  # 최종 위치는 실볼트.
            except VaultPromotionError as exc:
                outcome = _OUTCOME_HARD_FAILURE
                error_kind = "vault_promotion_failed"
                error_message = str(exc)
                if exc.file_left_in_vault:
                    vault_write_count[0] += 1
                    vault_written_this_item = True
                    note_path_result = dest
                else:
                    note_path_result = staging_note_path  # staged 원본은 보존.

    finished_at = _now_iso()
    records.append(
        ManifestRecord(
            item_id=item_id,
            url=item.url,
            name=item.name,
            profile=item.profile,
            attempt=1,
            fetch_status="ok",
            pipe_exit_code=pipe_result.exit_code,
            verified=verified,
            note_path=str(note_path_result) if note_path_result else None,
            error_kind=error_kind,
            error_message=error_message,
            usage_measured=usage_measured,
            usage_estimated=usage_estimated,
            started_at=started_at,
            finished_at=finished_at,
            vault_written=vault_written_this_item,
            assigned_provider=assigned_provider,
            assigned_model=assigned_model,
            reassigned_provider=reassigned_provider,
            reassigned_model=reassigned_model,
            initial_pipe_exit_code=initial_pipe_exit_code,
            initial_error_message=initial_error_message,
            source_kind=source_kind,
        )
    )

    return ItemResult(
        item=item,
        item_id=item_id,
        outcome=outcome,
        note_path=note_path_result,
        records=records,
        vault_written=vault_written_this_item,
    )


_HEADER_ANY_ESTIMATED_RE = re.compile(r"^tokens_any_estimated:\s*(True|False)\s*$", re.MULTILINE)
_HEADER_TOTAL_KNOWN_RE = re.compile(r"^tokens_total_known:\s*(\d+)\s*$", re.MULTILINE)


def _extract_usage_flags(note_text: str) -> tuple[bool, bool]:
    """노트 헤더에서 usage measured/estimated 플래그를 정직하게 분리 추출한다
    (measured/estimated 구분).

    note_pipe.py가 헤더에 emit하는 두 필드를 단일 진실원천으로 파싱한다:
      - `tokens_total_known: N` — 집계된 known 토큰 총량(실측 또는 추정 합산).
      - `tokens_any_estimated: True|False` — 패스 중 하나라도 chars/4 추정치로
        채워졌는가(measured가 아니라 추정인 패스가 존재하는가).

    반환 `(usage_measured, usage_estimated)`:
      - `usage_measured`: known 총량이 0보다 크고 **어떤 패스도 추정이 아닐 때**
        True — 즉 순수 실측일 때만.
      - `usage_estimated`: 하나 이상의 패스가 추정치로 채워졌을 때 True.

    이렇게 하면 두 플래그가 항상 같은 값으로 붕괴하지 않는다(기존 버그):
    순수 실측 노트는 `(True, False)`, 추정 섞인 노트는 `(False, True)`,
    usage 정보가 아예 없으면 `(False, False)`. estimated를 measured로
    위장하지 않는 것이 계약 §9의 핵심이다.

    헤더에 `tokens_any_estimated` 필드가 없으면(구버전 노트 등) 추정 여부를
    알 수 없으므로 measured로 단정하지 않고 보수적으로 estimated=True로
    처리한다 — "모르는 것을 measured로 위장"하지 않기 위함.
    """
    if not note_text:
        return False, False

    total_match = _HEADER_TOTAL_KNOWN_RE.search(note_text)
    has_known_tokens = bool(total_match and int(total_match.group(1)) > 0)

    any_estimated_match = _HEADER_ANY_ESTIMATED_RE.search(note_text)
    if any_estimated_match is None:
        # 필드 부재 — 추정 여부 불명. measured로 단정하지 않고 보수적 처리.
        return False, has_known_tokens

    any_estimated = any_estimated_match.group(1) == "True"
    usage_measured = has_known_tokens and not any_estimated
    usage_estimated = any_estimated
    return usage_measured, usage_estimated


def extract_usage_flags_from_fields(fields: Mapping[str, Any]) -> tuple[bool, bool]:
    """외부 실행 기록(`notefactory-run-record/v1`) `fields`에서 usage 플래그를 분리 추출한다."""
    raw_total = fields.get("tokens_total_known")
    try:
        has_known_tokens = raw_total is not None and int(raw_total) > 0
    except (TypeError, ValueError):
        has_known_tokens = False

    if "tokens_any_estimated" not in fields or fields.get("tokens_any_estimated") is None:
        return False, has_known_tokens
    raw_est = fields.get("tokens_any_estimated")
    if isinstance(raw_est, bool):
        any_estimated = raw_est
    elif isinstance(raw_est, str) and raw_est.strip() in ("True", "False", "true", "false"):
        any_estimated = raw_est.strip().lower() == "true"
    else:
        return False, has_known_tokens
    return (has_known_tokens and not any_estimated), any_estimated


def inspect_existing_note_artifact(note_path: Path) -> tuple[bool | None, tuple[bool, bool]]:
    """과거 산출물 재판독 헬퍼(C10): 실행 기록이 있으면 정본으로 읽고 없을 때만 레거시 주석으로 폴백한다."""
    rec = find_verified_run_record_or_none(note_path)
    if rec is not None:
        fields = rec["fields"]
        raw_v = fields.get("verified")
        verified = raw_v if isinstance(raw_v, bool) else None
        return verified, extract_usage_flags_from_fields(fields)
    if not Path(note_path).is_file():
        return None, (False, False)
    text = Path(note_path).read_text(encoding="utf-8", errors="replace")
    return parse_verified_header(text), _extract_usage_flags(text)


def _classify_pipe_attempt(
    pipe_result: PipeInvocationResult,
    staging_note_path: Path,
    *,
    pre_note_bytes: bytes | None,
    pre_record_bytes: bytes | None,
    reassigned: bool = False,
) -> tuple[
    str,
    Path | None,
    str | None,
    str | None,
    bool | None,
    tuple[bool, bool],
    dict[str, Any] | None,
]:
    """새 note_pipe 실행 결과를 외부 `.run.json` 정본만으로 판정한다(C4·C6)."""
    note_exists = staging_note_path.is_file()
    record_path = resolve_run_record_path(staging_note_path)
    record_updated = record_path.is_file() and (
        pre_record_bytes is None or record_path.read_bytes() != pre_record_bytes
    )
    note_updated = note_exists and (
        pre_note_bytes is None or staging_note_path.read_bytes() != pre_note_bytes
    )

    if pipe_result.exit_code == 0:
        try:
            if not note_exists:
                raise RunRecordError(f"note_pipe exit 0 without note file: {staging_note_path}")
            if not record_updated:
                raise RunRecordError(
                    f"missing or stale run record for current execution: {record_path}"
                )
            verified_record = load_and_verify_run_record(staging_note_path)
            raw_verified = verified_record["fields"].get("verified")
            if not isinstance(raw_verified, bool):
                raise RunRecordError("corrupt run record: verified field must be boolean")
        except RunRecordError as exc:
            return (
                _OUTCOME_HARD_FAILURE,
                staging_note_path if note_exists else None,
                "invalid_run_record",
                str(exc),
                None,
                (False, False),
                None,
            )
        usage_flags = extract_usage_flags_from_fields(verified_record["fields"])
        if raw_verified is True:
            return (
                _OUTCOME_VERIFIED,
                staging_note_path,
                None,
                None,
                True,
                usage_flags,
                verified_record,
            )
        return (
            _OUTCOME_UNVERIFIED,
            staging_note_path,
            "unverified",
            "verified=False(수리 예산 소진 후에도 finding 잔존) — staging에만 격리",
            False,
            usage_flags,
            verified_record,
        )

    if pipe_result.exit_code == 1:
        if note_updated or record_updated:
            try:
                if not record_updated:
                    raise RunRecordError(
                        f"missing or stale run record for exit 1 note: {record_path}"
                    )
                verified_record = load_and_verify_run_record(staging_note_path)
                raw_verified = verified_record["fields"].get("verified")
                if not isinstance(raw_verified, bool):
                    raise RunRecordError("corrupt run record: verified field must be boolean")
            except RunRecordError as exc:
                return (
                    _OUTCOME_HARD_FAILURE,
                    staging_note_path if note_exists else None,
                    "invalid_run_record",
                    str(exc),
                    None,
                    (False, False),
                    None,
                )
            usage_flags = extract_usage_flags_from_fields(verified_record["fields"])
            diagnostics = verified_record.get("diagnostics")
            blocking_failure = (
                diagnostics.get("blocking_failure") if isinstance(diagnostics, Mapping) else None
            )
            if isinstance(blocking_failure, Mapping) or raw_verified is True:
                blocking_kind = (
                    str(blocking_failure.get("kind") or "blocked_unverified")
                    if isinstance(blocking_failure, Mapping)
                    else "blocked_unverified"
                )
                blocking_detail = (
                    str(blocking_failure.get("detail") or pipe_result.stderr[-500:] or blocking_kind)
                    if isinstance(blocking_failure, Mapping)
                    else "note_pipe exit 1과 모순되는 verified=True 기록 — 게시 차단"
                )
                return (
                    _OUTCOME_HARD_FAILURE,
                    staging_note_path,
                    blocking_kind,
                    blocking_detail,
                    False if isinstance(blocking_failure, Mapping) else raw_verified,
                    usage_flags,
                    None,
                )
            return (
                _OUTCOME_UNVERIFIED,
                staging_note_path,
                "unverified",
                "verified=False(수리 예산 소진 후에도 finding 잔존) — staging에만 격리",
                raw_verified,
                usage_flags,
                verified_record,
            )

        default_msg = (
            "note_pipe.py exit 1(노트 미기록, 재배정 후에도 실패)"
            if reassigned
            else "note_pipe.py exit 1(노트 미기록)"
        )
        err_msg = pipe_result.stderr[-2000:] if pipe_result.stderr else default_msg
        return (
            _OUTCOME_HARD_FAILURE,
            None,
            "pipe_hard_failure",
            err_msg,
            None,
            (False, False),
            None,
        )

    if pipe_result.exit_code == EXIT_CODE_HIGH_QUALITY_QUOTA_EXHAUSTED:
        return (
            _OUTCOME_DEFERRED_QUOTA,
            None,
            "deferred_quota",
            pipe_result.stderr.strip()[-1000:] or HIGH_QUALITY_EXHAUSTED_PROMPT,
            None,
            (False, False),
            None,
        )

    if pipe_result.exit_code == EXIT_CODE_RECOLLECT_REQUIRED:
        return (
            _OUTCOME_RECOLLECT_REQUIRED,
            None,
            _OUTCOME_RECOLLECT_REQUIRED,
            pipe_result.stderr.strip()[-1000:] or "수집 상태 challenge/failed — 재수집 목록으로 분리됨",
            None,
            (False, False),
            None,
        )

    suffix = "(재배정 후)" if reassigned else ""
    err_msg = (
        pipe_result.stderr[-2000:]
        if pipe_result.stderr
        else f"note_pipe.py exit {pipe_result.exit_code}{suffix}"
    )
    return (
        _OUTCOME_HARD_FAILURE,
        None,
        "pipe_usage_error",
        err_msg,
        None,
        (False, False),
        None,
    )


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# manifest/summary 기록
# ---------------------------------------------------------------------------


def write_manifest(records: list[ManifestRecord], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")


def write_summary(results: list[ItemResult], path: Path) -> dict[str, object]:
    verified_count = sum(1 for r in results if r.outcome == _OUTCOME_VERIFIED)
    unverified_count = sum(1 for r in results if r.outcome == _OUTCOME_UNVERIFIED)
    hard_failure_count = sum(1 for r in results if r.outcome == _OUTCOME_HARD_FAILURE)
    no_synthesis_source_count = sum(1 for r in results if r.outcome == _OUTCOME_NO_SYNTHESIS_SOURCE)
    recollect_required_count = sum(1 for r in results if r.outcome == _OUTCOME_RECOLLECT_REQUIRED)
    deferred_quota_count = sum(1 for r in results if r.outcome == _OUTCOME_DEFERRED_QUOTA)

    # 「합성할 소스 없음」 건수는 기존 필드의 이름·값·위치를
    # 건드리지 않도록 맨 뒤에 덧붙인다.
    summary = {
        "total": len(results),
        "verified": verified_count,
        "unverified": unverified_count,
        "hard_failure": hard_failure_count,
        "items": [
            {"item_id": r.item_id, "url": r.item.url, "outcome": r.outcome, "note_path": str(r.note_path) if r.note_path else None}
            for r in results
        ],
        "no_synthesis_source": no_synthesis_source_count,
    }
    if recollect_required_count > 0:
        summary["recollect_required"] = recollect_required_count
    if deferred_quota_count > 0:
        summary["deferred_quota"] = deferred_quota_count
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="note_batch.py",
        description=(
            "URL 목록 또는 JSONL 큐를 sipher fetch -> note_pipe.py로 순회 실행하는 "
            "안전한 배치 러너. 기본은 --out staging이며 실볼트 쓰기는 명시 opt-in이 필요합니다."
        ),
    )

    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--urls", help="URL 목록 파일(한 줄에 URL 하나).")
    input_group.add_argument(
        "--queue", help="JSONL 큐 파일(url/name/profile/source_kind 필드)."
    )

    output_group = parser.add_mutually_exclusive_group(required=True)
    output_group.add_argument("--out", help="배치 산출물 루트 디렉토리(manifest/summary/items/notes).")
    output_group.add_argument(
        "--vault",
        action="store_true",
        help=(
            f"실볼트({VAULT_INBOX_ENV_KEY} 또는 {VAULT_ROOT_ENV_KEY}/0-inbox) 대상 모드. --commit-vault 없이는 dry-run(preview)만 "
            "수행하고 실제로 쓰지 않습니다."
        ),
    )

    parser.add_argument("--profile", choices=("default", "light"), default="default", help="URL 목록 입력의 기본 프로파일.")
    parser.add_argument("--fetch-cmd", default=None, help="fetch command 템플릿({url} 토큰 포함, 공백 분리 argv).")
    parser.add_argument(
        "--retry", type=int, default=DEFAULT_RETRY_COUNT, help=f"fetch 실패 시 재시도 횟수(기본 {DEFAULT_RETRY_COUNT})."
    )
    parser.add_argument("--commit-vault", action="store_true", help="실볼트에 실제로 쓴다(명시 opt-in, --vault와 함께 사용).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "실제 fetch/note_pipe 실행 및 실쓰기 없이 대상 파일명·source_kind·배정 모델을 미리 점검한다. "
            f"--out 지정 시 <out>/notes/ 스테이징 파일명을, --vault 지정 시 실볼트({VAULT_INBOX_ENV_KEY} 또는 {VAULT_ROOT_ENV_KEY}/0-inbox) "
            "이름 규칙과 기존재 충돌을 점검하며 --out 또는 --batch-out-log-dir에 dry_run_manifest.jsonl과 "
            "dry_run_summary.json을 생성한다."
        ),
    )
    parser.add_argument(
        "--max-vault-writes", type=int, default=DEFAULT_MAX_VAULT_WRITES, help=f"실볼트 신규 쓰기 상한(기본 {DEFAULT_MAX_VAULT_WRITES})."
    )
    parser.add_argument(
        "--allow-unverified-vault",
        action="store_true",
        help="verified=False 항목도 실볼트에 쓰는 것을 허용한다(기본 거부).",
    )
    parser.add_argument("--batch-out-log-dir", default=None, help="manifest/summary용 별도 로그 디렉토리(기본: --out 또는 <batch temp>).")
    parser.add_argument(
        "--providers",
        default=None,
        help=(
            "provider 가로분산. 형식: "
            "'provider:model,provider:model'(모델 ID의 ':'는 첫 ':'만 구분자로 처리 — "
            "예: openrouter:google/gemma-4-31b-it:free). 입력 순서 기준 "
            "라운드로빈으로 항목별 배정한다. 미지정 시 기존 동작(단일 note_pipe.py 기본 "
            "provider/model) 보존. Gemini는 통합 dispatcher의 streaming 경로로 지원한다. "
            f"저RPM 백업({', '.join(sorted(_LOW_RPM_WARNING_PROVIDERS))} 등)을 넣으면 "
            "배치 전체 처리 속도가 해당 RPM으로 하향 평준화된다."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=_VALID_GENERATION_MODES,
        default="high_quality",
        help=(
            "배치 노트 생성 모드: high_quality(기본값 — 무료 Helium 20편 → Hydrogen 20편 자동 이어가기, "
            "한 편에 한 번 쓰기) | standard(일반품질 — Flash 3.8 이하 저품질 폴백 풀) | "
            "subscription(구독 — Antigravity(agy)만 열림; Claude·Codex·Grok는 잠금)."
        ),
    )
    parser.add_argument(
        "--prefer-subscription",
        action="store_true",
        default=False,
        help="무료 40편 한도가 남아 있어도 바로 구독 모드로 최고 품질 노트를 생성합니다(기존 승인 가드 필수).",
    )
    parser.add_argument(
        "--rework-note",
        default=None,
        help="품질에 미달하는 기존 무료 노트(.md) 경로를 지정해 다시 고칩니다.",
    )
    parser.add_argument(
        "--rework-strategy",
        default=None,
        help="재수정 전략 슬롯(b3 전체 1회 재작성 | report_only 검수 보고 전용; b2 동시 수정 거부, b1 미구현).",
    )
    subscription_group = parser.add_argument_group(
        "구독 모드(Antigravity agy만 열림 · Claude/Codex/Grok 잠금)",
        "지금은 Antigravity(agy) 구독만 사용할 수 있으며 Claude·Codex·Grok는 종료 코드 1로 차단됩니다. "
        "승인·시각·벤더·모델·편수 옵션은 구독 경로에 필요합니다.",
    )
    subscription_group.add_argument(
        "--subscription-vendor",
        default=DEFAULT_SUBSCRIPTION_VENDOR,
        help=f"구독 모드 배치 벤더(기본 {DEFAULT_SUBSCRIPTION_VENDOR}).",
    )
    subscription_group.add_argument(
        "--subscription-model",
        default=DEFAULT_SUBSCRIPTION_MODEL,
        help=f"구독 모드 배치 모델(기본 {DEFAULT_SUBSCRIPTION_MODEL}).",
    )
    subscription_group.add_argument(
        "--subscription-critic-policy",
        choices=VALID_SUBSCRIPTION_CRITIC_POLICIES,
        default=DEFAULT_SUBSCRIPTION_CRITIC_POLICY,
        help=f"구독 모드 배치 검수 정책(기본 {DEFAULT_SUBSCRIPTION_CRITIC_POLICY}).",
    )
    subscription_group.add_argument(
        "--subscription-approval-text",
        default=None,
        help="구독 모드 일괄 실행 사용자 승인 발화 원문(없으면 호출 0회 정지).",
    )
    subscription_group.add_argument(
        "--subscription-approved-at",
        default=None,
        help="구독 모드 일괄 실행 사용자 승인 시각(ISO-8601, 없으면 호출 0회 정지).",
    )
    subscription_group.add_argument(
        "--subscription-approved-vendor",
        default=None,
        help="승인된 구독 벤더(불일치 시 호출 0회 정지).",
    )
    subscription_group.add_argument(
        "--subscription-approved-model",
        default=None,
        help="승인된 구독 모델(불일치 시 호출 0회 정지).",
    )
    subscription_group.add_argument(
        "--subscription-max-notes",
        type=int,
        default=None,
        help="구독 모드 일괄 실행 사용자 승인 최대 편 수(초과 지점에서 호출 0회 정지).",
    )

    return parser


def _resolve_fetch_cmd_template(args: argparse.Namespace) -> list[str]:
    if args.fetch_cmd:
        return args.fetch_cmd.split()
    return list(DEFAULT_FETCH_CMD_TEMPLATE)


def _load_items(args: argparse.Namespace) -> list[QueueItem]:
    if args.urls:
        items = parse_url_list(Path(args.urls))
        # URL 목록은 --profile을 일괄 적용(계약 §3 — 큐 JSONL만 항목별 profile 지원).
        items = [
            QueueItem(
                index=i.index,
                url=i.url,
                name=i.name,
                profile=args.profile,
                source_kind=i.source_kind,
            ) for i in items
        ]
        return items
    return parse_queue_jsonl(Path(args.queue))


def _is_path_inside_vault_inbox(candidate: Path) -> bool:
    vault_inbox = _resolve_vault_inbox()
    if vault_inbox is None:
        return False
    vault_resolved = vault_inbox.resolve()
    cand_resolved = candidate.resolve()
    return cand_resolved == vault_resolved or cand_resolved.is_relative_to(vault_resolved)


def _validate_vault_args(args: argparse.Namespace, items: list[QueueItem], parser: argparse.ArgumentParser) -> None:
    is_dry_run = bool(getattr(args, "dry_run", False))
    if is_dry_run and args.commit_vault:
        parser.error("--dry-run과 --commit-vault는 함께 사용할 수 없습니다.")
    if is_dry_run or (args.vault and not args.commit_vault):
        preview_dir_raw = getattr(args, "batch_out_log_dir", None) or (
            getattr(args, "out", None) if is_dry_run else None
        )
        if preview_dir_raw and _is_path_inside_vault_inbox(Path(preview_dir_raw)):
            parser.error(
                f"dry-run 출력 디렉터리({preview_dir_raw})로 실볼트({_resolve_vault_inbox()}) 경로를 지정할 수 없습니다."
            )
    if not args.vault:
        return
    if args.commit_vault:
        if args.max_vault_writes < 1:
            parser.error("--max-vault-writes는 1 이상이어야 합니다.")
        missing_name_items = [i for i in items if not i.name]
        if missing_name_items:
            parser.error(
                "--vault --commit-vault 모드는 모든 큐 항목에 'name'이 필요합니다 "
                f"(name 누락 {len(missing_name_items)}건, 예: item #{missing_name_items[0].index})."
            )


def main(argv: list[str] | None = None) -> None:
    _reconfigure_utf8_streams()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.mode == "subscription" or getattr(args, "prefer_subscription", False):
        # 큐 읽기·dry-run보다 먼저 벤더별 잠금을 본다(Antigravity agy만 열림, Claude·Codex·Grok 잠금).
        try:
            require_subscription_mode_unlocked(
                getattr(args, "subscription_vendor", DEFAULT_SUBSCRIPTION_VENDOR)
            )
        except SubscriptionModeError as exc:
            logger.error("%s", exc)
            raise SystemExit(1) from exc

    # 배치 모든 모드에서 b2 동시 수정 전략을 큐 읽기 전에 즉시 거부한다.
    try:
        resolve_repair_strategy(getattr(args, "rework_strategy", None), env_file=_active_env_file())
    except HighQualityConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc

    try:
        items = _load_items(args)
    except (BatchConfigError, QueueParseError) as exc:
        logger.error("%s", exc)
        raise SystemExit(2) from exc

    providers: list[tuple[str, str]] | None = None
    # `is not None`으로 빈 문자열도 파싱 단계로
    # 보낸다 — 기존 `if args.providers:`는 `--providers ""`(falsy)를 조용히
    # "미지정"으로 취급해 우회시켰다. 빈 문자열은 parse_providers_spec의
    # 명확한 ProviderSpecError를 타야 한다.
    if args.providers is not None:
        try:
            providers = parse_providers_spec(args.providers)
        except ProviderSpecError as exc:
            logger.error("%s", exc)
            raise SystemExit(2) from exc
        warning = low_rpm_warning_message(providers)
        if warning:
            logger.warning("%s", warning)

    try:
        if args.vault:
            _require_vault_inbox()
        _validate_vault_args(args, items, parser)
    except BatchConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc

    if args.dry_run or (args.vault and not args.commit_vault):
        # dry-run/preview 모드(계약 §4) — 예상 대상 파일명·배정·충돌 여부를 점검하고
        # 실제 fetch/pipe 및 실볼트 쓰기는 수행하지 않는다.
        try:
            _run_vault_dry_run(items, args, providers=providers)
        except BatchConfigError as exc:
            logger.error("%s", exc)
            raise SystemExit(1) from exc
        return

    batch_out_dir = _resolve_batch_out_dir(args)

    config = RunnerConfig(
        out_dir=Path(args.out) if args.out else None,
        vault=args.vault,
        commit_vault=args.commit_vault,
        max_vault_writes=args.max_vault_writes,
        allow_unverified_vault=args.allow_unverified_vault,
        fetch_cmd_template=_resolve_fetch_cmd_template(args),
        retry_count=args.retry,
        batch_out_dir=batch_out_dir,
        providers=providers,
        mode=getattr(args, "mode", "high_quality") or "high_quality",
        prefer_subscription=bool(getattr(args, "prefer_subscription", False)),
        rework_note=getattr(args, "rework_note", None),
        rework_strategy=getattr(args, "rework_strategy", None),
        subscription_vendor=getattr(args, "subscription_vendor", DEFAULT_SUBSCRIPTION_VENDOR),
        subscription_model=getattr(args, "subscription_model", DEFAULT_SUBSCRIPTION_MODEL),
        subscription_critic_policy=getattr(
            args, "subscription_critic_policy", DEFAULT_SUBSCRIPTION_CRITIC_POLICY
        ),
        subscription_approval_text=getattr(args, "subscription_approval_text", None),
        subscription_approved_at=getattr(args, "subscription_approved_at", None),
        subscription_approved_vendor=getattr(args, "subscription_approved_vendor", None),
        subscription_approved_model=getattr(args, "subscription_approved_model", None),
        subscription_max_notes=getattr(args, "subscription_max_notes", None),
    )

    try:
        results = run_batch(items, config=config)
    except (SubscriptionModeError, HighQualityConfigError) as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc

    all_records = [record for result in results for record in result.records]
    write_manifest(all_records, batch_out_dir / "manifest.jsonl")
    summary = write_summary(results, batch_out_dir / "summary.json")

    logger.info(
        "batch 완료: total=%s verified=%s unverified=%s hard_failure=%s no_synthesis_source=%s",
        summary["total"],
        summary["verified"],
        summary["unverified"],
        summary["hard_failure"],
        summary["no_synthesis_source"],
    )

    raise SystemExit(_aggregate_exit_code(results))


def run_batch(
    items: list[QueueItem],
    *,
    config: RunnerConfig,
    fetch_fn: Callable[[list[str]], dict] | None = None,
    pipe_fn: Callable[[list[str]], PipeInvocationResult] | None = None,
    free_first: bool = True,
) -> list[ItemResult]:
    """항목 리스트를 순회 실행한다(한 항목 실패가 나머지를 막지 않는다, 계약 §3)."""
    # 전 모드(standard/high_quality/subscription/rework)에서 b2 동시 수정 전략 즉시 거부
    resolve_repair_strategy(config.rework_strategy, env_file=_active_env_file())
    if config.vault and config.commit_vault:
        _require_vault_inbox()

    # 구독 모드 사전 승인·허용 모델 엄격 검증(미승인·차단 모델 시 호출 0회 정지)
    subscription_max_notes: int | None = None
    if config.mode == "subscription" or config.prefer_subscription:
        spec = resolve_subscription_model(config.subscription_vendor, config.subscription_model)
        if config.subscription_max_notes is None:
            raise SubscriptionApprovalRequiredError(
                "구독 모드 일괄 실행은 --subscription-max-notes 승인이 필수입니다. 호출 0회로 중단합니다."
            )
        effective_critic_policy, _converted_from = resolve_effective_subscription_critic_policy(
            spec, config.subscription_critic_policy
        )
        validate_subscription_approval(
            spec=spec,
            approval_text=config.subscription_approval_text,
            approved_at=config.subscription_approved_at,
            approved_vendor=config.subscription_approved_vendor,
            approved_model=config.subscription_approved_model,
            max_notes=config.subscription_max_notes,
            requested_notes=1,
            critic_policy=effective_critic_policy,
        )
        subscription_max_notes = int(config.subscription_max_notes)

    elif config.mode == "high_quality":
        hq_cfg = None
        try:
            hq_cfg = load_high_quality_config(env_file=_active_env_file())
        except HighQualityConfigError:
            # free_first에서 writer 미설정 + critic 슬롯이 명시 설정된 경우만 agy 크리틱 승인 가드를 적용한다.
            if free_first:
                try:
                    explicit_critic_slots = load_high_quality_critic_slots(
                        env_file=_active_env_file(),
                        allow_default=False,
                    )
                except HighQualityConfigError:
                    explicit_critic_slots = ()
                if explicit_critic_slots:
                    try:
                        cand_cfg = load_high_quality_config(
                            env_file=_active_env_file(),
                            allow_default_free_pool=True,
                        )
                    except HighQualityConfigError:
                        cand_cfg = None
                    if cand_cfg is not None and cand_cfg.critic_slots:
                        hq_cfg = cand_cfg
            # 오류 문구가 아니라 raw HIGH_QUALITY_* 값에 구독 벤더·별칭이 들었는지 직접 판정한다.
            if hq_cfg is None and raw_high_quality_env_has_subscription_route(env_file=_active_env_file()):
                raise
        if hq_cfg is not None:
            candidate_routes = (
                ((slot.provider, slot.model) for slot in hq_cfg.critic_slots)
                if free_first
                else (
                    (hq_cfg.writer.provider, hq_cfg.writer.model),
                    *((slot.provider, slot.model) for slot in hq_cfg.critic_slots),
                )
            )
            agy_models: list[str] = []
            for candidate_provider, candidate_model in candidate_routes:
                if candidate_provider.lower() == "agy":
                    norm_m = candidate_model.strip().lower()
                    if norm_m not in agy_models:
                        agy_models.append(norm_m)
            if agy_models:
                if config.subscription_max_notes is None:
                    raise SubscriptionApprovalRequiredError(
                        "고품질 모드 agy 일괄 실행은 --subscription-max-notes 승인이 필수입니다. 호출 0회로 중단합니다."
                    )
                for agy_model in agy_models:
                    agy_spec = build_agy_high_quality_estimation_spec(agy_model)
                    validate_subscription_approval(
                        spec=agy_spec,
                        approval_text=config.subscription_approval_text,
                        approved_at=config.subscription_approved_at,
                        approved_vendor=config.subscription_approved_vendor,
                        approved_model=config.subscription_approved_model,
                        max_notes=config.subscription_max_notes,
                        requested_notes=1,
                        critic_policy="high_quality_flash",
                    )
                subscription_max_notes = int(config.subscription_max_notes)

    vault_write_count = [0]
    subscription_dispatched = 0
    results: list[ItemResult] = []
    # 입력 순서 기준 라운드로빈으로
    # 배치 시작 시 1회 결정적으로 배정한다(같은 큐+같은 --providers -> 같은 배정).
    assignment_map = assign_providers_round_robin(items, config.providers or [])
    for idx_pos, item in enumerate(items):
        assigned = assignment_map.get(item.index)
        assigned_provider, assigned_model = assigned if assigned is not None else (None, None)

        # 구독·고품질 agy 모드 승인 최대 편 수 도달 시 초과 지점에서 모델 호출 0회로 즉시 정지
        if (
            config.mode in {"subscription", "high_quality"}
            and subscription_max_notes is not None
            and subscription_dispatched >= subscription_max_notes
        ):
            now = _now_iso()
            for rem_item in items[idx_pos:]:
                rem_id = f"{rem_item.index:04d}-{sanitize_for_filename(rem_item.name or _stable_id_from_url(rem_item.url, rem_item.index))}"
                results.append(
                    ItemResult(
                        item=rem_item,
                        item_id=rem_id,
                        outcome=_OUTCOME_HARD_FAILURE,
                        note_path=None,
                        records=[
                            ManifestRecord(
                                item_id=rem_id,
                                url=rem_item.url,
                                name=rem_item.name,
                                profile=rem_item.profile,
                                attempt=1,
                                fetch_status="skipped",
                                pipe_exit_code=None,
                                verified=None,
                                note_path=None,
                                error_kind="subscription_max_notes_exceeded",
                                error_message=(
                                    f"구독 모드 승인 최대 편 수({subscription_max_notes}편) 초과로 "
                                    "호출 0회 정지했습니다."
                                ),
                                usage_measured=False,
                                usage_estimated=False,
                                started_at=now,
                                finished_at=now,
                                assigned_provider=assigned_provider,
                                assigned_model=assigned_model,
                                source_kind=rem_item.source_kind,
                            )
                        ],
                    )
                )
            break

        try:
            result = process_item(
                item,
                config=config,
                fetch_fn=fetch_fn,
                pipe_fn=pipe_fn,
                vault_write_count=vault_write_count,
                assigned_provider=assigned_provider,
                assigned_model=assigned_model,
                providers=config.providers,
            )
        except Exception as exc:  # noqa: BLE001 — 항목 단위 격리(계약 §3 "한 항목 실패가 전체를 중단하지 않는다").
            logger.exception("item #%s 처리 중 예기치 않은 예외: %s", item.index, exc)
            item_id = f"{item.index:04d}-{sanitize_for_filename(item.name or _stable_id_from_url(item.url, item.index))}"
            now = _now_iso()
            result = ItemResult(
                item=item,
                item_id=item_id,
                outcome=_OUTCOME_HARD_FAILURE,
                note_path=None,
                records=[
                    ManifestRecord(
                        item_id=item_id,
                        url=item.url,
                        name=item.name,
                        profile=item.profile,
                        attempt=1,
                        fetch_status="unknown",
                        pipe_exit_code=None,
                        verified=None,
                        note_path=None,
                        error_kind="unexpected_exception",
                        error_message=str(exc),
                        usage_measured=False,
                        usage_estimated=False,
                        started_at=now,
                        finished_at=now,
                        # 이미 계산돼 있는
                        # 배정 정보를 폴백 레코드에도 전달해 어느 항목이
                        # 어느 provider/model에 배정된 채로 unexpected
                        # exception을 만났는지 manifest에서 추적 가능하게 한다.
                        assigned_provider=assigned_provider,
                        assigned_model=assigned_model,
                        source_kind=item.source_kind,
                    )
                ],
            )
        results.append(result)

        if (
            config.mode in {"subscription", "high_quality"}
            and subscription_max_notes is not None
            and result.outcome not in {
                _OUTCOME_NO_SYNTHESIS_SOURCE,
                _OUTCOME_RECOLLECT_REQUIRED,
            }
        ):
            if any(rec.pipe_exit_code is not None for rec in result.records):
                subscription_dispatched += 1

        # 무료 고품질 기본 40편(Helium 20 + Hydrogen 20) 소진(deferred_quota) 시 Flash 3.8 이하 저품질 경로로 자동 전환하지 않고 즉시 정지
        if config.mode == "high_quality" and result.outcome == _OUTCOME_DEFERRED_QUOTA:
            now = _now_iso()
            for rem_item in items[idx_pos + 1 :]:
                rem_id = f"{rem_item.index:04d}-{sanitize_for_filename(rem_item.name or _stable_id_from_url(rem_item.url, rem_item.index))}"
                results.append(
                    ItemResult(
                        item=rem_item,
                        item_id=rem_id,
                        outcome=_OUTCOME_DEFERRED_QUOTA,
                        note_path=None,
                        records=[
                            ManifestRecord(
                                item_id=rem_id,
                                url=rem_item.url,
                                name=rem_item.name,
                                profile=rem_item.profile,
                                attempt=1,
                                fetch_status="deferred",
                                pipe_exit_code=None,
                                verified=None,
                                note_path=None,
                                error_kind="deferred_quota",
                                error_message=(
                                    "무료 고품질 기본 40편(Helium 20 + Hydrogen 20) 소진으로 "
                                    "Flash 3.8 이하 저품질 경로 전환 없이 deferred_quota 대기 기록 후 정지했습니다."
                                ),
                                usage_measured=False,
                                usage_estimated=False,
                                started_at=now,
                                finished_at=now,
                                assigned_provider=assigned_provider,
                                assigned_model=assigned_model,
                                source_kind=rem_item.source_kind,
                            )
                        ],
                    )
                )
            break
    return results


def _aggregate_exit_code(results: list[ItemResult]) -> int:
    """계약 §3 — 전부 verified: 0 / hard failure 없이 unverified만 있음: 1 /
    hard failure 하나 이상: 2."""
    if any(r.outcome == _OUTCOME_HARD_FAILURE for r in results):
        return 2
    if any(r.outcome == _OUTCOME_UNVERIFIED for r in results):
        return 1
    return 0


def _resolve_batch_out_dir(args: argparse.Namespace) -> Path:
    if getattr(args, "batch_out_log_dir", None):
        return Path(args.batch_out_log_dir)
    if getattr(args, "out", None):
        return Path(args.out)
    return Path(".out") / "batch"


def _run_vault_dry_run(
    items: list[QueueItem],
    args: argparse.Namespace,
    *,
    providers: list[tuple[str, str]] | None = None,
) -> dict[str, object]:
    """`--dry-run` 또는 `--vault`(`--commit-vault` 미지정) 실행 시 실제 fetch/pipe 및
    실볼트 쓰기 없이 대상 파일명·source_kind·배정 모델·충돌 여부를 미리 점검한다.

    `--vault`가 지정되면 `DEFAULT_VAULT_INBOX` 기준 이름·충돌을 점검하고, `--out`으로만
    `--dry-run`을 실행하면 `<out>/notes/` 스테이징 대상 파일명을 계산한다.
    `--out`(명시 `--dry-run`과 조합 시) 또는 `--batch-out-log-dir`이 주어지면
    실볼트 바깥 해당 디렉터리에 `dry_run_manifest.jsonl`과 `dry_run_summary.json`을 기록한다.
    """
    is_vault_mode = bool(getattr(args, "vault", False))
    vault_inbox = _require_vault_inbox() if is_vault_mode else None
    staging_notes_dir = (_resolve_batch_out_dir(args) / "notes") if not is_vault_mode else None
    print("[dry-run] 실제 fetch/note_pipe 및 실볼트 쓰기 없이 대상 파일명과 충돌 여부를 미리 점검합니다.")
    assignment_map = assign_providers_round_robin(items, providers or [])
    seen_names: dict[str, int] = {}
    records: list[dict[str, object]] = []
    counts = {
        "ready": 0,
        "vault_conflict": 0,
        "duplicate_name": 0,
        "missing_name": 0,
        "invalid_name": 0,
    }
    source_kind_counts: dict[str, int] = {"transcript": 0, "text_post": 0, "auto": 0}

    for item in items:
        item_id = f"{item.index:04d}-{sanitize_for_filename(item.name or _stable_id_from_url(item.url, item.index))}"
        assigned = assignment_map.get(item.index)
        assigned_provider, assigned_model = assigned if assigned is not None else (None, None)
        sk_key = item.source_kind if item.source_kind in ("transcript", "text_post") else "auto"
        source_kind_counts[sk_key] = source_kind_counts.get(sk_key, 0) + 1

        sanitized_name: str | None = None
        target_path_str: str | None = None
        vault_exists = False
        duplicate_in_queue = False
        error_message: str | None = None
        issues: list[str] = []

        if not is_vault_mode:
            effective_name = item.name or _stable_id_from_url(item.url, item.index)
            name_display = effective_name
            sanitized_name = sanitize_for_filename(effective_name)
            base_notes_dir = staging_notes_dir or (Path(".out") / "batch" / "notes")
            target_path = base_notes_dir / f"{sanitized_name}.md"
            target_path_str = str(target_path)
            target_display = target_path_str
            folded = sanitized_name.casefold()
            if folded in seen_names:
                duplicate_in_queue = True
                issues.append("duplicate_name")
                status = "duplicate_name"
            else:
                seen_names[folded] = item.index
                status = "ready"
        elif not item.name:
            status = "missing_name"
            issues.append("missing_name")
            name_display = "(NAME 필수 — 실볼트 모드는 큐 항목에 name이 있어야 합니다)"
            target_display = str(vault_inbox / "MISSING-NAME.md")
        else:
            name_display = item.name
            try:
                sanitized_name = sanitize_vault_note_name(item.name)
            except VaultNameError as exc:
                status = "invalid_name"
                issues.append("invalid_name")
                error_message = str(exc)
                target_display = f"<VaultNameError: {exc}>"
            else:
                target_path = vault_inbox / f"{sanitized_name}.md"
                target_path_str = str(target_path)
                target_display = target_path_str
                folded = sanitized_name.casefold()
                if folded in seen_names:
                    duplicate_in_queue = True
                    issues.append("duplicate_name")
                else:
                    seen_names[folded] = item.index
                if target_path.exists():
                    vault_exists = True
                    issues.append("vault_conflict")
                if vault_exists:
                    status = "vault_conflict"
                elif duplicate_in_queue:
                    status = "duplicate_name"
                else:
                    status = "ready"

        counts[status] += 1
        model_display = (
            f"{assigned_provider}:{assigned_model}"
            if assigned_provider and assigned_model
            else "default"
        )
        print(
            f"  #{item.index:04d} url={item.url} name={name_display!r} "
            f"profile={item.profile} source_kind={sk_key} model={model_display} "
            f"status={status} -> {target_display}"
        )
        records.append(
            {
                "index": item.index,
                "item_id": item_id,
                "url": item.url,
                "name": item.name,
                "sanitized_name": sanitized_name,
                "target_path": target_path_str,
                "profile": item.profile,
                "source_kind": item.source_kind,
                "assigned_provider": assigned_provider,
                "assigned_model": assigned_model,
                "status": status,
                "issues": issues,
                "vault_exists": vault_exists,
                "duplicate_in_queue": duplicate_in_queue,
                "error_message": error_message,
            }
        )

    summary: dict[str, object] = {
        "dry_run": True,
        "mode": "vault" if is_vault_mode else "staging",
        "vault_inbox": str(vault_inbox) if is_vault_mode else None,
        "total": len(items),
        **counts,
        "source_kind_counts": source_kind_counts,
        "items": [
            {
                "index": r["index"],
                "item_id": r["item_id"],
                "url": r["url"],
                "name": r["name"],
                "target_path": r["target_path"],
                "profile": r["profile"],
                "source_kind": r["source_kind"],
                "assigned_provider": r["assigned_provider"],
                "assigned_model": r["assigned_model"],
                "status": r["status"],
                "issues": r["issues"],
            }
            for r in records
        ],
    }

    is_explicit_dry_run = bool(getattr(args, "dry_run", False))
    preview_dir_raw = getattr(args, "batch_out_log_dir", None) or (
        getattr(args, "out", None) if is_explicit_dry_run else None
    )
    if preview_dir_raw:
        preview_dir = Path(preview_dir_raw)
        if _is_path_inside_vault_inbox(preview_dir):
            raise BatchConfigError(
                f"dry-run 출력 디렉터리({preview_dir})로 실볼트({vault_inbox or _resolve_vault_inbox()}) 경로를 지정할 수 없습니다."
            )
        preview_dir.mkdir(parents=True, exist_ok=True)
        manifest_lines = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
        (preview_dir / "dry_run_manifest.jsonl").write_text(
            (manifest_lines + "\n") if manifest_lines else "",
            encoding="utf-8",
        )
        (preview_dir / "dry_run_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return summary


def _reconfigure_utf8_streams() -> None:
    """Windows 기본 콘솔(cp949)에서 한국어 로그/에러가 mojibake 되는 것을 막는다
    (note_pipe.py `_reconfigure_utf8_streams` 선례 그대로)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    main()
