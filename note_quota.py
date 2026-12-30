"""고품질 모드(Mode 1) 태평양 자정 기준 일일 요청 쿼터 관리 및 비공개 라우트 로더.

설계 불변식:
- 일일 초기화 기준은 태평양 표준시/일광절약시간(`America/Los_Angeles`) 자정이다.
  Windows 환경에서 `tzdata` 패키지가 없더라도 표준 라이브러리만으로 미국 태평양
  DST 규칙(3월 둘째 일요일 02:00 PST ~ 11월 첫째 일요일 02:00 PDT)을 정확히 계산한다.
- 상태 파일은 볼트 및 Git 작업 트리 밖 로컬 상태 경로
  (`%LOCALAPPDATA%/NoteFactory/quota_state.json`, 테스트용 `NOTEFACTORY_QUOTA_STATE_PATH`
  오버라이드 지원)에 임시 파일 + `os.replace()`로 원자적으로 저장한다.
- 실패·타임아웃 요청도 공급자 일일 한도를 소모할 수 있으므로 실제 요청 발사 직전에
  선차감(+1) 기록한다.
- 고품질 쓰기/검수 모델 경로는 로컬 비공개 설정(`.env.local` 또는 환경변수
  `HIGH_QUALITY_WRITER_ROUTE`, `HIGH_QUALITY_CRITIC_ROUTES`)으로 재지정할 수 있으며,
  기본 무료 풀·크리틱 체인 외 임의 비공개 모델 버전 문자열을 하드코딩하지 않는다.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from free_llm import (
    SUBSCRIPTION_VENDOR_ALIASES,
    SUBSCRIPTION_VENDORS,
    is_high_quality_allowed_agy_route,
)
from note_run_record import (
    NOTEFACTORY_HOME_ENV_KEY,
    _atomic_write_bytes,
    get_notefactory_home,
    resolve_env_file,
)

_NON_HTTP_CODE_RE = re.compile(
    r"\b(?:exit(?:ed\s+with)?|return)[\s_-]+code[\s:=]*429\b",
    re.IGNORECASE,
)
_RATE_LIMIT_MSG_RE = re.compile(
    r"(?:"
    r"\bhttp(?:/\d(?:\.\d)?)?[\s/-]*429\b"
    r"|\bstatus(?:[\s_-]*code)?[\s:=]*429\b"
    r"|\b(?:error[\s_-]*code|code)[\s:=]*429\b"
    r"|\btoo\s+many\s+requests\b"
    r"|\brate[\s_-]?limit(?:s|ed|ing)?\b"
    r"|\bresource[\s_-]?exhausted\b"
    r")",
    re.IGNORECASE,
)
_RAW_FIRST_TOKEN_RE = re.compile(r"[\s/|,;:]+")
_PACIFIC_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
logger = logging.getLogger(__name__)

QUOTA_STATE_SCHEMA = "notefactory-quota-state/v1"
HIGH_QUALITY_WRITER_DAILY_LIMIT = 20
DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT = 20
DEFAULT_FREE_HIGH_QUALITY_WRITER_ROUTES: tuple[tuple[str, str], ...] = (
    ("gemini", "gemini-4-helium"),
    ("gemini", "gemini-4-hydrogen"),
)
HIGH_QUALITY_TOTAL_FREE_DAILY_LIMIT = (
    DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT
    * len(DEFAULT_FREE_HIGH_QUALITY_WRITER_ROUTES)
)
# 기본 검사(크리틱) 체인: 3.8 Flash -> 3.7 Flash -> 3.6 Flash(다 쓰면 바로 아래 판).
# 무료 Helium/Hydrogen 하루 몫은 쓰기 전용이며 검사 슬롯에 절대 사용하지 않는다.
DEFAULT_HIGH_QUALITY_CRITIC_ROUTES: tuple[tuple[str, str], ...] = (
    ("gemini", "gemini-3.8-flash"),
    ("gemini", "gemini-3.7-flash"),
    ("gemini", "gemini-3.6-flash"),
)
DEFAULT_HIGH_QUALITY_CRITIC_MODEL_SLOT = ",".join(
    f"{provider}:{model}" for provider, model in DEFAULT_HIGH_QUALITY_CRITIC_ROUTES
)
HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP = 20
HIGH_QUALITY_EXHAUSTED_PROMPT = (
    "오늘 무료 고품질 40편(Helium 20편 + Hydrogen 20편)을 모두 썼습니다. "
    "이어서 Flash 3.8 이하(3.8 포함) 모델로 만들면 [저품질] 노트가 생성됩니다. "
    "저품질로 만들까요?"
)

# 크리틱 모델·고치는 방식 교체 슬롯(기본값은 비우지 않고 「미지정」).
UNCONFIRMED_SLOT_VALUE = "미지정"
UNCONFIRMED_SLOT_LABEL = "「미지정」"
CRITIC_MODEL_SLOT_ENV_KEY = "NOTEFACTORY_CRITIC_MODEL_SLOT"
REPAIR_STRATEGY_ENV_KEY = "NOTEFACTORY_REPAIR_STRATEGY"
EXCLUDED_REPAIR_STRATEGIES = frozenset(
    {"b2", "simultaneous", "critic_and_repair_together"}
)
VALID_REPAIR_STRATEGIES = frozenset(
    {UNCONFIRMED_SLOT_VALUE, "none", "report_only", "b1", "b3"}
)

HIGH_QUALITY_WRITER_ENV_KEY = "HIGH_QUALITY_WRITER_ROUTE"
HIGH_QUALITY_CRITIC_ENV_KEY = "HIGH_QUALITY_CRITIC_ROUTES"
HIGH_QUALITY_CRITIC_CAPS_ENV_KEY = "HIGH_QUALITY_CRITIC_DAILY_CAPS"
QUOTA_STATE_PATH_ENV_KEY = "NOTEFACTORY_QUOTA_STATE_PATH"

REPO_ROOT = Path(__file__).resolve().parent


class HighQualityConfigError(RuntimeError):
    """고품질 모드 비공개 라우트 설정 누락·형식 오류(fail-closed)."""


class QuotaStateCorruptError(OSError):
    """쿼터 상태 파일 읽기 실패·JSON/스키마 손상 시 fail-closed 정지 예외(0회 리셋 금지)."""


class HighQualityQuotaExhaustedError(RuntimeError):
    """당일 무료 고품질 쓰기 일일 요청 한도 소진 시 호출 0회 정지 예외."""

    def __init__(
        self,
        route_key: str,
        *,
        used: int,
        limit: int,
        pacific_date: str,
        prompt_message: str = HIGH_QUALITY_EXHAUSTED_PROMPT,
    ) -> None:
        super().__init__(prompt_message)
        self.route_key = route_key
        self.used = used
        self.limit = limit
        self.pacific_date = pacific_date
        self.prompt_message = prompt_message


@dataclass(frozen=True)
class HighQualityRoute:
    """고품질 쓰기 단일 라우트(provider:model)."""

    provider: str
    model: str

    @property
    def route_key(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass(frozen=True)
class CriticRouteSlot:
    """고품질 검수 폴백 체인의 단일 슬롯.

    - `cap_mode == "daily"`: 당일 요청 수가 `daily_cap`(기본 20회) 미만일 때만 사용.
    - `cap_mode == "http_429"`: 사전 횟수 제한 없이 호출하되 HTTP 429(rate-limited)
      수신 시 당일 `exhausted_by_429`로 표시해 소진 처리.
    """

    slot_index: int
    provider: str
    model: str
    cap_mode: str  # "daily" | "http_429"
    daily_cap: int | None

    @property
    def route_key(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass(frozen=True)
class HighQualityConfig:
    """`.env.local` / 환경변수에서 로드된 고품질 모드 라우트 구성."""

    writer: HighQualityRoute
    critic_slots: tuple[CriticRouteSlot, ...]
    writer_daily_limit: int = HIGH_QUALITY_WRITER_DAILY_LIMIT
    writer_pool: tuple[HighQualityRoute, ...] = ()

    @property
    def effective_writer_pool(self) -> tuple[HighQualityRoute, ...]:
        """다중 무료 풀(Helium 20 → Hydrogen 20)이 없으면 단일 `writer` 튜플을 반환한다."""
        return self.writer_pool if self.writer_pool else (self.writer,)


def _nth_sunday_of_month(year: int, month: int, nth: int) -> date:
    """특정 연·월의 nth번째 일요일 날짜를 계산한다."""
    first = date(year, month, 1)
    # weekday(): Monday=0 ... Sunday=6
    offset = (6 - first.weekday()) % 7
    day = 1 + offset + (nth - 1) * 7
    return date(year, month, day)


def _pacific_offset_fallback(utc_dt: datetime) -> timezone:
    """Windows 등에서 `tzdata`가 없을 때 미국 태평양(PST/PDT) 오프셋을 계산한다.

    미국 현행 DST 규칙(2007~):
    - 시작: 3월 둘째 일요일 02:00 PST (= 10:00 UTC) -> PDT (UTC-7)
    - 종료: 11월 첫째 일요일 02:00 PDT (= 09:00 UTC) -> PST (UTC-8)
    """
    year = utc_dt.year
    dst_start_utc = datetime.combine(
        _nth_sunday_of_month(year, 3, 2),
        datetime.min.time(),
        tzinfo=timezone.utc,
    ) + timedelta(hours=10)
    dst_end_utc = datetime.combine(
        _nth_sunday_of_month(year, 11, 1),
        datetime.min.time(),
        tzinfo=timezone.utc,
    ) + timedelta(hours=9)
    if dst_start_utc <= utc_dt < dst_end_utc:
        return timezone(timedelta(hours=-7), name="PDT")
    return timezone(timedelta(hours=-8), name="PST")


def to_pacific_datetime(now_utc: datetime | None = None) -> datetime:
    """UTC 시각을 태평양 표준시/일광절약시간(`America/Los_Angeles`) 시각으로 변환한다."""
    if now_utc is None:
        utc_dt = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        utc_dt = now_utc.replace(tzinfo=timezone.utc)
    else:
        utc_dt = now_utc.astimezone(timezone.utc)
    try:
        tz = ZoneInfo("America/Los_Angeles")
        return utc_dt.astimezone(tz)
    except ZoneInfoNotFoundError:
        return utc_dt.astimezone(_pacific_offset_fallback(utc_dt))


def current_pacific_date(now_utc: datetime | None = None) -> str:
    """현재(또는 지정 UTC 시각)의 태평양 날짜(`YYYY-MM-DD`)를 반환한다."""
    return to_pacific_datetime(now_utc).strftime("%Y-%m-%d")


def is_agy_subscription_route(route_key: str) -> bool:
    """Antigravity 구독 경로(`agy:<model>`)인지 판정한다.

    일일 20회 상한은 무료 Gemini API 한도에만 적용하며, `agy:` 구독 경로는
    실제 HTTP 429(rate-limited) 응답 시에만 정지한다.
    """
    if not isinstance(route_key, str) or ":" not in route_key:
        return False
    provider, model = route_key.split(":", 1)
    return provider.strip().lower() == "agy" and bool(model.strip())


def resolve_quota_state_path(state_path: Path | str | None = None) -> Path:
    """볼트 및 저장소 외부의 고품질 쿼터 상태 파일 경로를 반환한다."""
    if state_path is not None:
        return Path(state_path)
    env_override = os.environ.get(QUOTA_STATE_PATH_ENV_KEY, "").strip()
    if env_override:
        return Path(env_override)
    home_override = os.environ.get(NOTEFACTORY_HOME_ENV_KEY, "").strip()
    if home_override:
        return get_notefactory_home() / "quota_state.json"
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "NoteFactory" / "quota_state.json"
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "NoteFactory" / "quota_state.json"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state) / "notefactory" / "quota_state.json"
    return Path.home() / ".local" / "state" / "notefactory" / "quota_state.json"


def _read_env_file_values(env_file: Path) -> dict[str, str]:
    """`.env.local`에서 KEY=VALUE 쌍만 안전하게 읽는다(비밀키 로깅 금지)."""
    values: dict[str, str] = {}
    if not env_file.is_file():
        return values
    try:
        raw_text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _parse_provider_model(raw: str, *, field_name: str) -> tuple[str, str]:
    text = raw.strip()
    if ":" not in text:
        raise HighQualityConfigError(
            f"{field_name} 항목은 'provider:model' 형식이어야 합니다: {raw!r}"
        )
    provider, model = text.split(":", 1)
    provider = provider.strip()
    model = model.strip()
    if not provider or not model:
        raise HighQualityConfigError(
            f"{field_name} 항목에 provider 또는 model이 비어 있습니다: {raw!r}"
        )
    # 구독 벤더는 원칙적으로 거부하되, 고품질 모드 allowlist를 통과한 agy(Hydrogen·Helium)만
    # 승인·사용량 검사가 붙는 실행기로 넘긴다.
    provider_lower = provider.lower()
    if provider_lower in SUBSCRIPTION_VENDORS or provider_lower in SUBSCRIPTION_VENDOR_ALIASES:
        if not is_high_quality_allowed_agy_route(provider_lower, model):
            blocked_names = sorted(SUBSCRIPTION_VENDORS | SUBSCRIPTION_VENDOR_ALIASES)
            raise HighQualityConfigError(
                f"{field_name}에는 구독 벤더({', '.join(blocked_names)})를 쓸 수 없습니다"
                "(단, agy의 Hydrogen·Helium은 effort 접미사 포함 시 허용): "
                f"{raw!r}. API 경로 또는 허용된 agy 모델을 적으세요. 모델을 부르지 않았습니다."
            )
        provider = provider_lower
        model = model.lower()
    return provider, model


def is_free_high_quality_writer_only_route(provider: str, model: str) -> bool:
    """무료 Helium·Hydrogen 하루 몫은 쓰기 전용이므로 검사(크리틱)에 쓸 수 없다.

    단, Antigravity(`agy`) 구독 경로는 무료 하루 몫과 별개이므로 허용한다
    (예: 40편 뒤 `agy` Helium 쓰기 + Hydrogen 검사).
    """
    norm_provider = (provider or "").strip().lower()
    if norm_provider == "agy":
        return False
    norm_model = (model or "").strip().lower()
    return "helium" in norm_model or "hydrogen" in norm_model


def is_flash_lite_model(model: str) -> bool:
    """Flash-Lite 계열 모델 여부 판정(임의 cap=20 기본 상한 비적용 대상)."""
    return "flash-lite" in (model or "").strip().lower()


def resolve_critic_model_slot(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """크리틱 모델 교체 슬롯 값(미설정·미확정 시 기본값: 3.8 Flash -> 3.7 Flash -> 3.6 Flash)."""
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = resolve_env_file(REPO_ROOT, env_file, environ=env_map)
    file_values = _read_env_file_values(target_env_file)
    for key in (CRITIC_MODEL_SLOT_ENV_KEY, HIGH_QUALITY_CRITIC_ENV_KEY):
        val = (env_map.get(key) or "").strip() or file_values.get(key, "").strip()
        if not val:
            continue
        if key == CRITIC_MODEL_SLOT_ENV_KEY and val == UNCONFIRMED_SLOT_VALUE:
            continue
        return val
    return DEFAULT_HIGH_QUALITY_CRITIC_MODEL_SLOT


def resolve_repair_strategy(
    raw_override: str | None = None,
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """고치는 방식 교체 슬롯 값(기본값: 「미지정」, `b2` 동시 수정 방식은 거부)."""
    if raw_override is not None and raw_override.strip():
        candidate = raw_override.strip()
    else:
        env_map = dict(os.environ if environ is None else environ)
        target_env_file = resolve_env_file(REPO_ROOT, env_file, environ=env_map)
        file_values = _read_env_file_values(target_env_file)
        candidate = (
            (env_map.get(REPAIR_STRATEGY_ENV_KEY) or "").strip()
            or file_values.get(REPAIR_STRATEGY_ENV_KEY, "").strip()
        )
    if not candidate:
        return UNCONFIRMED_SLOT_VALUE
    norm = candidate.lower()
    if norm in EXCLUDED_REPAIR_STRATEGIES:
        raise HighQualityConfigError(
            f"고치는 방식 {candidate!r}(b2 크리틱·수정 동시 출력)는 결과 불량으로 제외되어 사용할 수 없습니다."
        )
    if candidate == UNCONFIRMED_SLOT_VALUE:
        return UNCONFIRMED_SLOT_VALUE
    if norm not in VALID_REPAIR_STRATEGIES:
        allowed = ", ".join(sorted(VALID_REPAIR_STRATEGIES))
        raise HighQualityConfigError(
            f"알 수 없는 고치는 방식({REPAIR_STRATEGY_ENV_KEY}): {candidate!r} (허용: {allowed}; b2 제외)"
        )
    return norm


def format_high_quality_exhausted_prompt(
    writer_pool: tuple[HighQualityRoute, ...] | list[HighQualityRoute],
    *,
    daily_limit: int = DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT,
) -> str:
    """실제 무료 라이터 풀 크기·일일 한도와 일치하는 소진 안내 문구를 반환한다."""
    if not writer_pool:
        return HIGH_QUALITY_EXHAUSTED_PROMPT
    default_pool = load_default_free_high_quality_pool()
    if (
        daily_limit == DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT
        and tuple((r.provider, r.model) for r in writer_pool)
        == tuple((r.provider, r.model) for r in default_pool)
    ):
        return HIGH_QUALITY_EXHAUSTED_PROMPT
    total = len(writer_pool) * int(daily_limit)
    breakdown = " + ".join(f"{r.model} {daily_limit}편" for r in writer_pool)
    return (
        f"오늘 무료 고품질 {total}편({breakdown})을 모두 썼습니다. "
        "이어서 Flash 3.8 이하(3.8 포함) 모델로 만들면 [저품질] 노트가 생성됩니다. "
        "저품질로 만들까요?"
    )


def load_default_free_high_quality_pool() -> tuple[HighQualityRoute, ...]:
    """기본 모드용 무료 고품질 라이터 풀(Helium 20편 → Hydrogen 20편)을 반환한다."""
    return tuple(
        HighQualityRoute(provider=provider, model=model)
        for provider, model in DEFAULT_FREE_HIGH_QUALITY_WRITER_ROUTES
    )


def load_default_high_quality_critic_slots() -> tuple[CriticRouteSlot, ...]:
    """확정 기본 검사(크리틱) 체인(3.8 Flash -> 3.7 Flash -> 3.6 Flash)을 반환한다."""
    return parse_critic_route_slots(DEFAULT_HIGH_QUALITY_CRITIC_MODEL_SLOT)


def select_available_writer_route(
    store: "QuotaStore",
    writer_pool: tuple[HighQualityRoute, ...] | list[HighQualityRoute],
    *,
    daily_limit: int = DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT,
    now_utc: datetime | None = None,
) -> tuple[HighQualityRoute | None, int, bool]:
    """풀을 왼쪽부터 순회해 첫 가용 라우트, 누적 사용 수, 자동 전환 여부를 반환한다."""
    total_used = 0
    selected: HighQualityRoute | None = None
    selected_index = -1
    for idx, route in enumerate(writer_pool):
        available, used = store.can_use_writer(
            route.route_key,
            daily_limit=daily_limit,
            now_utc=now_utc,
        )
        total_used += used
        if selected is None and available:
            selected = route
            selected_index = idx
    return selected, total_used, selected_index > 0


def parse_critic_route_slots(
    raw_routes: str,
    *,
    raw_caps: str = "",
) -> tuple[CriticRouteSlot, ...]:
    """`HIGH_QUALITY_CRITIC_ROUTES` 설정 문자열을 순차 검수 슬롯 목록으로 파싱한다.

    지원 문법:
    - 슬롯 인라인 태그: `provider:model|cap=20`, `provider:model|cap=429`
    - 별도 상한 목록(`HIGH_QUALITY_CRITIC_DAILY_CAPS`): 예) `20,20,20,429`
    - 둘 다 생략 시:
      - `Flash-Lite` 계열은 임의 `cap=20` 없이 HTTP 429 한도 감지(`http_429`)로 해석한다.
      - 비-Lite 모델의 선두 3개 슬롯은 일 20회 카운터(`daily`, 20), 4번째 이후는
        HTTP 429 한도 감지(`http_429`)로 해석한다.
    """
    raw_items = [item.strip() for item in raw_routes.split(",") if item.strip()]
    if not raw_items:
        raise HighQualityConfigError(
            f"{HIGH_QUALITY_CRITIC_ENV_KEY}가 비어 있습니다. .env.local에 고품질 검수 라우트를 설정하십시오."
        )
    cap_overrides = [c.strip() for c in raw_caps.split(",") if c.strip()] if raw_caps else []
    slots: list[CriticRouteSlot] = []
    for idx, entry in enumerate(raw_items, start=1):
        route_part = entry
        inline_cap: str | None = None
        if "|" in entry:
            route_part, _, meta_part = entry.partition("|")
            for token in meta_part.split("|"):
                token = token.strip()
                if not token:
                    continue
                if token.lower().startswith("cap="):
                    inline_cap = token.split("=", 1)[1].strip()
                else:
                    raise HighQualityConfigError(
                        f"{HIGH_QUALITY_CRITIC_ENV_KEY} 슬롯 #{idx}의 알 수 없는 옵션: {token!r}"
                    )
        provider, model = _parse_provider_model(
            route_part, field_name=f"{HIGH_QUALITY_CRITIC_ENV_KEY}[{idx}]"
        )
        if is_free_high_quality_writer_only_route(provider, model):
            raise HighQualityConfigError(
                f"{HIGH_QUALITY_CRITIC_ENV_KEY} 슬롯 #{idx}({provider}:{model}): "
                "무료 Helium/Hydrogen 하루 몫은 쓰기 전용이므로 검사(크리틱)에 사용할 수 없습니다."
            )
        cap_spec = inline_cap
        if cap_spec is None and idx <= len(cap_overrides):
            cap_spec = cap_overrides[idx - 1]

        if cap_spec is None:
            if is_flash_lite_model(model):
                cap_mode = "http_429"
                daily_cap: int | None = None
            elif idx <= 3:
                cap_mode = "daily"
                daily_cap = HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP
            else:
                cap_mode = "http_429"
                daily_cap = None
        else:
            norm = cap_spec.strip().lower()
            if norm in {"429", "http_429", "rate_limit", "rate-limited"}:
                cap_mode = "http_429"
                daily_cap = None
            else:
                try:
                    parsed_cap = int(norm)
                except ValueError as exc:
                    raise HighQualityConfigError(
                        f"{HIGH_QUALITY_CRITIC_ENV_KEY} 슬롯 #{idx}의 cap 값이 무효합니다: {cap_spec!r}"
                    ) from exc
                if parsed_cap < 1:
                    raise HighQualityConfigError(
                        f"{HIGH_QUALITY_CRITIC_ENV_KEY} 슬롯 #{idx}의 cap은 1 이상이어야 합니다: {parsed_cap}"
                    )
                if is_flash_lite_model(model) and parsed_cap == HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP:
                    # 115대 지시: Flash-Lite cap=20 삭제 → 서버가 HTTP 429 한도로 답할 때 멈춘다.
                    logger.warning(
                        "%s 슬롯 #%d(%s:%s): Flash-Lite 기본 cap=20 설정을 무시하고 http_429 모드로 전환합니다.",
                        HIGH_QUALITY_CRITIC_ENV_KEY,
                        idx,
                        provider,
                        model,
                    )
                    cap_mode = "http_429"
                    daily_cap = None
                else:
                    cap_mode = "daily"
                    daily_cap = parsed_cap

        slots.append(
            CriticRouteSlot(
                slot_index=idx,
                provider=provider,
                model=model,
                cap_mode=cap_mode,
                daily_cap=daily_cap,
            )
        )
    return tuple(slots)


def raw_high_quality_env_has_subscription_route(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """파싱 오류 여부와 무관하게 HIGH_QUALITY_* raw 값에 구독 벤더·별칭이 섞였는지 직접 판정한다."""
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = resolve_env_file(REPO_ROOT, env_file, environ=env_map)
    file_values = _read_env_file_values(target_env_file)
    blocked = SUBSCRIPTION_VENDORS | SUBSCRIPTION_VENDOR_ALIASES

    def _get(key: str) -> str:
        val = env_map.get(key)
        if val is not None and val.strip():
            return val.strip()
        return file_values.get(key, "").strip()

    raw_values = [_get(HIGH_QUALITY_WRITER_ENV_KEY)]
    raw_critics = _get(HIGH_QUALITY_CRITIC_ENV_KEY)
    if raw_critics:
        raw_values.extend(item.strip() for item in raw_critics.split(",") if item.strip())

    for item in raw_values:
        if not item:
            continue
        route_part = item.split("|", 1)[0].strip()
        if not route_part:
            continue
        first_token = _RAW_FIRST_TOKEN_RE.split(route_part, maxsplit=1)[0].strip().lower()
        if first_token in blocked:
            return True
    return False


def _resolve_raw_critic_routes_with_slot(
    raw_critics: str,
    raw_slot: str,
) -> str:
    """`HIGH_QUALITY_CRITIC_ROUTES`가 비어 있을 때 `NOTEFACTORY_CRITIC_MODEL_SLOT`을 라우트 문자열로 해석한다.

    값이 비어 있거나 `UNCONFIRMED_SLOT_VALUE`이면 빈 문자열을 반환해 기본 크리틱 체인으로 폴백한다.
    """
    if raw_critics:
        return raw_critics
    slot_val = (raw_slot or "").strip()
    if not slot_val or slot_val == UNCONFIRMED_SLOT_VALUE:
        return ""
    if ":" not in slot_val:
        raise HighQualityConfigError(
            f"{CRITIC_MODEL_SLOT_ENV_KEY} 값은 'provider:model'(콤마 구분 다중 슬롯 허용) 형식이어야 합니다: {slot_val!r}"
        )
    return slot_val


def load_high_quality_config(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    require_critic: bool = True,
    allow_default_free_pool: bool = False,
    force_default_free_pool: bool = False,
) -> HighQualityConfig:
    """프로세스 환경변수 및 `.env.local`에서 고품질 모드 라우트를 읽는다.

    - 기본(`allow_default_free_pool=False`): 설정 부재 시 fail-closed로 `HighQualityConfigError`를 발생시킨다.
    - `allow_default_free_pool=True`: `HIGH_QUALITY_WRITER_ROUTE`가 비어 있을 때
      무료 `Helium 20편 → Hydrogen 20편` 풀을 기본 구성으로 반환한다.
    - `force_default_free_pool=True`: `HIGH_QUALITY_WRITER_ROUTE`가 단일 라우트로 설정되어 있어도
      (구독 벤더/차단 모델 선검증은 유지한 채) 무료 `Helium 20편 → Hydrogen 20편` 풀을 우선 사용한다.
    """
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = resolve_env_file(REPO_ROOT, env_file, environ=env_map)
    file_values = _read_env_file_values(target_env_file)

    def _get(key: str) -> str:
        val = env_map.get(key)
        if val is not None and val.strip():
            return val.strip()
        return file_values.get(key, "").strip()

    raw_writer = _get(HIGH_QUALITY_WRITER_ENV_KEY)
    raw_critics = _resolve_raw_critic_routes_with_slot(
        _get(HIGH_QUALITY_CRITIC_ENV_KEY),
        _get(CRITIC_MODEL_SLOT_ENV_KEY),
    )
    raw_caps = _get(HIGH_QUALITY_CRITIC_CAPS_ENV_KEY)

    if not raw_writer:
        if not (allow_default_free_pool or force_default_free_pool):
            raise HighQualityConfigError(
                "고품질 모드 모델 설정(HIGH_QUALITY_WRITER_ROUTE / HIGH_QUALITY_CRITIC_ROUTES)이 "
                ".env.local에 구성되지 않았습니다."
            )
        default_pool = load_default_free_high_quality_pool()
        critic_slots = (
            parse_critic_route_slots(raw_critics, raw_caps=raw_caps)
            if raw_critics
            else load_default_high_quality_critic_slots()
        )
        return HighQualityConfig(
            writer=default_pool[0],
            critic_slots=critic_slots,
            writer_daily_limit=DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT,
            writer_pool=default_pool,
        )
    writer_provider, writer_model = _parse_provider_model(
        raw_writer, field_name=HIGH_QUALITY_WRITER_ENV_KEY
    )
    writer = HighQualityRoute(provider=writer_provider, model=writer_model)

    if raw_critics:
        critic_slots = parse_critic_route_slots(raw_critics, raw_caps=raw_caps)
    elif require_critic and not (allow_default_free_pool or force_default_free_pool):
        raise HighQualityConfigError(
            "고품질 모드 모델 설정(HIGH_QUALITY_WRITER_ROUTE / HIGH_QUALITY_CRITIC_ROUTES)이 "
            ".env.local에 구성되지 않았습니다."
        )
    elif allow_default_free_pool or force_default_free_pool:
        critic_slots = load_default_high_quality_critic_slots()
    else:
        critic_slots = ()

    if force_default_free_pool:
        default_pool = load_default_free_high_quality_pool()
        return HighQualityConfig(
            writer=default_pool[0],
            critic_slots=critic_slots,
            writer_daily_limit=DEFAULT_FREE_HIGH_QUALITY_WRITER_DAILY_LIMIT,
            writer_pool=default_pool,
        )

    return HighQualityConfig(
        writer=writer,
        critic_slots=critic_slots,
        writer_pool=(writer,),
    )


def load_high_quality_critic_slots(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    allow_default: bool = True,
) -> tuple[CriticRouteSlot, ...]:
    """고품질 검수 슬롯을 로드한다(미설정 기본값: 3.8 Flash -> 3.7 Flash -> 3.6 Flash)."""
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = resolve_env_file(REPO_ROOT, env_file, environ=env_map)
    file_values = _read_env_file_values(target_env_file)

    raw_critics = (env_map.get(HIGH_QUALITY_CRITIC_ENV_KEY) or "").strip() or file_values.get(
        HIGH_QUALITY_CRITIC_ENV_KEY, ""
    ).strip()
    raw_slot = (env_map.get(CRITIC_MODEL_SLOT_ENV_KEY) or "").strip() or file_values.get(
        CRITIC_MODEL_SLOT_ENV_KEY, ""
    ).strip()
    raw_critics = _resolve_raw_critic_routes_with_slot(raw_critics, raw_slot)
    raw_caps = (env_map.get(HIGH_QUALITY_CRITIC_CAPS_ENV_KEY) or "").strip() or file_values.get(
        HIGH_QUALITY_CRITIC_CAPS_ENV_KEY, ""
    ).strip()
    if not raw_critics:
        if allow_default:
            return load_default_high_quality_critic_slots()
        raise HighQualityConfigError(
            "고품질 검수 체인(HIGH_QUALITY_CRITIC_ROUTES)이 .env.local에 구성되지 않았습니다."
        )
    return parse_critic_route_slots(raw_critics, raw_caps=raw_caps)


def _fresh_state(pacific_date: str, now_utc: datetime) -> dict[str, Any]:
    return {
        "schema": QUOTA_STATE_SCHEMA,
        "pacific_date": pacific_date,
        "writer_requests": {},
        "critic_requests": {},
        "exhausted_by_429": {},
        "updated_at_utc": now_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _atomic_write_json_lf(path: Path, payload: Mapping[str, Any]) -> None:
    """Pure LF UTF-8 JSON을 공용 원자 저장 헬퍼로 기록한다(Windows 잠금 재시도·EXDEV 무손상 폴백)."""
    serialized = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, serialized)


class QuotaStore:
    """태평양 자정 기준 일일 요청 카운터 저장소.

    ponytail: 다중 프로세스 동시 갱신 파일 락은 미도입(단일 프로세스 기준; 병렬 실행 경합이 문제 되면 파일 락 추가).
    """

    def __init__(self, state_path: Path | str | None = None) -> None:
        self.path = resolve_quota_state_path(state_path)

    def load(self, now_utc: datetime | None = None) -> dict[str, Any]:
        """상태 파일을 엄격 검증해 읽고, 유효한 과거 태평양 날짜일 때만 0으로 초기화한다."""
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        today_pt = current_pacific_date(utc_dt)
        try:
            raw_bytes = self.path.read_bytes()
        except FileNotFoundError:
            return _fresh_state(today_pt, utc_dt)
        except OSError as exc:
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일을 읽을 수 없습니다(0회 리셋 차단): {self.path} ({exc})"
            ) from exc
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일이 손상되었거나 읽을 수 없습니다(0회 리셋 차단): {self.path} ({exc})"
            ) from exc
        if not isinstance(parsed, dict):
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일 루트가 JSON 객체가 아닙니다(0회 리셋 차단): {self.path}"
            )
        schema = parsed.get("schema")
        if schema is not None and schema != QUOTA_STATE_SCHEMA:
            raise QuotaStateCorruptError(
                f"지원하지 않는 쿼터 상태 스키마입니다(0회 리셋 차단): {self.path} ({schema!r})"
            )
        pacific_date = parsed.get("pacific_date")
        if not isinstance(pacific_date, str) or not _PACIFIC_DATE_RE.fullmatch(pacific_date):
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일의 pacific_date가 손상되었습니다(0회 리셋 차단): {self.path} ({pacific_date!r})"
            )
        try:
            parsed_date = date.fromisoformat(pacific_date)
        except ValueError as exc:
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일의 pacific_date가 유효한 달력 날짜가 아닙니다(0회 리셋 차단): {self.path} ({pacific_date!r})"
            ) from exc
        today_date = date.fromisoformat(today_pt)
        if parsed_date < today_date:
            return _fresh_state(today_pt, utc_dt)
        if parsed_date > today_date:
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일의 pacific_date가 미래 날짜입니다(0회 리셋 차단): {self.path} ({pacific_date!r} > {today_pt!r})"
            )

        state = _fresh_state(today_pt, utc_dt)
        for map_key in ("writer_requests", "critic_requests"):
            if map_key not in parsed:
                raise QuotaStateCorruptError(
                    f"쿼터 상태 파일에 필수 필드 {map_key}가 누락되었습니다(0회 리셋 차단): {self.path}"
                )
            raw_map = parsed[map_key]
            if not isinstance(raw_map, dict):
                raise QuotaStateCorruptError(
                    f"쿼터 상태 파일의 {map_key} 필드가 객체가 아닙니다: {self.path}"
                )
            normalized: dict[str, int] = {}
            for k, v in raw_map.items():
                if type(v) is not int or v < 0:
                    raise QuotaStateCorruptError(
                        f"쿼터 상태 파일의 {map_key}[{k!r}] 값이 손상되었습니다: {v!r}"
                    )
                normalized[str(k)] = v
            state[map_key] = normalized
        if "exhausted_by_429" not in parsed:
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일에 필수 필드 exhausted_by_429가 누락되었습니다(0회 리셋 차단): {self.path}"
            )
        raw_429 = parsed["exhausted_by_429"]
        if not isinstance(raw_429, dict):
            raise QuotaStateCorruptError(
                f"쿼터 상태 파일의 exhausted_by_429 필드가 객체가 아닙니다: {self.path}"
            )
        normalized_429: dict[str, bool] = {}
        for k, v in raw_429.items():
            if not isinstance(v, bool):
                raise QuotaStateCorruptError(
                    f"쿼터 상태 파일의 exhausted_by_429[{k!r}] 값이 불리언이 아닙니다: {v!r}"
                )
            normalized_429[str(k)] = v
        state["exhausted_by_429"] = normalized_429
        if isinstance(parsed.get("updated_at_utc"), str):
            state["updated_at_utc"] = parsed["updated_at_utc"]
        return state

    def save(self, state: Mapping[str, Any], now_utc: datetime | None = None) -> None:
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        payload = dict(state)
        payload["schema"] = QUOTA_STATE_SCHEMA
        payload["updated_at_utc"] = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        _atomic_write_json_lf(self.path, payload)

    def get_writer_count(self, route_key: str, *, now_utc: datetime | None = None) -> int:
        state = self.load(now_utc)
        return int(state["writer_requests"].get(route_key, 0))

    def is_writer_exhausted_by_429(self, route_key: str, *, now_utc: datetime | None = None) -> bool:
        """해당 쓰기 라우트가 당일 HTTP 429로 소진 표시되었는지 반환한다."""
        state = self.load(now_utc)
        return bool(state["exhausted_by_429"].get(route_key, False))

    def mark_writer_exhausted_by_429(
        self,
        route_key: str,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """HTTP 429(rate-limited) 감지 쓰기 라우트를 당일 소진 상태로 원자 저장한다."""
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        state["exhausted_by_429"][route_key] = True
        self.save(state, now_utc=utc_dt)

    def can_use_writer(
        self,
        route_key: str,
        *,
        daily_limit: int = HIGH_QUALITY_WRITER_DAILY_LIMIT,
        now_utc: datetime | None = None,
    ) -> tuple[bool, int]:
        state = self.load(now_utc)
        used = int(state["writer_requests"].get(route_key, 0))
        if bool(state["exhausted_by_429"].get(route_key, False)):
            return False, used
        if is_agy_subscription_route(route_key):
            return True, used
        return used < daily_limit, used

    def record_writer_attempt_before_call(
        self,
        route_key: str,
        *,
        daily_limit: int = HIGH_QUALITY_WRITER_DAILY_LIMIT,
        now_utc: datetime | None = None,
    ) -> int:
        """쓰기 호출 직전에 선차감(+1)하고 원자 저장한다. 한도 도달/429 소진 시 예외 발생(호출 0회)."""
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        used = int(state["writer_requests"].get(route_key, 0))
        if bool(state["exhausted_by_429"].get(route_key, False)):
            raise HighQualityQuotaExhaustedError(
                route_key,
                used=used,
                limit=daily_limit,
                pacific_date=str(state["pacific_date"]),
                prompt_message=f"HTTP 429 한도 도달로 당일 호출을 중지합니다: {route_key}",
            )
        if used >= daily_limit and not is_agy_subscription_route(route_key):
            raise HighQualityQuotaExhaustedError(
                route_key,
                used=used,
                limit=daily_limit,
                pacific_date=str(state["pacific_date"]),
            )
        new_count = used + 1
        state["writer_requests"][route_key] = new_count
        self.save(state, now_utc=utc_dt)
        return new_count

    def can_use_critic_slot(
        self,
        slot: CriticRouteSlot,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        """검수 슬롯의 당일 사용 가능 여부와 사유 코드를 반환한다."""
        state = self.load(now_utc)
        if bool(state["exhausted_by_429"].get(slot.route_key, False)):
            return False, "exhausted_by_429"
        if slot.cap_mode == "daily":
            cap = slot.daily_cap or HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP
            used = int(state["critic_requests"].get(slot.route_key, 0))
            if used >= cap:
                return False, f"daily_cap_reached({used}/{cap})"
            return True, f"available({used}/{cap})"
        return True, "available(http_429_probe)"

    def record_critic_attempt_before_call(
        self,
        slot: CriticRouteSlot,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """검수 호출 직전에 슬롯 요청 카운터를 +1 선차감하고 원자 저장한다.

        `cap_mode == "daily"` 슬롯은 직호출 시에도 429 소진 상태와 일일 상한을 선검사한다.
        """
        if is_free_high_quality_writer_only_route(slot.provider, slot.model):
            raise HighQualityConfigError(
                f"무료 Helium/Hydrogen 하루 몫({slot.route_key})은 검사(크리틱)에 사용할 수 없습니다."
            )
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        used = int(state["critic_requests"].get(slot.route_key, 0))
        cap = (slot.daily_cap or HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP) if slot.cap_mode == "daily" else 0
        if bool(state["exhausted_by_429"].get(slot.route_key, False)):
            raise HighQualityQuotaExhaustedError(
                slot.route_key,
                used=used,
                limit=cap,
                pacific_date=str(state["pacific_date"]),
                prompt_message=f"HTTP 429 한도 도달로 당일 검수 호출을 중지합니다: {slot.route_key}",
            )
        if slot.cap_mode == "daily" and used >= cap:
            raise HighQualityQuotaExhaustedError(
                slot.route_key,
                used=used,
                limit=cap,
                pacific_date=str(state["pacific_date"]),
                prompt_message=f"고품질 검수 슬롯 #{slot.slot_index} 당일 한도({used}/{cap})에 도달했습니다.",
            )
        new_count = used + 1
        state["critic_requests"][slot.route_key] = new_count
        self.save(state, now_utc=utc_dt)
        return new_count

    def mark_critic_exhausted_by_429(
        self,
        slot: CriticRouteSlot,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """HTTP 429(rate-limited) 감지 슬롯을 당일 소진 상태로 원자 저장한다."""
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        state["exhausted_by_429"][slot.route_key] = True
        self.save(state, now_utc=utc_dt)


def is_rate_limited_exception(exc: BaseException) -> bool:
    """예외 또는 내부 ProviderCallError 실패 이력에 HTTP 429/rate-limited가 있는지 판정한다."""
    failure_class = getattr(exc, "failure_class", None)
    if isinstance(failure_class, str) and failure_class.strip().lower() in {
        "rate-limited",
        "rate_limited",
        "quota_limited",
    }:
        return True
    errors = getattr(exc, "errors", None)
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, tuple) and len(item) >= 2:
                err_obj = item[1]
                fc = getattr(err_obj, "failure_class", None)
                if isinstance(fc, str) and fc.strip().lower() in {
                    "rate-limited",
                    "rate_limited",
                    "quota_limited",
                }:
                    return True
                err_str = str(err_obj)
                if _RATE_LIMIT_MSG_RE.search(_NON_HTTP_CODE_RE.sub(" ", err_str)):
                    return True
    return bool(_RATE_LIMIT_MSG_RE.search(_NON_HTTP_CODE_RE.sub(" ", str(exc))))
