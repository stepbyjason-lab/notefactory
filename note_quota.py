"""고품질 모드(Mode 1) 태평양 자정 기준 일일 요청 쿼터 관리 및 비공개 라우트 로더.

설계 불변식:
- 일일 초기화 기준은 태평양 표준시/일광절약시간(`America/Los_Angeles`) 자정이다.
  Windows 환경에서 `tzdata` 패키지가 없더라도 표준 라이브러리만으로 미국 태평양
  DST 규칙(3월 둘째 일요일 02:00 PST ~ 11월 첫째 일요일 02:00 PDT)을 정확히 계산한다.
- 상태 파일은 볼트(`D:/SecondBrain`) 및 Git 작업 트리 밖 로컬 상태 경로
  (`%LOCALAPPDATA%/NoteFactory/quota_state.json`, 테스트용 `NOTEFACTORY_QUOTA_STATE_PATH`
  오버라이드 지원)에 임시 파일 + `os.replace()`로 원자적으로 저장한다.
- 실패·타임아웃 요청도 공급자 일일 한도를 소모할 수 있으므로 실제 요청 발사 직전에
  선차감(+1) 기록한다.
- 고품질 쓰기/검수 모델 경로는 로컬 비공개 설정(`.env.local` 또는 환경변수
  `HIGH_QUALITY_WRITER_ROUTE`, `HIGH_QUALITY_CRITIC_ROUTES`)에서만 주입받으며,
  파이썬 소스 코드에 내부 모델 버전 문자열을 하드코딩하지 않는다.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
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
from note_run_record import _atomic_write_bytes

_HTTP_429_WORD_RE = re.compile(r"\b429\b")
_RAW_FIRST_TOKEN_RE = re.compile(r"[\s/|,;:]+")
_PACIFIC_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

QUOTA_STATE_SCHEMA = "notefactory-quota-state/v1"
HIGH_QUALITY_WRITER_DAILY_LIMIT = 20
HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP = 20
HIGH_QUALITY_EXHAUSTED_PROMPT = "오늘 고품질 20회를 다 썼습니다. 일반품질로 만들까요?"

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
    """당일 고품질 쓰기 일일 요청 한도(20회) 소진 시 호출 0회 정지 예외."""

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


def resolve_quota_state_path(state_path: Path | str | None = None) -> Path:
    """볼트 및 저장소 외부의 고품질 쿼터 상태 파일 경로를 반환한다."""
    if state_path is not None:
        return Path(state_path)
    env_override = os.environ.get(QUOTA_STATE_PATH_ENV_KEY, "").strip()
    if env_override:
        return Path(env_override)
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
    # 승인·사용량 검사가 붙는 실행기로 넘긴다(D-19·D-31·D-35).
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


def parse_critic_route_slots(
    raw_routes: str,
    *,
    raw_caps: str = "",
) -> tuple[CriticRouteSlot, ...]:
    """`HIGH_QUALITY_CRITIC_ROUTES` 설정 문자열을 순차 검수 슬롯 목록으로 파싱한다.

    지원 문법:
    - 슬롯 인라인 태그: `provider:model|cap=20`, `provider:model|cap=429`
    - 별도 상한 목록(`HIGH_QUALITY_CRITIC_DAILY_CAPS`): 예) `20,20,20,429`
    - 둘 다 생략 시: 선두 3개 슬롯은 일 20회 카운터(`daily`, 20), 4번째 이후는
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
        cap_spec = inline_cap
        if cap_spec is None and idx <= len(cap_overrides):
            cap_spec = cap_overrides[idx - 1]

        if cap_spec is None:
            if idx <= 3:
                cap_mode = "daily"
                daily_cap: int | None = HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP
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
    target_env_file = Path(env_file) if env_file is not None else (REPO_ROOT / ".env.local")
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


def load_high_quality_config(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    require_critic: bool = True,
) -> HighQualityConfig:
    """프로세스 환경변수 및 `.env.local`에서 고품질 모드 라우트를 읽는다.

    공개 배포 코드에 내부 모델 버전명을 두지 않기 위해 설정 부재 시 fail-closed로
    `HighQualityConfigError`를 발생시킨다.
    """
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = Path(env_file) if env_file is not None else (REPO_ROOT / ".env.local")
    file_values = _read_env_file_values(target_env_file)

    def _get(key: str) -> str:
        val = env_map.get(key)
        if val is not None and val.strip():
            return val.strip()
        return file_values.get(key, "").strip()

    raw_writer = _get(HIGH_QUALITY_WRITER_ENV_KEY)
    raw_critics = _get(HIGH_QUALITY_CRITIC_ENV_KEY)
    raw_caps = _get(HIGH_QUALITY_CRITIC_CAPS_ENV_KEY)

    if not raw_writer:
        raise HighQualityConfigError(
            "고품질 모드 모델 설정(HIGH_QUALITY_WRITER_ROUTE / HIGH_QUALITY_CRITIC_ROUTES)이 "
            ".env.local에 구성되지 않았습니다."
        )
    writer_provider, writer_model = _parse_provider_model(
        raw_writer, field_name=HIGH_QUALITY_WRITER_ENV_KEY
    )
    writer = HighQualityRoute(provider=writer_provider, model=writer_model)

    if raw_critics:
        critic_slots = parse_critic_route_slots(raw_critics, raw_caps=raw_caps)
    elif require_critic:
        raise HighQualityConfigError(
            "고품질 모드 모델 설정(HIGH_QUALITY_WRITER_ROUTE / HIGH_QUALITY_CRITIC_ROUTES)이 "
            ".env.local에 구성되지 않았습니다."
        )
    else:
        critic_slots = ()

    return HighQualityConfig(writer=writer, critic_slots=critic_slots)


def load_high_quality_critic_slots(
    *,
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[CriticRouteSlot, ...]:
    """고품질 검수 슬롯만 독립 로드한다(구독 모드 `high_quality_flash` 검수 정책 공용)."""
    env_map = dict(os.environ if environ is None else environ)
    target_env_file = Path(env_file) if env_file is not None else (REPO_ROOT / ".env.local")
    file_values = _read_env_file_values(target_env_file)

    raw_critics = (env_map.get(HIGH_QUALITY_CRITIC_ENV_KEY) or "").strip() or file_values.get(
        HIGH_QUALITY_CRITIC_ENV_KEY, ""
    ).strip()
    raw_caps = (env_map.get(HIGH_QUALITY_CRITIC_CAPS_ENV_KEY) or "").strip() or file_values.get(
        HIGH_QUALITY_CRITIC_CAPS_ENV_KEY, ""
    ).strip()
    if not raw_critics:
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

    def can_use_writer(
        self,
        route_key: str,
        *,
        daily_limit: int = HIGH_QUALITY_WRITER_DAILY_LIMIT,
        now_utc: datetime | None = None,
    ) -> tuple[bool, int]:
        used = self.get_writer_count(route_key, now_utc=now_utc)
        return used < daily_limit, used

    def record_writer_attempt_before_call(
        self,
        route_key: str,
        *,
        daily_limit: int = HIGH_QUALITY_WRITER_DAILY_LIMIT,
        now_utc: datetime | None = None,
    ) -> int:
        """쓰기 호출 직전에 선차감(+1)하고 원자 저장한다. 한도 도달 시 예외 발생(호출 0회)."""
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        used = int(state["writer_requests"].get(route_key, 0))
        if used >= daily_limit:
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
        if slot.cap_mode == "daily":
            cap = slot.daily_cap or HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP
            used = int(state["critic_requests"].get(slot.route_key, 0))
            if used >= cap:
                return False, f"daily_cap_reached({used}/{cap})"
            return True, f"available({used}/{cap})"
        if bool(state["exhausted_by_429"].get(slot.route_key, False)):
            return False, "exhausted_by_429"
        return True, "available(http_429_probe)"

    def record_critic_attempt_before_call(
        self,
        slot: CriticRouteSlot,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """검수 호출 직전에 슬롯 요청 카운터를 +1 선차감하고 원자 저장한다.

        `cap_mode == "daily"` 슬롯은 직호출 시에도 일일 상한을 넘지 않도록 선검사한다.
        """
        utc_dt = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        state = self.load(utc_dt)
        used = int(state["critic_requests"].get(slot.route_key, 0))
        if slot.cap_mode == "daily":
            cap = slot.daily_cap or HIGH_QUALITY_CRITIC_DEFAULT_DAILY_CAP
            if used >= cap:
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
                if _HTTP_429_WORD_RE.search(err_str) or "rate-limited" in err_str.lower():
                    return True
    msg = str(exc)
    msg_lower = msg.lower()
    return (
        bool(_HTTP_429_WORD_RE.search(msg))
        or "rate-limited" in msg_lower
        or "rate_limited" in msg_lower
        or "resource_exhausted" in msg_lower
    )
