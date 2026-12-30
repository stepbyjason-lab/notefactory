"""구독 모드(Mode 3, second-opinion CLI 및 AG Cascade RPC 경유) 정책·레지스트리·컨텍스트 가드·예상치·승인 게이트.

현재 이 버전에서는 `SUBSCRIPTION_VENDOR_LOCKS`로 벤더별 잠금을 제어한다(`require_subscription_mode_unlocked`).
지금은 Antigravity(`agy`) 구독만 열려 있으며, `claude`·`codex`·`grok`는 잠겨 있다.

설계 불변식:
- 기본 비활성(`OFF`)이며, 고품질/일반품질 모드의 실패·한도 소진 시 자동 전환 `0회`.
- 모델 레지스트리:
  - `agy:gemini-helium` (기본값, `DEFAULT_SUBSCRIPTION_MODEL`): 활성(`ENABLED`), `--model gemini-helium-high`, 교차 검수 `gemini-4-hydrogen-high`, 컨텍스트 1,000,000 tok.
  - `agy:gemini-4-hydrogen`: 활성(`ENABLED`), `--model gemini-4-hydrogen-high` (`--effort` 미전달), 컨텍스트 1,000,000 tok.
  - `codex:gpt-6-luna`: 잠금(`PENDING_EVAL`, `enabled=False`, 별도 `EstimationProfile` 보유, 벤더 잠금 해제 전 사용 불가 — 환경변수·옵션·토글 우회 불가), 컨텍스트 475,000 tok — 무료 Flash 보수적 3열 교정표 + Luna 1회 쓰기 구현 보존.
  - `claude:claude-haiku-5-5`: 잠금(`PENDING_EVAL`, `enabled=False`, 별칭 `haiku`, 별도 `EstimationProfile` 보유, 벤더 잠금 해제 전 사용 불가), 컨텍스트 200,000 tok.
  - 전 벤더 중간·상위 모델(`sonnet`, `opus`, `terra`, `sol`, `fable`, `carbon`, `neon`,
    `ultra`, `pro`): 영구 하드 차단(`PERMANENTLY_EXCLUDED`, 환경변수로도 우회 불가).
- AG 경로 전송 정책:
  - `<= 180 KB` 기본 입력은 기존 `second-opinion` `dispatch.mjs` CLI 경유를 유지한다.
  - `> 180 KB` 원문/브리프(또는 `NOTEFACTORY_AG_TRANSPORT=cascade`)는 파일 넘기기·시간 분할 없이
    로컬 LS RPC(`GetUserStatus` 동적 `modelOrAlias` 해석 → `CreateConversation` →
    `SendUserCascadeMessage` `maxTokensPerUserInputStep` 상향 → `GetConversation` IDLE 대기 →
    `transcript_full.jsonl` `USER_INPUT` 실수신 바이트 대조)로 원문 전체를 한 번에 전송한다.
  - 전 구독 벤더의 모델별 실제 컨텍스트 상한(예약분 제외) 초과 시 모든 RPC·CLI 호출 `0회`로
    즉시 정지하고 사용자에게 알린다.
- 실시간 잔여량 조회: `tools/vendor_usage.py::snapshot_usage()`를 우선 호출하고,
  AGY가 `local_rpc_unavailable`/`auth_error`일 때 `%LOCALAPPDATA%/agy/bin/agy.exe usage --json`
  단독 안전 폴백을, Claude가 `rate_limited`/`window_unclassifiable`일 때
  비차단 `claude_oauth_429_unmeasured`를 반환한다.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

from free_llm import (
    PERMANENTLY_EXCLUDED_MODEL_TOKENS,
    ProviderCallError,
    is_high_quality_allowed_agy_route,
)
from note_harness import (
    LONG_DOC_SPLIT_MIN_SOURCE_BYTES,
    LONG_NOTE_SPLIT_MIN_SOURCE_BYTES,
    resolve_critic_split_plan,
)

AG_CASCADE_THRESHOLD_BYTES = 180_000
AG_SOURCE_MAX_UTF8_BYTES = AG_CASCADE_THRESHOLD_BYTES  # 하위 참조 호환 상수
AG_HYDROGEN_CONTEXT_LIMIT_TOKENS = 1_000_000
AG_CONTEXT_RESERVE_TOKENS = 65_536
AG_MAX_INPUT_TOKENS = AG_HYDROGEN_CONTEXT_LIMIT_TOKENS - AG_CONTEXT_RESERVE_TOKENS  # 934,464
AG_MIN_USER_INPUT_STEP_TOKENS = 64_000
AG_BYTES_PER_TOKEN_FACTOR = 3.0
AG_USER_INPUT_STEP_MARGIN_TOKENS = 4_096

CODEX_LUNA_CONTEXT_LIMIT_TOKENS = 475_000
CODEX_CONTEXT_RESERVE_TOKENS = 32_768
CLAUDE_HAIKU_CONTEXT_LIMIT_TOKENS = 200_000
CLAUDE_CONTEXT_RESERVE_TOKENS = 16_384
_DEFAULT_VENDOR_CONTEXT_LIMITS: dict[str, tuple[int, int]] = {
    "agy": (AG_HYDROGEN_CONTEXT_LIMIT_TOKENS, AG_CONTEXT_RESERVE_TOKENS),
    "codex": (CODEX_LUNA_CONTEXT_LIMIT_TOKENS, CODEX_CONTEXT_RESERVE_TOKENS),
    "claude": (CLAUDE_HAIKU_CONTEXT_LIMIT_TOKENS, CLAUDE_CONTEXT_RESERVE_TOKENS),
}
LONG_DOC_SPLIT_CRITIC_MIN_SOURCE_BYTES = LONG_DOC_SPLIT_MIN_SOURCE_BYTES
LONG_DOC_SPLIT_CRITIC_MAX_SLICES = 4

_AG_RPC_GET_USER_STATUS = "/exa.language_server_pb.LanguageServerService/GetUserStatus"
_AG_RPC_CREATE_CONVERSATION = "/product.v1.ConversationService/CreateConversation"
_AG_RPC_SEND_USER_CASCADE_MESSAGE = "/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage"
_AG_RPC_GET_CONVERSATION = "/product.v1.ConversationService/GetConversation"
_AG_TERMINAL_FAILURE_STATES = frozenset({"RUN_STATE_FAILED", "RUN_STATE_ERROR", "RUN_STATE_CANCELLED"})

VALID_SUBSCRIPTION_CRITIC_POLICIES = ("same_vendor", "high_quality_flash", "none")
DEFAULT_SUBSCRIPTION_CRITIC_POLICY = "same_vendor"
DEFAULT_SUBSCRIPTION_VENDOR = "agy"
# 기본 구성: 무료 40편 뒤 Antigravity(agy) 구독은 Helium 쓰기 + Hydrogen 교차 검사.
DEFAULT_SUBSCRIPTION_MODEL = "gemini-helium"

# 영구 하드 차단 벤더·모델 키워드(환경변수로 절대 우회 불가, free_llm 단일 정본 공유).
_PERMANENTLY_EXCLUDED_VENDORS: frozenset[str] = frozenset()
_PERMANENTLY_EXCLUDED_MODEL_TOKENS = PERMANENTLY_EXCLUDED_MODEL_TOKENS

# 모델 별칭 정규화 맵
_VENDOR_ALIASES = {
    "antigravity": "agy",
    "agy": "agy",
    "codex": "codex",
    "claude": "claude",
    "anthropic": "claude",
    "grok": "grok",
}

_MODEL_ALIASES = {
    ("agy", "hydrogen"): "gemini-4-hydrogen",
    ("agy", "gemini-4-hydrogen"): "gemini-4-hydrogen",
    ("agy", "gemini-4-hydrogen-high"): "gemini-4-hydrogen",
    ("agy", "gemini-4-hydrogen-medium"): "gemini-4-hydrogen",
    ("agy", "helium"): "gemini-helium",
    ("agy", "gemini-helium"): "gemini-helium",
    ("agy", "gemini-helium-high"): "gemini-helium",
    ("agy", "gemini-helium-medium"): "gemini-helium",
    ("codex", "luna"): "gpt-6-luna",
    ("codex", "gpt-6-luna"): "gpt-6-luna",
    ("claude", "haiku"): "claude-haiku-5-5",
    ("claude", "claude-haiku-5-5"): "claude-haiku-5-5",
}


class SubscriptionModeError(RuntimeError):
    """구독 모드 실행 거부·제약 위반 기본 예외."""


class SubscriptionModeLockedError(SubscriptionModeError):
    """이 버전에서 구독 모드 전체가 잠겨 있어 호출 0회로 멈추는 예외."""


class SubscriptionModelBlockedError(SubscriptionModeError):
    """제외 대상 모델 또는 비활성 보류 슬롯 지정 시 호출 0회 차단 예외."""


class SubscriptionApprovalRequiredError(SubscriptionModeError):
    """유효한 사용자 승인 없이 구독 모드 호출 시 호출 0회 차단 예외."""


class SubscriptionMaxNotesExceededError(SubscriptionModeError):
    """일괄 실행 중 사용자 승인 최대 편 수 초과 시 호출 0회 정지 예외."""


class SubscriptionInputTooLargeError(SubscriptionModeError):
    """모델 컨텍스트 상한 초과 입력 시 모든 RPC·CLI 호출 0회로 즉시 정지하는 예외."""

    def __init__(
        self,
        message: str,
        *,
        source_utf8_bytes: int,
        assembled_brief_utf8_bytes: int,
        max_tokens_per_user_input_step: int = 0,
        estimated_input_tokens: int = 0,
        max_allowed_input_tokens: int = AG_MAX_INPUT_TOKENS,
        context_limit_tokens: int = AG_HYDROGEN_CONTEXT_LIMIT_TOKENS,
    ) -> None:
        super().__init__(message)
        self.source_utf8_bytes = source_utf8_bytes
        self.assembled_brief_utf8_bytes = assembled_brief_utf8_bytes
        self.max_tokens_per_user_input_step = max_tokens_per_user_input_step
        self.estimated_input_tokens = estimated_input_tokens
        self.max_allowed_input_tokens = max_allowed_input_tokens
        self.context_limit_tokens = context_limit_tokens


class SubscriptionContextLimitExceededError(SubscriptionInputTooLargeError):
    """모델별 실제 컨텍스트 상한(예약분 제외) 초과 차단 예외."""


class AgCascadeInputTruncatedError(SubscriptionModeError):
    """`transcript_full.jsonl`의 `USER_INPUT` 대조에서 입력 절단이 감지된 실패 예외."""

    def __init__(self, message: str, *, transmission: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.transmission = dict(transmission)


class SubscriptionUsageUnavailableError(SubscriptionModeError):
    """실시간 구독 잔여량 조회 실패 시 fail-closed 정지 예외."""


@dataclass(frozen=True)
class EstimationProfile:
    """모델별 1편당 토큰·소요 시간·주간 잔여량 감소(%p) 추정 계수."""

    in_base: float
    in_per_char: float
    out_base: float
    out_per_char: float
    out_cap: int
    sec_base: float
    sec_per_char: float
    weekly_pct_per_100k_weighted: float
    dispatch_overhead_sec: float = 3.0
    output_weight: float = 4.0


@dataclass(frozen=True)
class SubscriptionModelSpec:
    """구독 모드 허용/보류 모델 슬롯 명세."""

    key: str
    vendor: str
    model_id: str
    dispatch_model: str
    dispatch_effort: str | None
    status: str  # "ENABLED" | "PENDING_EVAL"
    enabled: bool
    estimation: EstimationProfile
    critic_model: str
    notes: str = ""
    context_limit_tokens: int = AG_HYDROGEN_CONTEXT_LIMIT_TOKENS
    context_reserve_tokens: int = AG_CONTEXT_RESERVE_TOKENS


# 실측 기반 추정 계수(Hydrogen 7편 회귀).
_AGY_HYDROGEN_ESTIMATION = EstimationProfile(
    in_base=24_600.0,
    in_per_char=0.63,
    out_base=1_900.0,
    out_per_char=0.125,
    out_cap=14_000,
    sec_base=13.0,
    sec_per_char=0.00053,
    weekly_pct_per_100k_weighted=0.04,
    dispatch_overhead_sec=3.0,
    output_weight=4.0,
)

# Codex Luna 슬롯 전용 추정 계수(실측 보정 시 계수만 교체 가능하도록 분리).
_CODEX_LUNA_ESTIMATION = EstimationProfile(
    in_base=8_000.0,
    in_per_char=0.70,
    out_base=2_200.0,
    out_per_char=0.14,
    out_cap=16_000,
    sec_base=20.0,
    sec_per_char=0.0008,
    weekly_pct_per_100k_weighted=0.12,
    dispatch_overhead_sec=4.0,
    output_weight=4.0,
)

# Claude Haiku 5.5 슬롯 전용 추정 계수(후속 실측 보정 시 계수만 교체 가능하도록 분리).
_CLAUDE_HAIKU_ESTIMATION = EstimationProfile(
    in_base=7_500.0,
    in_per_char=0.72,
    out_base=2_000.0,
    out_per_char=0.13,
    out_cap=16_000,
    sec_base=14.0,
    sec_per_char=0.00065,
    weekly_pct_per_100k_weighted=0.10,
    dispatch_overhead_sec=3.5,
    output_weight=4.0,
)

# 구독 모드 공식 모델 레지스트리(`SUBSCRIPTION_VENDOR_LOCKS` 기준 agy만 해제, claude·codex·grok 잠금).
SUBSCRIPTION_MODEL_REGISTRY: dict[str, SubscriptionModelSpec] = {
    "agy:gemini-4-hydrogen": SubscriptionModelSpec(
        key="agy:gemini-4-hydrogen",
        vendor="agy",
        model_id="gemini-4-hydrogen",
        dispatch_model="gemini-4-hydrogen-high",
        dispatch_effort=None,
        status="ENABLED",
        enabled=True,
        estimation=_AGY_HYDROGEN_ESTIMATION,
        critic_model="gemini-helium-high",
        notes="안티(agy) 구독 활성 슬롯 — 교차 크리틱(Helium)",
        context_limit_tokens=AG_HYDROGEN_CONTEXT_LIMIT_TOKENS,
        context_reserve_tokens=AG_CONTEXT_RESERVE_TOKENS,
    ),
    "agy:gemini-helium": SubscriptionModelSpec(
        key="agy:gemini-helium",
        vendor="agy",
        model_id="gemini-helium",
        dispatch_model="gemini-helium-high",
        dispatch_effort=None,
        status="ENABLED",
        enabled=True,
        estimation=_AGY_HYDROGEN_ESTIMATION,
        critic_model="gemini-4-hydrogen-high",
        notes="안티(agy) 구독 활성 슬롯 — 교차 크리틱(Hydrogen, 실측 전 추정 계수 임시 준용)",
        context_limit_tokens=AG_HYDROGEN_CONTEXT_LIMIT_TOKENS,
        context_reserve_tokens=AG_CONTEXT_RESERVE_TOKENS,
    ),
    "codex:gpt-6-luna": SubscriptionModelSpec(
        key="codex:gpt-6-luna",
        vendor="codex",
        model_id="gpt-6-luna",
        dispatch_model="gpt-6-luna",
        dispatch_effort="high",
        status="PENDING_EVAL",
        enabled=False,
        estimation=_CODEX_LUNA_ESTIMATION,
        critic_model="gemini-3.8-flash",  # 무료 Flash 검수 전환 (Codex same_vendor 크리틱 금지)
        notes="잠금 유지(선노출 차단) — 무료 Flash 보수적 3열 교정표 + Luna 1회 쓰기 구현 보존",
        context_limit_tokens=CODEX_LUNA_CONTEXT_LIMIT_TOKENS,
        context_reserve_tokens=CODEX_CONTEXT_RESERVE_TOKENS,
    ),
    "claude:claude-haiku-5-5": SubscriptionModelSpec(
        key="claude:claude-haiku-5-5",
        vendor="claude",
        model_id="claude-haiku-5-5",
        dispatch_model="claude-haiku-5-5",
        dispatch_effort="high",
        status="PENDING_EVAL",
        enabled=False,
        estimation=_CLAUDE_HAIKU_ESTIMATION,
        critic_model="claude-haiku-5-5",
        notes="잠금 유지(선노출 차단)",
        context_limit_tokens=CLAUDE_HAIKU_CONTEXT_LIMIT_TOKENS,
        context_reserve_tokens=CLAUDE_CONTEXT_RESERVE_TOKENS,
    ),
}

# Codex Luna 슬롯 기본 토글 상태(잠금 유지; 환경변수·옵션·토글로 우회 불가).
CODEX_LUNA_ENABLED_DEFAULT = False


# 지금은 Antigravity(agy) 구독만 열고 Claude·Codex·Grok는 잠금을 유지한다.
# 환경변수·옵션·토글 호출로 잠긴 벤더를 우회해 여는 길을 만들지 않는다.
SUBSCRIPTION_VENDOR_LOCKS: dict[str, bool] = {
    "agy": False,
    "claude": True,
    "codex": True,
    "grok": True,
}
SUBSCRIPTION_MODE_LOCKED = False
SUBSCRIPTION_MODE_LOCKED_MESSAGE = (
    "구독 모드(--mode subscription)의 해당 벤더는 잠겨 있습니다. "
    "모델을 부르지 않았고 노트도 만들지 않았습니다. 지금은 Antigravity(agy) 구독만 사용할 수 있습니다."
)


def is_subscription_vendor_locked(vendor: str) -> bool:
    """벤더별 구독 잠금 상태를 반환한다(미등록 벤더는 fail-closed로 잠금 취급)."""
    if SUBSCRIPTION_MODE_LOCKED:
        return True
    norm_vendor = normalize_subscription_vendor(vendor)
    return bool(SUBSCRIPTION_VENDOR_LOCKS.get(norm_vendor, True))


def require_subscription_mode_unlocked(vendor: str | None = None) -> None:
    """구독 모드의 벤더별 유일 관문. 잠겨 있으면 모델 호출·사용량 조회·승인 검사 전에 멈춘다."""
    if SUBSCRIPTION_MODE_LOCKED:
        raise SubscriptionModeLockedError(SUBSCRIPTION_MODE_LOCKED_MESSAGE)
    if vendor is not None:
        norm_vendor = normalize_subscription_vendor(vendor)
        if SUBSCRIPTION_VENDOR_LOCKS.get(norm_vendor, True):
            raise SubscriptionModeLockedError(
                f"구독 모드 벤더({norm_vendor})는 잠겨 있습니다. "
                "모델을 부르지 않았고 노트도 만들지 않았습니다. 지금은 Antigravity(agy) 구독만 사용할 수 있습니다."
            )


def format_model_display_label(
    provider: str,
    model: str,
    *,
    model_reported: str | None = None,
) -> str:
    """`agy`처럼 백엔드 실측 모델명이 보고되지 않는 경로는 「요청한 모델」로 표기한다."""
    norm_vendor = normalize_subscription_vendor(provider)
    rep = str(model_reported or "none").strip().lower()
    if norm_vendor == "agy" and rep in {"none", "not-tracked", ""}:
        return f"요청한 모델: {model}"
    return model


def normalize_subscription_vendor(vendor: str) -> str:
    raw = (vendor or "").strip().lower()
    return _VENDOR_ALIASES.get(raw, raw)


def normalize_subscription_model(vendor: str, model: str) -> str:
    norm_vendor = normalize_subscription_vendor(vendor)
    raw_model = (model or "").strip().lower()
    return _MODEL_ALIASES.get((norm_vendor, raw_model), raw_model)


def is_permanently_excluded_model(vendor: str, model: str) -> tuple[bool, str]:
    """전 벤더 중간·상위 모델 영구 하드 차단 판정(환경변수 우회 불가)."""
    norm_vendor = normalize_subscription_vendor(vendor)
    norm_model = (model or "").strip().lower()
    if norm_vendor in _PERMANENTLY_EXCLUDED_VENDORS:
        return True, f"PERMANENTLY_EXCLUDED: 벤더 '{norm_vendor}'는 구독 모드에서 허용되지 않습니다."
    for token in _PERMANENTLY_EXCLUDED_MODEL_TOKENS:
        if token in norm_model:
            return True, f"PERMANENTLY_EXCLUDED: 모델 '{norm_vendor}:{norm_model}'는 제외 대상('{token}')입니다."
    return False, ""


def is_codex_luna_enabled(
    *,
    toggle_override: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """`codex:gpt-6-luna` 슬롯의 현재 활성 토글 값을 반환한다(벤더 잠금 시 무조건 False)."""
    if is_subscription_vendor_locked("codex"):
        return False
    if toggle_override is not None:
        return bool(toggle_override)
    env_map = os.environ if environ is None else environ
    raw = (env_map.get("NOTEFACTORY_SUBSCRIPTION_ENABLE_CODEX_LUNA") or "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    reg_spec = SUBSCRIPTION_MODEL_REGISTRY.get("codex:gpt-6-luna")
    if reg_spec is not None:
        return bool(reg_spec.enabled)
    return CODEX_LUNA_ENABLED_DEFAULT


def set_codex_luna_enabled(enabled: bool) -> SubscriptionModelSpec:
    """`codex:gpt-6-luna` 레지스트리 슬롯의 활성 토글을 전환한다(벤더 잠금 시 활성화 차단)."""
    if enabled and is_subscription_vendor_locked("codex"):
        require_subscription_mode_unlocked("codex")
    current = SUBSCRIPTION_MODEL_REGISTRY["codex:gpt-6-luna"]
    updated = replace(
        current,
        enabled=bool(enabled),
        status="ENABLED" if enabled else "PENDING_EVAL",
    )
    SUBSCRIPTION_MODEL_REGISTRY["codex:gpt-6-luna"] = updated
    return updated


def resolve_subscription_model(
    vendor: str = DEFAULT_SUBSCRIPTION_VENDOR,
    model: str = DEFAULT_SUBSCRIPTION_MODEL,
    *,
    codex_luna_enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> SubscriptionModelSpec:
    """요청된 구독 벤더·모델을 검증하고 활성 레지스트리 명세를 반환한다.

    제외 대상 모델, 미등록 모델, 비활성 보류 슬롯은 호출 0회로 즉시 거부한다.
    단건·배치 실행기가 모두 여기서 시작하므로, 앞단 검사가 빠져도 잠금은 여기서 걸린다.
    """
    norm_vendor = normalize_subscription_vendor(vendor)
    require_subscription_mode_unlocked(norm_vendor)
    norm_model = normalize_subscription_model(norm_vendor, model)

    excluded, reason = is_permanently_excluded_model(norm_vendor, norm_model)
    if excluded:
        raise SubscriptionModelBlockedError(reason)

    key = f"{norm_vendor}:{norm_model}"
    spec = SUBSCRIPTION_MODEL_REGISTRY.get(key)
    if spec is None:
        raise SubscriptionModelBlockedError(
            f"구독 모드 미허용 모델입니다: {key!r}. 허용 레지스트리에 등록된 모델만 사용할 수 있습니다."
        )

    effective_enabled = spec.enabled
    if key == "codex:gpt-6-luna":
        effective_enabled = is_codex_luna_enabled(
            toggle_override=codex_luna_enabled,
            environ=environ,
        )
    if not effective_enabled:
        raise SubscriptionModelBlockedError(
            f"구독 모드 보류 슬롯({key})이 현재 비활성(enabled=False) 상태입니다. "
            "잠금 해제 및 설정 토글 활성화 전에는 호출할 수 없습니다."
        )
    return replace(spec, enabled=True, status="ENABLED")


def build_agy_high_quality_estimation_spec(model: str) -> SubscriptionModelSpec:
    """고품질 모드에서 허용된 agy(Hydrogen·Helium) 모델의 읽기 전용 예상치·승인 검증 명세를 반환한다.

    `SUBSCRIPTION_MODEL_REGISTRY`와 `SUBSCRIPTION_MODE_LOCKED`는 변경하지 않으며,
    Helium 실측 추정 계수가 확보되기 전까지 Hydrogen 추정 계수를 임시 준용함을 `notes`에 명시한다.
    """
    norm_model = (model or "").strip().lower()
    if not is_high_quality_allowed_agy_route("agy", norm_model):
        raise SubscriptionModelBlockedError(
            f"고품질 모드 미허용 agy 모델입니다: {model!r}. "
            "effort 접미사가 포함된 Hydrogen·Helium 모델만 허용됩니다."
        )
    excluded, reason = is_permanently_excluded_model("agy", norm_model)
    if excluded:
        raise SubscriptionModelBlockedError(reason)
    family_note = (
        "고품질 모드 Helium 추정 계수(실측 전 Hydrogen 추정 계수 임시 준용)"
        if "helium" in norm_model
        else "고품질 모드 Hydrogen 추정 계수"
    )
    return SubscriptionModelSpec(
        key=f"agy:{norm_model}",
        vendor="agy",
        model_id=norm_model,
        dispatch_model=norm_model,
        dispatch_effort=None,
        status="ENABLED",
        enabled=True,
        estimation=_AGY_HYDROGEN_ESTIMATION,
        critic_model=norm_model,
        notes=family_note,
        context_limit_tokens=AG_HYDROGEN_CONTEXT_LIMIT_TOKENS,
        context_reserve_tokens=AG_CONTEXT_RESERVE_TOKENS,
    )


def compose_subscription_brief_text(system_prompt: str | None, user_prompt: str) -> str:
    """`free_llm.py::_call_subscription_dispatcher`와 동일한 형식으로 조립 브리프를 생성한다."""
    return "<system>\n" + (system_prompt or "") + "\n</system>\n\n<user>\n" + user_prompt + "\n</user>\n"


def compute_ag_max_tokens_per_user_input_step(sent_bytes: int) -> int:
    """`language_server` 내부 환산 계수(`3.0 B/tok`) + 여유분(`4,096 tok`)으로 상향 한도를 계산한다."""
    safe_bytes = max(0, int(sent_bytes))
    return max(
        AG_MIN_USER_INPUT_STEP_TOKENS,
        math.ceil(safe_bytes / AG_BYTES_PER_TOKEN_FACTOR) + AG_USER_INPUT_STEP_MARGIN_TOKENS,
    )


def should_use_ag_cascade_transport(
    vendor: str,
    *,
    source_utf8_bytes: int,
    assembled_brief_utf8_bytes: int,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """AG 경로에서 `> 180 KB` 또는 `NOTEFACTORY_AG_TRANSPORT=cascade`일 때 Cascade RPC를 선택한다."""
    if normalize_subscription_vendor(vendor) != "agy":
        return False
    env_map = os.environ if environ is None else environ
    if (env_map.get("NOTEFACTORY_AG_TRANSPORT") or "").strip().lower() == "cascade":
        return True
    return (
        source_utf8_bytes > AG_CASCADE_THRESHOLD_BYTES
        or assembled_brief_utf8_bytes > AG_CASCADE_THRESHOLD_BYTES
    )


def check_subscription_context_limit(
    vendor: str,
    *,
    source_text: str,
    assembled_brief_text: str,
    spec: SubscriptionModelSpec | None = None,
    content_source_chars: int | None = None,
    context_limit_tokens: int | None = None,
    reserve_tokens: int | None = None,
    environ: Mapping[str, str] | None = None,
    prior_calls: int = 0,
) -> dict[str, Any]:
    """전 구독 벤더의 모델별 실제 컨텍스트 상한(예약분 제외)을 검사한다.

    - `agy` `1,000,000` tok (reserve `65,536`), `codex` `475,000` tok (reserve `32,768`),
      `claude` `200,000` tok (reserve `16,384`)을 `spec` 또는 벤더 기본값에서 해석한다.
    - `agy` 경로의 `> 180 KB` 입력은 정지하지 않고 AG Cascade RPC(`maxTokensPerUserInputStep` 상향)로 라우팅한다.
    - 예상 입력 토큰(및 `agy`의 `maxTokensPerUserInputStep`)이 허용 입력 상한을 초과하면
      `prior_calls == 0`일 때는 호출 `0회`로, `prior_calls > 0`일 때는 추가 호출 `0회`로 즉시 중단한다.
    """
    norm_vendor = normalize_subscription_vendor(vendor)
    source_bytes = len(source_text.encode("utf-8"))
    brief_bytes = len(assembled_brief_text.encode("utf-8"))
    effective_chars = max(len(source_text), int(content_source_chars or 0))
    max_step_tokens = compute_ag_max_tokens_per_user_input_step(brief_bytes)

    default_limit, default_reserve = _DEFAULT_VENDOR_CONTEXT_LIMITS.get(
        norm_vendor,
        (AG_HYDROGEN_CONTEXT_LIMIT_TOKENS, AG_CONTEXT_RESERVE_TOKENS),
    )
    resolved_limit = (
        int(context_limit_tokens)
        if context_limit_tokens is not None
        else (spec.context_limit_tokens if spec is not None else default_limit)
    )
    resolved_reserve = (
        int(reserve_tokens)
        if reserve_tokens is not None
        else (spec.context_reserve_tokens if spec is not None else default_reserve)
    )
    max_allowed_input_tokens = max(1, resolved_limit - resolved_reserve)
    brief_estimated_tokens = int(math.ceil(brief_bytes / AG_BYTES_PER_TOKEN_FACTOR))
    if spec is not None:
        spec_estimated_tokens = int(
            math.ceil(spec.estimation.in_base + spec.estimation.in_per_char * len(source_text))
        )
        estimated_input_tokens = max(spec_estimated_tokens, brief_estimated_tokens)
    else:
        estimated_input_tokens = brief_estimated_tokens

    exceeded = estimated_input_tokens > max_allowed_input_tokens or (
        norm_vendor == "agy" and max_step_tokens > max_allowed_input_tokens
    )
    if exceeded:
        safe_prior_calls = max(0, int(prior_calls))
        if safe_prior_calls > 0:
            header = (
                f"구독 모드({norm_vendor}) 선행 {safe_prior_calls}회 호출 후 후속 단계 브리프가 "
                "모델 컨텍스트 상한을 초과해 추가 호출 0회로 중단했습니다: "
            )
        else:
            header = f"구독 모드({norm_vendor}) 모델 컨텍스트 상한을 초과해 호출 0회로 중단했습니다: "
        raise SubscriptionContextLimitExceededError(
            f"{header}"
            f"원문 {source_bytes:,} UTF-8 B, 조립 브리프 {brief_bytes:,} UTF-8 B, "
            f"필요 step 한도 {max_step_tokens:,} tokens / 예상 입력 {estimated_input_tokens:,} tokens > "
            f"허용 입력 상한 {max_allowed_input_tokens:,} tokens "
            f"(모델 컨텍스트 {resolved_limit:,} tokens, 시스템·출력 예약분 {resolved_reserve:,} tokens 제외).",
            source_utf8_bytes=source_bytes,
            assembled_brief_utf8_bytes=brief_bytes,
            max_tokens_per_user_input_step=max_step_tokens,
            estimated_input_tokens=estimated_input_tokens,
            max_allowed_input_tokens=max_allowed_input_tokens,
            context_limit_tokens=resolved_limit,
        )

    use_cascade = should_use_ag_cascade_transport(
        norm_vendor,
        source_utf8_bytes=source_bytes,
        assembled_brief_utf8_bytes=brief_bytes,
        environ=environ,
    )
    return {
        "source_chars": effective_chars,
        "source_utf8_bytes": source_bytes,
        "assembled_brief_utf8_bytes": brief_bytes,
        "max_tokens_per_user_input_step": max_step_tokens,
        "estimated_input_tokens": estimated_input_tokens,
        "max_allowed_input_tokens": max_allowed_input_tokens,
        "context_limit_tokens": resolved_limit,
        "use_ag_cascade": use_cascade,
    }


# 하위 호출 호환 별칭
check_subscription_input_limit = check_subscription_context_limit


def resolve_ag_brain_dir(environ: Mapping[str, str] | None = None) -> Path:
    """`transcript_full.jsonl`을 조회할 Antigravity brain 디렉터리를 결정한다."""
    env_map = os.environ if environ is None else environ
    for key in ("NOTEFACTORY_AG_BRAIN_DIR", "ANTIGRAVITY_BRAIN_DIR"):
        raw = (env_map.get(key) or "").strip()
        if raw:
            return Path(raw)
    app_data = (env_map.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
    if app_data:
        return Path(app_data) / "brain"
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _default_ag_rpc_post(
    ls_address: str,
    csrf_token: str,
    path: str,
    payload: Mapping[str, Any],
    *,
    timeout: float = 60.0,
) -> tuple[int, dict[str, Any]]:
    """로컬 Antigravity Language Server Connect RPC를 호출한다."""
    url = f"http://{ls_address}{path}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {"raw": parsed}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), {"error": err_body}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise ProviderCallError(
            f"AG 로컬 LS RPC 호출 실패({path}): {exc}",
            failure_actor="vendor",
        ) from exc


def resolve_ag_requested_model_or_alias(
    user_status_payload: Mapping[str, Any],
    dispatch_model: str,
) -> dict[str, Any]:
    """`GetUserStatus` 응답의 `clientModelConfigs`에서 `dispatch_model`의 `modelOrAlias`를 동적 해석한다."""
    user_status = user_status_payload.get("userStatus")
    if isinstance(user_status, Mapping):
        cfg_data = user_status.get("cascadeModelConfigData")
    else:
        cfg_data = user_status_payload.get("cascadeModelConfigData")
    configs = cfg_data.get("clientModelConfigs") if isinstance(cfg_data, Mapping) else None
    if not isinstance(configs, list):
        raise ProviderCallError(
            "GetUserStatus 응답에서 clientModelConfigs를 찾지 못했습니다(fail-closed).",
            failure_actor="vendor",
        )
    target = dispatch_model.strip().lower()
    for entry in configs:
        if not isinstance(entry, Mapping):
            continue
        mid = str(entry.get("modelId") or "").strip().lower()
        if mid == target:
            moa = entry.get("modelOrAlias")
            if isinstance(moa, Mapping) and moa:
                return dict(moa)
    raise ProviderCallError(
        f"GetUserStatus clientModelConfigs에서 modelId={dispatch_model!r}의 modelOrAlias를 "
        "동적 해석하지 못했습니다(fail-closed).",
        failure_actor="vendor",
    )


def inspect_ag_transcript_full(
    conversation_id: str,
    *,
    sent_bytes: int,
    brain_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """`transcript_full.jsonl`의 `USER_INPUT` 실수신 바이트 대조 및 최종 `PLANNER_RESPONSE` 추출."""
    base = brain_dir if brain_dir is not None else resolve_ag_brain_dir(environ)
    tpath = base / conversation_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    if not tpath.is_file():
        return {
            "transcript_path": str(tpath),
            "sent_bytes": sent_bytes,
            "received_bytes": None,
            "truncated_detected": True,
            "truncation_reason": "missing_transcript_full",
            "planner_text": "",
            "planner_model": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
        }

    steps: list[dict[str, Any]] = []
    for raw_line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            steps.append(obj)

    user_steps = [st for st in steps if st.get("type") == "USER_INPUT"]
    if not user_steps:
        received_bytes: int | None = None
        truncated_detected = True
        truncation_reason: str | None = "missing_user_input_step"
    else:
        user_content = user_steps[0].get("content")
        user_text = user_content if isinstance(user_content, str) else ""
        received_bytes = len(user_text.encode("utf-8"))
        has_marker = "<truncated" in user_text
        if has_marker and received_bytes < sent_bytes:
            truncated_detected = True
            truncation_reason = f"marker_and_short_read({received_bytes}/{sent_bytes})"
        elif has_marker:
            truncated_detected = True
            truncation_reason = "truncated_marker_detected"
        elif received_bytes < sent_bytes:
            truncated_detected = True
            truncation_reason = f"received_bytes_less_than_sent_bytes({received_bytes}/{sent_bytes})"
        else:
            truncated_detected = False
            truncation_reason = None

    done_planner = [
        st for st in steps if st.get("type") == "PLANNER_RESPONSE" and st.get("status") == "DONE"
    ]
    if not done_planner:
        done_planner = [
            st for st in steps if st.get("type") == "PLANNER_RESPONSE" and isinstance(st.get("content"), str) and st.get("content")
        ]
    last_planner = done_planner[-1] if done_planner else {}

    return {
        "transcript_path": str(tpath),
        "sent_bytes": sent_bytes,
        "received_bytes": received_bytes,
        "truncated_detected": truncated_detected,
        "truncation_reason": truncation_reason,
        "planner_text": str(last_planner.get("content") or ""),
        "planner_model": last_planner.get("model") if isinstance(last_planner.get("model"), str) else None,
        "input_tokens": last_planner.get("input_tokens") if isinstance(last_planner.get("input_tokens"), (int, float)) else None,
        "output_tokens": last_planner.get("output_tokens") if isinstance(last_planner.get("output_tokens"), (int, float)) else None,
        "cache_read_tokens": last_planner.get("cache_read_tokens") if isinstance(last_planner.get("cache_read_tokens"), (int, float)) else None,
    }


def call_ag_cascade_rpc(
    prompt: str,
    system_prompt: str | None,
    *,
    dispatch_model: str,
    title: str = "NoteFactory Subscription Cascade",
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 2.0,
    rpc_post_fn: Callable[[str, Mapping[str, Any]], tuple[int, dict[str, Any]]] | None = None,
    brain_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """AG 로컬 LS RPC(`CreateConversation` + `SendUserCascadeMessage` 한도 상향)로 단일 전송 실행.

    - `GetUserStatus`를 먼저 조회해 `clientModelConfigs`에서 `dispatch_model`의
      `modelOrAlias`를 동적 해석한다(예: `gemini-4-hydrogen-high` -> `MODEL_PLACEHOLDER_M525`).
    - `maxTokensPerUserInputStep = max(64_000, math.ceil(sent_bytes / 3.0) + 4_096)`를 실어 보낸다.
    - 완료 후 `transcript_full.jsonl`의 `USER_INPUT`에서 `received_bytes < sent_bytes` 또는
      `"<truncated"` 또는 `USER_INPUT` 부재가 감지되면 `AgCascadeInputTruncatedError`를 발생시킨다.
    """
    env_map = os.environ if environ is None else environ
    ls_address = (env_map.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf_token = (env_map.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    project_id = (env_map.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    missing = [
        name
        for name, val in (
            ("ANTIGRAVITY_LS_ADDRESS", ls_address),
            ("ANTIGRAVITY_CSRF_TOKEN", csrf_token),
            ("ANTIGRAVITY_PROJECT_ID", project_id),
        )
        if not val
    ]
    if missing:
        raise ProviderCallError(
            f"AG Cascade RPC 필수 환경변수가 누락되었습니다(fail-closed): {', '.join(missing)}",
            failure_actor="config",
        )

    def _post(path: str, payload: Mapping[str, Any], *, timeout: float = 60.0) -> tuple[int, dict[str, Any]]:
        if rpc_post_fn is not None:
            return rpc_post_fn(path, payload)
        return _default_ag_rpc_post(ls_address, csrf_token, path, payload, timeout=timeout)

    assembled_brief = compose_subscription_brief_text(system_prompt, prompt)
    sent_bytes = len(assembled_brief.encode("utf-8"))
    max_tokens_step = compute_ag_max_tokens_per_user_input_step(sent_bytes)

    # 1. GetUserStatus로 modelOrAlias 동적 해석 (하드코딩 금지)
    st_status, resp_status = _post(_AG_RPC_GET_USER_STATUS, {})
    if st_status != 200:
        raise ProviderCallError(
            f"AG GetUserStatus RPC 실패(status={st_status}): {str(resp_status)[:300]}",
            failure_actor="vendor",
        )
    requested_model_or_alias = resolve_ag_requested_model_or_alias(resp_status, dispatch_model)

    # 2. CreateConversation (빈 대화 생성)
    st_create, resp_create = _post(
        _AG_RPC_CREATE_CONVERSATION,
        {
            "projectId": project_id,
            "title": title,
            "model": dispatch_model,
            "tags": ["notefactory-subscription-cascade"],
        },
    )
    if st_create != 200:
        raise ProviderCallError(
            f"AG CreateConversation RPC 실패(status={st_create}): {str(resp_create)[:300]}",
            failure_actor="vendor",
        )
    conv_obj = resp_create.get("conversation")
    cid = conv_obj.get("id") if isinstance(conv_obj, Mapping) else resp_create.get("conversationId")
    if not isinstance(cid, str) or not cid.strip():
        raise ProviderCallError(
            f"AG CreateConversation 응답에 conversation.id가 없습니다: {str(resp_create)[:300]}",
            failure_actor="vendor",
        )
    cid = cid.strip()

    # 3. SendUserCascadeMessage (maxTokensPerUserInputStep 상향 단일 전송)
    t0 = time.monotonic()
    st_send, resp_send = _post(
        _AG_RPC_SEND_USER_CASCADE_MESSAGE,
        {
            "cascadeId": cid,
            "items": [{"text": assembled_brief}],
            "cascadeConfig": {
                "plannerConfig": {
                    "requestedModel": requested_model_or_alias,
                },
                "trajectoryConversionConfig": {
                    "maxTokensPerUserInputStep": max_tokens_step,
                },
            },
        },
        timeout=min(180.0, max(60.0, timeout_seconds)),
    )
    if st_send != 200:
        raise ProviderCallError(
            f"AG SendUserCascadeMessage RPC 실패(status={st_send}, cid={cid}): {str(resp_send)[:300]}",
            failure_actor="vendor",
        )

    # 4. GetConversation으로 RUN_STATE_IDLE 완료 대기
    deadline = t0 + max(1.0, float(timeout_seconds))
    final_run_state = None
    while True:
        st_get, resp_get = _post(_AG_RPC_GET_CONVERSATION, {"conversationId": cid})
        if st_get != 200:
            raise ProviderCallError(
                f"AG GetConversation RPC 실패(status={st_get}, cid={cid}): {str(resp_get)[:300]}",
                failure_actor="vendor",
            )
        state_obj = resp_get.get("state")
        run_state = state_obj.get("runState") if isinstance(state_obj, Mapping) else None
        final_run_state = run_state
        if run_state == "RUN_STATE_IDLE":
            break
        if run_state in _AG_TERMINAL_FAILURE_STATES:
            raise ProviderCallError(
                f"AG Cascade 실행 실패(runState={run_state}, cid={cid})",
                failure_actor="vendor",
            )
        if time.monotonic() >= deadline:
            raise ProviderCallError(
                f"AG Cascade 완료 대기 타임아웃({timeout_seconds:.0f}s, last={run_state}, cid={cid})",
                failure_actor="vendor",
            )
        if poll_interval_seconds > 0:
            time.sleep(poll_interval_seconds)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)

    # 5. transcript_full.jsonl에서 USER_INPUT 실수신 바이트 대조 및 응답 추출
    inspected = inspect_ag_transcript_full(
        cid,
        sent_bytes=sent_bytes,
        brain_dir=brain_dir,
        environ=environ,
    )
    transmission = {
        "transport": "ag_cascade_rpc",
        "conversation_id": cid,
        "sent_bytes": sent_bytes,
        "received_bytes": inspected["received_bytes"],
        "truncated_detected": bool(inspected["truncated_detected"]),
        "truncation_reason": inspected["truncation_reason"],
        "max_tokens_per_user_input_step": max_tokens_step,
        "requested_model_alias": requested_model_or_alias,
        "run_state": final_run_state,
    }
    if inspected["truncated_detected"]:
        raise AgCascadeInputTruncatedError(
            "AG Cascade 입력 전달 검증 실패(입력 절단 감지): "
            f"sent_bytes={sent_bytes}, received_bytes={inspected['received_bytes']}, "
            f"reason={inspected['truncation_reason']}, cid={cid}",
            transmission=transmission,
        )

    planner_text = inspected["planner_text"]
    if not planner_text.strip():
        raise ProviderCallError(
            f"AG Cascade 응답(PLANNER_RESPONSE)이 비어 있습니다(cid={cid}).",
            failure_actor="vendor",
        )

    in_tok = inspected["input_tokens"]
    cache_tok = inspected["cache_read_tokens"]
    out_tok = inspected["output_tokens"]
    total_in = (
        int(in_tok or 0) + int(cache_tok or 0)
        if (in_tok is not None or cache_tok is not None)
        else None
    )
    total_out = int(out_tok) if out_tok is not None else None
    usage_obj: dict[str, Any] | None = None
    if total_in is not None or total_out is not None:
        usage_obj = {
            "prompt_tokens": total_in,
            "completion_tokens": total_out,
            "total_tokens": (total_in or 0) + (total_out or 0),
            "cache_read_tokens": int(cache_tok) if cache_tok is not None else 0,
            "source": "ag_cascade_transcript",
        }
    receipt_obj = {
        "vendor": "agy",
        "transport": "ag_cascade_rpc",
        "conversationId": cid,
        "durationMs": elapsed_ms,
        "vendorUsage": (
            {
                "inputTokens": total_in,
                "outputTokens": total_out,
                "cacheReadTokens": int(cache_tok) if cache_tok is not None else 0,
                "source": "ag_cascade_transcript",
            }
            if usage_obj is not None
            else None
        ),
    }

    return {
        "text": planner_text,
        "provider": "agy",
        "model": inspected["planner_model"] or dispatch_model,
        "model_reported": "observed" if inspected["planner_model"] else "none",
        "requested_provider": "agy",
        "requested_model": dispatch_model,
        "finish_reason": "stop",
        "truncated_suspected": False,
        "usage": usage_obj,
        "receipt": receipt_obj,
        "input_transmission": transmission,
        "attempts": 1,
    }


@dataclass(frozen=True)
class VendorUsageSnapshot:
    """특정 구독 벤더의 실시간 남은 주간/5시간 사용량 스냅샷."""

    vendor: str
    source: str  # "vendor_usage_snapshot" | "agy_cli_usage_fallback" | "claude_oauth_429_unmeasured"
    weekly_remaining_pct: float | None
    five_hour_remaining_pct: float | None
    weekly_reset_at: str | None
    five_hour_reset_at: str | None
    unmeasured_reason: str | None = None


def _default_agy_cli_path() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    candidates: list[Path] = []
    if local_app_data:
        candidates.append(Path(local_app_data) / "agy" / "bin" / "agy.exe")
    if os.name == "nt":
        candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _run_agy_cli_usage_json(
    timeout_seconds: float = 15.0,
    *,
    fallback_reason: str = "local_rpc_unavailable",
) -> dict[str, Any]:
    """`%LOCALAPPDATA%/agy/bin/agy.exe usage --json` 단독 안전 폴백 실행."""
    exe = _default_agy_cli_path()
    if exe is None:
        raise SubscriptionUsageUnavailableError(
            f"AGY 사용량 조회 실패: {fallback_reason} 및 %LOCALAPPDATA%\\agy\\bin\\agy.exe 미존재."
        )
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_seconds,
        "shell": False,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([str(exe), "usage", "--json"], **run_kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SubscriptionUsageUnavailableError(
            f"AGY CLI 사용량 조회 실행 실패: {exc}"
        ) from exc
    if proc.returncode != 0:
        raise SubscriptionUsageUnavailableError(
            f"AGY CLI 사용량 조회가 비정상 종료했습니다(exit={proc.returncode})."
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SubscriptionUsageUnavailableError(
            f"AGY CLI 사용량 JSON 파싱 실패: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise SubscriptionUsageUnavailableError("AGY CLI 사용량 응답이 JSON 객체가 아닙니다.")
    return payload


def _parse_agy_cli_usage_payload(payload: Mapping[str, Any]) -> VendorUsageSnapshot:
    if payload.get("status") != "SUCCESS":
        raise SubscriptionUsageUnavailableError(
            f"AGY CLI 사용량 응답 상태가 SUCCESS가 아닙니다: {payload.get('status')!r}"
        )
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, Mapping) else None
    groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(groups, list):
        raise SubscriptionUsageUnavailableError("AGY CLI 사용량 응답에 command.data.groups가 없습니다.")

    gemini_group = None
    for grp in groups:
        if not isinstance(grp, Mapping):
            continue
        name = str(grp.get("name") or "").lower()
        if "gemini" in name:
            gemini_group = grp
            break
    if gemini_group is None:
        raise SubscriptionUsageUnavailableError("AGY CLI 사용량 응답에서 Gemini Models 그룹을 찾지 못했습니다.")

    buckets = gemini_group.get("buckets")
    if not isinstance(buckets, list):
        raise SubscriptionUsageUnavailableError("AGY CLI Gemini 그룹에 buckets 정보가 없습니다.")

    weekly_pct: float | None = None
    five_pct: float | None = None
    weekly_reset: str | None = None
    five_reset: str | None = None
    for bucket in buckets:
        if not isinstance(bucket, Mapping):
            continue
        window = str(bucket.get("window") or "").lower()
        frac = bucket.get("remaining_fraction")
        if not isinstance(frac, (int, float)):
            continue
        pct = round(float(frac) * 100.0, 2)
        reset_time = bucket.get("reset_time")
        reset_str = str(reset_time) if isinstance(reset_time, str) and reset_time.strip() else None
        if window in {"weekly", "seven", "7d"}:
            weekly_pct = pct
            weekly_reset = reset_str
        elif window in {"5h", "five"}:
            five_pct = pct
            five_reset = reset_str

    if weekly_pct is None:
        raise SubscriptionUsageUnavailableError("AGY CLI 사용량 응답에서 주간(weekly) 잔여량을 찾지 못했습니다.")
    return VendorUsageSnapshot(
        vendor="agy",
        source="agy_cli_usage_fallback",
        weekly_remaining_pct=weekly_pct,
        five_hour_remaining_pct=five_pct,
        weekly_reset_at=weekly_reset,
        five_hour_reset_at=five_reset,
    )


def _safe_finite_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        val = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _extract_window_pct_and_reset(window: Any) -> tuple[float | None, str | None]:
    if not isinstance(window, Mapping):
        return None, None
    left_val = _safe_finite_float(window.get("left"))
    if left_val is not None:
        pct = round(left_val * 100.0, 2)
    else:
        rem_val = _safe_finite_float(window.get("remainingPercent"))
        if rem_val is not None:
            pct = round(rem_val, 2)
        else:
            return None, None
    reset = window.get("resetAt") or window.get("reset_time")
    reset_str = str(reset) if isinstance(reset, str) and reset.strip() else None
    return pct, reset_str


def fetch_subscription_vendor_usage(
    vendor: str,
    *,
    snapshot_fn: Callable[[], dict[str, Any]] | None = None,
    agy_cli_fn: Callable[[], dict[str, Any]] | None = None,
) -> VendorUsageSnapshot:
    """실시간 구독 잔여량 조회(tools/vendor_usage.py 우선 + AGY CLI 폴백 + Claude 429 내성)."""
    norm_vendor = normalize_subscription_vendor(vendor)
    if snapshot_fn is None:
        from tools.vendor_usage import snapshot_usage

        snapshot = snapshot_usage()
    else:
        snapshot = snapshot_fn()

    providers = snapshot.get("providers") if isinstance(snapshot, Mapping) else None
    if not isinstance(providers, Mapping):
        providers = {}

    if norm_vendor == "agy":
        ag_entry = providers.get("antigravity")
        if isinstance(ag_entry, Mapping) and ag_entry.get("ok") is True:
            groups = ag_entry.get("groups")
            gemini = groups.get("gemini") if isinstance(groups, Mapping) else None
            windows = gemini.get("windows") if isinstance(gemini, Mapping) else None
            if isinstance(windows, Mapping):
                weekly_pct, weekly_reset = _extract_window_pct_and_reset(windows.get("seven"))
                five_pct, five_reset = _extract_window_pct_and_reset(windows.get("five"))
                if weekly_pct is not None:
                    return VendorUsageSnapshot(
                        vendor="agy",
                        source="vendor_usage_snapshot",
                        weekly_remaining_pct=weekly_pct,
                        five_hour_remaining_pct=five_pct,
                        weekly_reset_at=weekly_reset,
                        five_hour_reset_at=five_reset,
                    )
        reason = ag_entry.get("reason") if isinstance(ag_entry, Mapping) else None
        if reason in {"local_rpc_unavailable", "auth_error"}:
            cli_payload = (
                _run_agy_cli_usage_json(fallback_reason=str(reason))
                if agy_cli_fn is None
                else agy_cli_fn()
            )
            return _parse_agy_cli_usage_payload(cli_payload)
        raise SubscriptionUsageUnavailableError(
            f"AGY 실시간 사용량 조회 실패(fail-closed): reason={reason or 'unknown'}"
        )

    entry = providers.get(norm_vendor)
    if not isinstance(entry, Mapping) or entry.get("ok") is not True:
        reason = entry.get("reason") if isinstance(entry, Mapping) else None
        if norm_vendor == "claude" and reason in {"rate_limited", "window_unclassifiable"}:
            return VendorUsageSnapshot(
                vendor="claude",
                source="claude_oauth_429_unmeasured",
                weekly_remaining_pct=None,
                five_hour_remaining_pct=None,
                weekly_reset_at=None,
                five_hour_reset_at=None,
                unmeasured_reason=str(reason),
            )
        raise SubscriptionUsageUnavailableError(
            f"{norm_vendor} 실시간 사용량 조회 실패(fail-closed): reason={reason or 'unknown'}"
        )
    windows = entry.get("windows")
    if not isinstance(windows, Mapping):
        raise SubscriptionUsageUnavailableError(f"{norm_vendor} 사용량 응답에 windows 정보가 없습니다.")
    weekly_pct, weekly_reset = _extract_window_pct_and_reset(windows.get("seven"))
    five_pct, five_reset = _extract_window_pct_and_reset(windows.get("five"))
    if weekly_pct is None:
        raise SubscriptionUsageUnavailableError(
            f"{norm_vendor} 사용량 응답에서 주간(seven) 잔여량을 확인할 수 없습니다."
        )
    return VendorUsageSnapshot(
        vendor=norm_vendor,
        source="vendor_usage_snapshot",
        weekly_remaining_pct=weekly_pct,
        five_hour_remaining_pct=five_pct,
        weekly_reset_at=weekly_reset,
        five_hour_reset_at=five_reset,
    )


def resolve_effective_subscription_critic_policy(
    spec: SubscriptionModelSpec,
    critic_policy: str,
) -> tuple[str, str | None]:
    """구독 모델별 실효 검수 정책을 정규화한다.

    `codex` / `codex:gpt-6-luna`는 `same_vendor` 크리틱을 금지하고
    무료 Flash 검수(`high_quality_flash`)로 전환한다.
    """
    if critic_policy not in VALID_SUBSCRIPTION_CRITIC_POLICIES:
        raise SubscriptionModeError(f"알 수 없는 구독 검수 정책입니다: {critic_policy!r}")
    if (spec.key == "codex:gpt-6-luna" or spec.vendor == "codex") and critic_policy == "same_vendor":
        return "high_quality_flash", "same_vendor"
    return critic_policy, None


def estimate_single_note(
    source_chars: int,
    spec: SubscriptionModelSpec,
    *,
    critic_policy: str = DEFAULT_SUBSCRIPTION_CRITIC_POLICY,
    source_bytes: int | None = None,
    include_writer: bool = True,
) -> dict[str, Any]:
    """노트 1편의 쓰기+검수(또는 검수 전용) 예상 토큰·주간 감소(%p)·소요 시간을 산출한다."""
    effective_policy, _converted_from = resolve_effective_subscription_critic_policy(
        spec, critic_policy
    )
    chars = max(0, int(source_chars))
    effective_bytes = max(0, int(source_bytes)) if source_bytes is not None else chars
    prof = spec.estimation

    base_writer_in = int(math.ceil(prof.in_base + prof.in_per_char * chars))
    base_writer_out = min(prof.out_cap, int(math.ceil(prof.out_base + prof.out_per_char * chars)))
    base_writer_sec = prof.sec_base + prof.sec_per_char * chars + prof.dispatch_overhead_sec

    if not include_writer:
        writer_calls_per_note = 0
        writer_in = 0
        writer_out = 0
        writer_sec = 0.0
    else:
        writer_calls_per_note = 1
        writer_in = base_writer_in
        writer_out = base_writer_out
        writer_sec = round(base_writer_sec, 1)

    critic_calls_per_note = 0
    critic_in = 0
    critic_out = 0
    critic_sec = 0.0
    if effective_policy == "same_vendor":
        estimated_note_chars = int(round(base_writer_out * 1.4))
        # >100KB는 노트 길이 예측에 기대지 않고 보수적 상한 4회(long_note_4slice)를 유지하고,
        # <=100KB는 예상 노트 길이로 resolve_critic_split_plan(60KB·10,000자 또는 단독 14,000자 -> 4회)을 따른다.
        # 분할 비해당 시 기존 호환대로 agy=2회, 타 벤더=1회.
        if effective_bytes > LONG_NOTE_SPLIT_MIN_SOURCE_BYTES:
            critic_calls_per_note = LONG_DOC_SPLIT_CRITIC_MAX_SLICES
        else:
            split_triggered, split_max_slices, _split_reason = resolve_critic_split_plan(
                split_enabled=True,
                source_bytes=effective_bytes,
                note_chars=estimated_note_chars,
            )
            if split_triggered:
                critic_calls_per_note = split_max_slices
            else:
                critic_calls_per_note = 2 if spec.vendor == "agy" else 1
        if critic_calls_per_note == 1:
            critic_chars = chars + estimated_note_chars + 2_500
            critic_in = int(math.ceil(prof.in_base + prof.in_per_char * critic_chars))
            critic_out = min(4_000, int(math.ceil(500.0 + 0.02 * chars)))
            critic_sec = round(prof.sec_base * 0.6 + prof.sec_per_char * chars * 0.5 + prof.dispatch_overhead_sec, 1)
        else:
            slice_note_chars = int(math.ceil(estimated_note_chars / critic_calls_per_note))
            per_slice_chars = chars + slice_note_chars + 2_500
            per_slice_in = int(math.ceil(prof.in_base + prof.in_per_char * per_slice_chars))
            per_slice_out = min(4_000, int(math.ceil(500.0 + 0.02 * chars)))
            per_slice_sec = prof.sec_base * 0.6 + prof.sec_per_char * chars * 0.5 + prof.dispatch_overhead_sec
            critic_in = per_slice_in * critic_calls_per_note
            critic_out = per_slice_out * critic_calls_per_note
            critic_sec = round(per_slice_sec * critic_calls_per_note, 1)

    total_in = writer_in + critic_in
    total_out = writer_out + critic_out
    weighted_tokens = total_in + prof.output_weight * total_out
    weekly_drop_pct = round((weighted_tokens / 100_000.0) * prof.weekly_pct_per_100k_weighted, 2)
    total_sec = round(writer_sec + critic_sec, 1)

    # AG Hydrogen(및 고품질 허용 agy 모델) 경로에서 Stage 2 조건부 1회 수리 발생 시의 최대 추가 상한을 별도 병기
    # (기존 agy:gemini-4-hydrogen 반환 키·수치는 그대로 보존).
    conditional_repair_in = 0
    conditional_repair_out = 0
    conditional_repair_drop = 0.0
    if include_writer and spec.vendor == "agy" and effective_policy != "none":
        repair_chars = chars + int(base_writer_out * 1.4) + 1_500
        conditional_repair_in = int(math.ceil(prof.in_base + prof.in_per_char * repair_chars))
        conditional_repair_out = base_writer_out
        repair_weighted = conditional_repair_in + prof.output_weight * conditional_repair_out
        conditional_repair_drop = round(
            (repair_weighted / 100_000.0) * prof.weekly_pct_per_100k_weighted, 2
        )

    return {
        "source_chars": chars,
        "source_bytes": effective_bytes,
        "critic_policy": effective_policy,
        "writer_calls_per_note": writer_calls_per_note,
        "critic_calls_per_note": critic_calls_per_note,
        "writer_input_tokens": writer_in,
        "writer_output_tokens": writer_out,
        "critic_input_tokens": critic_in,
        "critic_output_tokens": critic_out,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "weekly_quota_drop_pct": weekly_drop_pct,
        "elapsed_seconds": total_sec,
        "conditional_repair_max_input_tokens": conditional_repair_in,
        "conditional_repair_max_output_tokens": conditional_repair_out,
        "conditional_repair_max_tokens": conditional_repair_in + conditional_repair_out,
        "conditional_repair_max_weekly_drop_pct": conditional_repair_drop,
    }


def estimate_subscription_run(
    source_chars_list: Sequence[int],
    *,
    spec: SubscriptionModelSpec,
    critic_policy: str = DEFAULT_SUBSCRIPTION_CRITIC_POLICY,
    usage_snapshot: VendorUsageSnapshot,
    source_bytes: Sequence[int] | int | None = None,
    include_writer: bool = True,
) -> dict[str, Any]:
    """단건 또는 일괄 구독 실행 전 사전 예상치 요약(편당 + 합계 + 실시간 잔여량)을 생성한다."""
    if not source_chars_list:
        raise SubscriptionModeError("예상치를 산출할 입력 항목이 0건입니다.")
    effective_policy, _converted_from = resolve_effective_subscription_critic_policy(
        spec, critic_policy
    )
    if source_bytes is None:
        bytes_list: list[int | None] = [None] * len(source_chars_list)
    elif isinstance(source_bytes, int) and not isinstance(source_bytes, bool):
        bytes_list = [int(source_bytes)] * len(source_chars_list)
    else:
        bytes_list = [int(b) for b in source_bytes]
        if len(bytes_list) != len(source_chars_list):
            raise SubscriptionModeError(
                f"source_bytes 길이({len(bytes_list)})가 source_chars_list 길이({len(source_chars_list)})와 다릅니다."
            )
    per_note = [
        estimate_single_note(
            chars,
            spec,
            critic_policy=effective_policy,
            source_bytes=sb,
            include_writer=include_writer,
        )
        for chars, sb in zip(source_chars_list, bytes_list)
    ]
    total_in = sum(item["input_tokens"] for item in per_note)
    total_out = sum(item["output_tokens"] for item in per_note)
    total_drop = round(sum(item["weekly_quota_drop_pct"] for item in per_note), 2)
    total_sec = round(sum(item["elapsed_seconds"] for item in per_note), 1)
    total_cond_repair_tokens = sum(item["conditional_repair_max_tokens"] for item in per_note)
    total_cond_repair_drop = round(
        sum(item["conditional_repair_max_weekly_drop_pct"] for item in per_note), 2
    )
    writer_calls_per_note = per_note[0]["writer_calls_per_note"]
    critic_calls_per_note = max(item["critic_calls_per_note"] for item in per_note)
    note_count = len(per_note)

    return {
        "vendor": spec.vendor,
        "model": spec.dispatch_model,
        "registry_key": spec.key,
        "critic_policy": effective_policy,
        "writer_calls_per_note": writer_calls_per_note,
        "critic_calls_per_note": critic_calls_per_note,
        "note_count": note_count,
        "per_note": per_note,
        "per_note_avg_input_tokens": round(total_in / note_count),
        "per_note_avg_output_tokens": round(total_out / note_count),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "weekly_quota_drop_pct": total_drop,
        "weekly_window_denominator": "seven-day window 100%",
        "elapsed_seconds": total_sec,
        "conditional_repair_max_tokens": total_cond_repair_tokens,
        "conditional_repair_max_weekly_drop_pct": total_cond_repair_drop,
        "remaining_weekly_pct_before": usage_snapshot.weekly_remaining_pct,
        "remaining_five_hour_pct_before": usage_snapshot.five_hour_remaining_pct,
        "weekly_reset_at": usage_snapshot.weekly_reset_at,
        "five_hour_reset_at": usage_snapshot.five_hour_reset_at,
        "usage_source": usage_snapshot.source,
        "usage_unmeasured_reason": usage_snapshot.unmeasured_reason,
    }


def format_subscription_estimate(estimate: Mapping[str, Any]) -> str:
    """실행 전 사용자에게 제시할 구독 모드 예상치·현재 잔여량 안내 텍스트를 포맷한다."""
    five_str = (
        f"{estimate['remaining_five_hour_pct_before']:.2f}%"
        if estimate.get("remaining_five_hour_pct_before") is not None
        else "미제공"
    )
    reset_str = estimate.get("weekly_reset_at") or "미제공"
    weekly_before = estimate.get("remaining_weekly_pct_before")
    if weekly_before is not None:
        weekly_str = f"주간 {float(weekly_before):.2f}% (리셋: {reset_str})"
    else:
        usage_source = str(estimate.get("usage_source") or "")
        unmeasured_label = (
            "미측정(OAuth 429)"
            if usage_source == "claude_oauth_429_unmeasured"
            or estimate.get("usage_unmeasured_reason") in {"rate_limited", "window_unclassifiable"}
            else "미측정"
        )
        weekly_str = f"주간 {unmeasured_label}"
    drop = float(estimate["weekly_quota_drop_pct"])
    drop_note = " (벤더 표시 해상도 0.1%p 미만 가능)" if drop < 0.1 else ""
    raw_wc = estimate.get("writer_calls_per_note")
    writer_calls = 1 if raw_wc is None else int(raw_wc)
    critic_calls = int(estimate.get("critic_calls_per_note", 0) or 0)
    basis_parts = ["검수 전용 기준" if writer_calls == 0 else "쓰기+검수 합산 기준"]
    if critic_calls > 1:
        basis_parts.append(f"분할 검수 최대 {critic_calls}회 포함")
    call_basis = ", ".join(basis_parts)
    model_display = format_model_display_label(
        str(estimate["vendor"]),
        str(estimate["model"]),
        model_reported=str(estimate.get("model_reported") or "none"),
    )
    lines = [
        "[구독 모드 실행 전 예상치 — 사용자 승인 필요]",
        f"  - 벤더 / 모델: {estimate['vendor']} / {model_display} (검수 정책: {estimate['critic_policy']})",
        f"  - 대상 편 수: {estimate['note_count']}편 ({call_basis})",
        f"  - 편당 평균 예상 토큰: 입력 {estimate['per_note_avg_input_tokens']:,} / 출력 {estimate['per_note_avg_output_tokens']:,}",
        f"  - 합계 예상 토큰: 입력 {estimate['input_tokens']:,} / 출력 {estimate['output_tokens']:,}",
        f"  - 주간 잔여량 창(seven-day window 100%) 대비 예상 감소: -{drop:.2f}%p{drop_note}",
        f"  - 예상 소요 시간: 약 {estimate['elapsed_seconds']:.1f}초",
        f"  - 현재 남은 사용량: {weekly_str} / 5시간 {five_str}",
    ]
    cond_tokens = int(estimate.get("conditional_repair_max_tokens", 0) or 0)
    cond_drop = float(estimate.get("conditional_repair_max_weekly_drop_pct", 0.0) or 0.0)
    if cond_tokens > 0:
        lines.append(
            f"  - 조건부 1회 수리(verified_ungrounded 적발 시) 최대 추가 상한: "
            f"+{cond_tokens:,} tokens (주간 최대 -{cond_drop:.2f}%p 추가)"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class SubscriptionApproval:
    """사용자 구독 승인 검증 완료 레코드(`.run.json` 저장용)."""

    approved: bool
    vendor: str
    model: str
    max_notes: int
    approval_text: str
    approved_at: str
    critic_policy: str
    models: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "approved": self.approved,
            "vendor": self.vendor,
            "model": self.model,
            "max_notes": self.max_notes,
            "approval_text": self.approval_text,
            "approved_at": self.approved_at,
            "critic_policy": self.critic_policy,
        }
        if self.models:
            payload["models"] = list(self.models)
        return payload


def validate_subscription_approval(
    *,
    spec: SubscriptionModelSpec,
    approval_text: str | None,
    approved_at: str | None,
    approved_vendor: str | None = None,
    approved_model: str | None = None,
    max_notes: int = 1,
    requested_notes: int = 1,
    critic_policy: str = DEFAULT_SUBSCRIPTION_CRITIC_POLICY,
) -> SubscriptionApproval:
    """사용자 승인 원문·시각·벤더·모델·최대 편 수를 엄격 검증한다(미충족 시 호출 0회)."""
    text = (approval_text or "").strip()
    if not text:
        raise SubscriptionApprovalRequiredError(
            "구독 모드는 사용자 승인 없이 실행할 수 없습니다(--subscription-approval-text 누락). 호출 0회로 중단합니다."
        )
    ts = (approved_at or "").strip()
    if not ts:
        raise SubscriptionApprovalRequiredError(
            "구독 모드 승인 시각(--subscription-approved-at)이 필요합니다. 호출 0회로 중단합니다."
        )
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SubscriptionApprovalRequiredError(
            f"구독 모드 승인 시각(--subscription-approved-at)이 ISO-8601 형식이 아닙니다: {ts!r}"
        ) from exc

    if approved_vendor is not None and approved_vendor.strip():
        norm_av = normalize_subscription_vendor(approved_vendor)
        if norm_av != spec.vendor:
            raise SubscriptionApprovalRequiredError(
                f"승인된 벤더({norm_av})와 실행 요청 벤더({spec.vendor})가 일치하지 않습니다. 호출 0회로 중단합니다."
            )
    if approved_model is not None and approved_model.strip():
        norm_am = normalize_subscription_model(spec.vendor, approved_model)
        if norm_am != spec.model_id and approved_model.strip().lower() != spec.dispatch_model.lower():
            raise SubscriptionApprovalRequiredError(
                f"승인된 모델({approved_model})와 실행 요청 모델({spec.dispatch_model})이 일치하지 않습니다. 호출 0회로 중단합니다."
            )

    if not isinstance(max_notes, int) or max_notes < 1:
        raise SubscriptionApprovalRequiredError(
            f"구독 모드 승인 최대 편 수(--subscription-max-notes)는 1 이상의 정수여야 합니다: {max_notes!r}"
        )
    if requested_notes > max_notes:
        raise SubscriptionMaxNotesExceededError(
            f"구독 모드 승인 최대 편 수({max_notes}편)를 초과했습니다(요청 {requested_notes}편). "
            "초과 지점에서 호출 0회로 즉시 중단합니다."
        )

    return SubscriptionApproval(
        approved=True,
        vendor=spec.vendor,
        model=spec.dispatch_model,
        max_notes=max_notes,
        approval_text=text,
        approved_at=ts,
        critic_policy=critic_policy,
    )


def build_usage_comparison(
    *,
    estimate: Mapping[str, Any],
    usage_before: VendorUsageSnapshot,
    usage_after: VendorUsageSnapshot | None,
    elapsed_seconds: float,
    receipts: Sequence[Mapping[str, Any]] = (),
    vendor: str,
) -> dict[str, Any]:
    """완료 후 사전 예상치와 실사용량을 나란히 대조하는 구조체를 생성한다."""
    norm_vendor = normalize_subscription_vendor(vendor)
    actual_in: int | None = None
    actual_out: int | None = None
    measured_from_cascade = False

    for rec in receipts:
        if not isinstance(rec, Mapping):
            continue
        if rec.get("transport") == "ag_cascade_rpc":
            measured_from_cascade = True
        vu = rec.get("vendorUsage")
        if not isinstance(vu, Mapping):
            vu = rec.get("usage") if isinstance(rec.get("usage"), Mapping) else None
        if isinstance(vu, Mapping):
            if vu.get("source") == "ag_cascade_transcript":
                measured_from_cascade = True
            in_parts = [
                int(v)
                for v in (
                    vu.get("inputTokens"),
                    vu.get("cacheCreationInputTokens"),
                    vu.get("cacheReadInputTokens"),
                )
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            ]
            if in_parts:
                actual_in = (actual_in or 0) + sum(in_parts)
            else:
                prompt_tok = vu.get("prompt_tokens")
                if isinstance(prompt_tok, (int, float)) and not isinstance(prompt_tok, bool):
                    actual_in = (actual_in or 0) + int(prompt_tok)
            out = vu.get("outputTokens")
            if out is None:
                out = vu.get("completion_tokens")
            if isinstance(out, (int, float)) and not isinstance(out, bool):
                actual_out = (actual_out or 0) + int(out)

    if actual_in is not None or actual_out is not None:
        token_measurement = (
            "measured_from_ag_cascade_transcript"
            if measured_from_cascade
            else "measured_from_portable_receipt"
        )
    elif norm_vendor == "agy":
        token_measurement = "unsupported_by_agy_cli"
    else:
        token_measurement = "unavailable"

    after_weekly = usage_after.weekly_remaining_pct if usage_after is not None else None
    before_weekly = usage_before.weekly_remaining_pct
    if before_weekly is not None and after_weekly is not None:
        weekly_drop_actual: float | None = round(max(0.0, before_weekly - after_weekly), 2)
    else:
        weekly_drop_actual = None

    # agy 영수증은 백엔드 실측 모델명 보고가 없어 「요청한 모델」로 구분한다.
    model_label_kind = "observed"
    if norm_vendor == "agy":
        any_observed = any(
            str(r.get("model_reported") or "").strip().lower() == "observed"
            for r in receipts
            if isinstance(r, Mapping)
        )
        if not any_observed:
            model_label_kind = "requested"

    return {
        "vendor": norm_vendor,
        "model_label_kind": model_label_kind,
        "estimate": {
            "input_tokens": int(estimate["input_tokens"]),
            "output_tokens": int(estimate["output_tokens"]),
            "weekly_quota_drop_pct": float(estimate["weekly_quota_drop_pct"]),
            "elapsed_seconds": float(estimate["elapsed_seconds"]),
            "remaining_weekly_pct_before": before_weekly,
        },
        "actual": {
            "input_tokens": actual_in,
            "output_tokens": actual_out,
            "token_measurement": token_measurement,
            "weekly_quota_drop_pct": weekly_drop_actual,
            "remaining_weekly_pct_before": before_weekly,
            "remaining_weekly_pct_after": after_weekly,
            "usage_source_before": usage_before.source,
            "usage_source_after": usage_after.source if usage_after is not None else None,
            "elapsed_seconds": round(float(elapsed_seconds), 1),
        },
    }


def format_usage_comparison(comparison: Mapping[str, Any]) -> str:
    """예상치 대 실사용량 비교표를 사용자 화면 출력용 문자열로 포맷한다."""
    est = comparison["estimate"]
    act = comparison["actual"]
    in_act = f"{act['input_tokens']:,}" if act["input_tokens"] is not None else f"미제공({act['token_measurement']})"
    out_act = f"{act['output_tokens']:,}" if act["output_tokens"] is not None else f"미제공({act['token_measurement']})"
    if act["weekly_quota_drop_pct"] is not None:
        drop_val = float(act["weekly_quota_drop_pct"])
        drop_act = (
            f"{drop_val:.2f}%p (표시 해상도 0.1%p 미만)"
            if drop_val == 0.0
            else f"-{drop_val:.2f}%p"
        )
    else:
        drop_act = "미측정"
    rem_before_val = act.get("remaining_weekly_pct_before")
    if rem_before_val is not None:
        rem_before = f"{float(rem_before_val):.2f}%"
    else:
        rem_before = (
            "미측정(OAuth 429)"
            if act.get("usage_source_before") == "claude_oauth_429_unmeasured"
            else "미측정"
        )
    rem_after_val = act.get("remaining_weekly_pct_after")
    if rem_after_val is not None:
        rem_after = f"{float(rem_after_val):.2f}%"
    else:
        rem_after = (
            "미측정(OAuth 429)"
            if act.get("usage_source_after") == "claude_oauth_429_unmeasured"
            else "미측정"
        )
    model_label_note = (
        " (요청한 모델 기준 — 백엔드 실측 모델 미보고)"
        if comparison.get("model_label_kind") == "requested"
        else ""
    )
    lines = [
        f"[구독 모드 예상 vs 실사용량 비교{model_label_note}]",
        f"  - 입력 토큰: 예상 {est['input_tokens']:,} | 실측 {in_act}",
        f"  - 출력 토큰: 예상 {est['output_tokens']:,} | 실측 {out_act}",
        f"  - 주간 잔여 변화: 예상 -{est['weekly_quota_drop_pct']:.2f}%p | 실측 {drop_act} ({rem_before} -> {rem_after})",
        f"  - 소요 시간: 예상 {est['elapsed_seconds']:.1f}초 | 실측 {act['elapsed_seconds']:.1f}초",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# M5+M6 결정적 무료 감사 스캐너(0토큰·외부 호출 0회)
# ---------------------------------------------------------------------------

_M6_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
_M6_SSH_RE = re.compile(r"git@[A-Za-z0-9._-]+:[A-Za-z0-9._/-]+")
_M6_CLI_INSTALL_RE = re.compile(
    r"(?:^|[\s`$])((?:npx|git\s+clone|pip\s+install|npm\s+(?:install|i)|"
    r"pnpm\s+add|yarn\s+add|uv\s+(?:pip|tool)\s+install|brew\s+install)\s+[^\n`]+)",
    re.IGNORECASE,
)
_M6_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_M6_TIMESTAMP_RE = re.compile(r"\[?(?:t=)?\d{1,2}:\d{2}(?::\d{2})?\]?", re.IGNORECASE)
_M6_DATE_RE = re.compile(r"\b\d{4}[-./]\d{1,2}[-./]\d{1,2}\b")
_M6_LIST_PREFIX_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+\d+[.)]?\s*|\d+[.)]\s+)")
_M6_NUMBER_EXPR_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?(?:\s*[~-]\s*\d+(?:,\d{3})*(?:\.\d+)?)?"
    r"(?:\s*(?:%|배|개|건|명|원|만|억|시간|분|초|일|주|달|개월|년))?"
)
_M6_RAW_NUM_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_M6_REPO_SLUG_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_.-]{1,}/[A-Za-z0-9_.-]{2,}\b")
_M6_PROPER_NOUN_RE = re.compile(r"\b[A-Z][A-Za-z0-9_.-]{2,}\b")
_M6_INLINE_CODE_RE = re.compile(r"`([^`\n]{2,80})`")

_M6_ALLOWED_META_TOKENS = frozenset(
    {
        "AI",
        "UI",
        "UX",
        "URL",
        "URLs",
        "CLI",
        "CLIs",
        "API",
        "APIs",
        "OCR",
        "SNS",
        "Q&A",
        "PDF",
        "JSON",
        "HTML",
        "CSS",
        "SQL",
        "CSV",
        "SSH",
        "HTTP",
        "HTTPS",
        "NA",
        "D1",
        "D2",
        "D3",
        "M1",
        "M5",
        "M6",
        "FAQ",
        "SEO",
        "SaaS",
        "B2B",
        "B2C",
        "KPI",
        "ROI",
        "CTA",
        "LLM",
        "LLMs",
        "GPT",
        "SDK",
        "IDE",
        "MCP",
        "RAG",
        "TTS",
        "STT",
        "UTF",
        "ASCII",
        "YAML",
        "XML",
        "NOTE",
        "TODO",
        "README",
        "SOURCE",
        "Markdown",
    }
)

_M6_BOILERPLATE_PHRASES = (
    "구체적 목적·제공 내용은 텍스트 글에 명시된 이유 없음",
    "구체적 목적은 텍스트 글에 명시된 이유 없음",
    "텍스트 글에 명시된 이유 없음",
    "전사에 명시된 이유 없음",
    "원문에 명시된 이유 없음",
)


def _strip_markdown_non_prose_for_m6(text: str) -> str:
    """M6 숫자·고유명사 대조 전 HTML 주석·URL·SSH·타임스탬프·날짜·목록 번호를 걷어낸다."""
    cleaned = _M6_HTML_COMMENT_RE.sub(" ", text)
    cleaned = _M6_URL_RE.sub(" ", cleaned)
    cleaned = _M6_SSH_RE.sub(" ", cleaned)
    cleaned = _M6_TIMESTAMP_RE.sub(" ", cleaned)
    cleaned = _M6_DATE_RE.sub(" ", cleaned)
    cleaned = _M6_LIST_PREFIX_RE.sub(" ", cleaned)
    return cleaned


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.strip()
        if not key or key.casefold() in seen:
            continue
        seen.add(key.casefold())
        out.append(key)
    return out


def build_deterministic_m6_audit_hints(source_text: str, draft_note: str) -> dict[str, Any]:
    """`codex:gpt-6-luna`용 무료 결정적 M6 감사 플래그와 원문 매핑표를 생성한다.

    외부 LLM·API 호출을 0회 수행하며 순수 Python 표준 라이브러리만으로 다음 4종을 산출한다:
    1. `unverified_numbers`: 초안에 있으나 원문에 숫자 토큰이 존재하지 않는 숫자·범위 표현
    2. `unverified_proper_nouns`: 초안에 있으나 원문(대소문자 무시)에 없는 영문 고유명사·저장소명·식별자
    3. `source_url_anchor_table`: 원문의 URL·`git@`·설치 명령어 1:1 원문 행(앞뒤 1줄 포함) 매핑표
    4. `prompt_boilerplate_leaks`: 초안 본문에 누출된 프롬프트 지시문 예시 틀 문구
    """
    source_lower = source_text.casefold()
    source_clean = _strip_markdown_non_prose_for_m6(source_text)
    draft_clean = _strip_markdown_non_prose_for_m6(draft_note)

    # 1. 원문 미존재 숫자·범위 플래그
    source_num_tokens = {tok.replace(",", "") for tok in _M6_RAW_NUM_RE.findall(source_clean)}
    # URL/날짜 등에 포함된 원문 숫자도 보조 허용(출처 번호·버전 오탐 방지)
    source_num_tokens.update(tok.replace(",", "") for tok in _M6_RAW_NUM_RE.findall(source_text))
    unverified_numbers: list[str] = []
    for m in _M6_NUMBER_EXPR_RE.finditer(draft_clean):
        expr = m.group(0).strip()
        if not expr:
            continue
        nums = [tok.replace(",", "") for tok in _M6_RAW_NUM_RE.findall(expr)]
        if not nums:
            continue
        if any(n not in source_num_tokens for n in nums):
            unverified_numbers.append(expr)
        elif ("~" in expr or "-" in expr) and len(nums) >= 2:
            # 원문에 범위 표기가 전혀 없는데 임의로 범위를 합성한 경우도 주의 플래그
            compact_range_tilde = f"{nums[0]}~{nums[1]}"
            compact_range_dash = f"{nums[0]}-{nums[1]}"
            source_no_space = re.sub(r"\s+", "", source_text)
            if compact_range_tilde not in source_no_space and compact_range_dash not in source_no_space:
                unverified_numbers.append(expr)
    unverified_numbers = _dedupe_preserve_order(unverified_numbers)

    # 2. 원문 미존재 영문 고유명사·저장소명·백틱 식별자 플래그
    allowed_lower = {tok.casefold() for tok in _M6_ALLOWED_META_TOKENS}
    candidate_nouns: list[str] = []
    for slug in _M6_REPO_SLUG_RE.findall(draft_clean):
        if slug.casefold() in {"ui/ux", "q/a", "http/https", "i/o"}:
            continue
        candidate_nouns.append(slug)
    for token in _M6_PROPER_NOUN_RE.findall(draft_clean):
        if token.casefold() in allowed_lower:
            continue
        candidate_nouns.append(token)
    for code_span in _M6_INLINE_CODE_RE.findall(draft_note):
        span = code_span.strip()
        if not span or _M6_URL_RE.match(span) or _M6_SSH_RE.match(span):
            continue
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_./-]{2,}", span):
            if span.casefold() not in allowed_lower:
                candidate_nouns.append(span)

    unverified_proper_nouns: list[str] = []
    for noun in _dedupe_preserve_order(candidate_nouns):
        if noun.casefold() not in source_lower:
            unverified_proper_nouns.append(noun)

    # 3. 원문 다수 URL·SSH(`git@`)·설치 명령어 1:1 원문 행 매핑표
    source_lines = source_text.splitlines()
    anchor_table: list[dict[str, Any]] = []
    seen_anchors: set[tuple[str, str, int]] = set()
    for idx, line in enumerate(source_lines):
        prev_line = source_lines[idx - 1].strip() if idx > 0 else ""
        next_line = source_lines[idx + 1].strip() if idx + 1 < len(source_lines) else ""
        context_parts = [p for p in (prev_line, line.strip(), next_line) if p]
        context_text = " | ".join(context_parts)

        for url in _M6_URL_RE.findall(line):
            cleaned_url = url.rstrip(".,;:)")
            key = ("url", cleaned_url, idx + 1)
            if key not in seen_anchors:
                seen_anchors.add(key)
                anchor_table.append(
                    {
                        "kind": "url",
                        "token": cleaned_url,
                        "line_no": idx + 1,
                        "source_line": line.strip(),
                        "context": context_text,
                    }
                )
        for ssh_tok in _M6_SSH_RE.findall(line):
            cleaned_ssh = ssh_tok.rstrip(".,;:)")
            key = ("ssh", cleaned_ssh, idx + 1)
            if key not in seen_anchors:
                seen_anchors.add(key)
                anchor_table.append(
                    {
                        "kind": "ssh",
                        "token": cleaned_ssh,
                        "line_no": idx + 1,
                        "source_line": line.strip(),
                        "context": context_text,
                    }
                )
        for cli_m in _M6_CLI_INSTALL_RE.finditer(line):
            cmd = cli_m.group(1).strip().rstrip(".,;")
            key = ("cli", cmd, idx + 1)
            if key not in seen_anchors:
                seen_anchors.add(key)
                anchor_table.append(
                    {
                        "kind": "cli",
                        "token": cmd,
                        "line_no": idx + 1,
                        "source_line": line.strip(),
                        "context": context_text,
                    }
                )

    # 4. 프롬프트 지시문 예시 틀 문구 누출 플래그
    boilerplate_leaks: list[str] = []
    for phrase in _M6_BOILERPLATE_PHRASES:
        if phrase in draft_note:
            boilerplate_leaks.append(phrase)
    # 첫 줄 이후 본문에 source-block-density 표식이 중복 노출된 경우 탐지
    draft_lines = draft_note.splitlines()
    body_after_first = "\n".join(draft_lines[1:]) if len(draft_lines) > 1 else ""
    if "source-block-density:" in body_after_first:
        boilerplate_leaks.append("source-block-density: (본문 중복 노출)")

    return {
        "unverified_numbers": unverified_numbers,
        "unverified_proper_nouns": unverified_proper_nouns,
        "source_url_anchor_table": anchor_table,
        "prompt_boilerplate_leaks": _dedupe_preserve_order(boilerplate_leaks),
    }


def format_codex_luna_m5_m6_sheet(
    source_text: str,
    draft_note: str,
    m6_hints: Mapping[str, Any],
    *,
    reference_note_b: str | None = None,
) -> str:
    """Call 2(`M5` 원문 최종 심판 교정 패스)에 투입할 결정적 원문 추출 시트 및 M6 플래그를 조립한다."""
    lines: list[str] = ["[원문 결정적 추출 시트 B 및 M6 검증 플래그]"]

    # [수집 상태] 요약 포함
    stripped_src = source_text.lstrip()
    if stripped_src.startswith("[수집 상태]"):
        sep_idx = stripped_src.find("\n\n---\n\n")
        if sep_idx != -1:
            lines.append("### 1) 원문 [수집 상태] 블록")
            lines.append(stripped_src[:sep_idx].strip())

    # URL / SSH / CLI 1:1 매핑표
    anchors = list(m6_hints.get("source_url_anchor_table") or [])
    lines.append("### 2) 원문 URL · SSH(git@) · 설치 명령어 1:1 행 매핑표")
    if anchors:
        for row in anchors:
            lines.append(
                f"- [{row['kind']}] L{row['line_no']} `{row['token']}` | 원문 행: {row['source_line']} "
                f"| 인접 문맥: {row['context']}"
            )
    else:
        lines.append("- (없음)")

    # M6 플래그 목록
    unverified_nums = list(m6_hints.get("unverified_numbers") or [])
    unverified_nouns = list(m6_hints.get("unverified_proper_nouns") or [])
    leaks = list(m6_hints.get("prompt_boilerplate_leaks") or [])

    lines.append("### 3) M6 결정적 감사 플래그 (원문 대조 후 미확인 항목은 삭제·환원)")
    lines.append(
        "- 원문 미존재 숫자/범위: "
        + (", ".join(unverified_nums) if unverified_nums else "(없음)")
    )
    lines.append(
        "- 원문 미존재 영문 고유명사/식별자: "
        + (", ".join(unverified_nouns) if unverified_nouns else "(없음)")
    )
    lines.append(
        "- 프롬프트 틀 문구 누출: "
        + (", ".join(leaks) if leaks else "(없음)")
    )

    if reference_note_b:
        lines.append("\n### 4) 비교 참고 초안 B")
        lines.append(reference_note_b.strip())

    return "\n".join(lines)


def build_codex_luna_m5_m6_polish_prompt(source_kind: str) -> str:
    """`codex:gpt-6-luna` Call 2 원문 심판 교정용 시스템 프롬프트를 반환한다."""
    density_rule = (
        "- 반드시 첫 줄의 `<!-- source-block-density: body=..., author_comments=..., ocr=... -->` "
        "주석 형식을 유지하고, 본문 안에 중복 노출하지 마십시오.\n"
        if source_kind == "text_post"
        else "- 전사 타임스탬프 표기는 원문에 실제 존재하는 시각만 보존하십시오.\n"
    )
    return (
        "# 원문 최종 심판 교정 패스 (M5 + M6)\n\n"
        "당신은 `[원문 SOURCE]`를 유일한 최종 심판(Final Arbiter)으로 삼아 `[초안 노트 A]`를 "
        "사실 충실하게 교정해 완성된 지식노트 마크다운만 출력하는 편집자입니다.\n\n"
        "## 필수 교정 규칙\n"
        "1. **원문 최종 심판**: `[초안 노트 A]`와 `[원문 결정적 추출 시트 B 및 M6 검증 플래그]`를 "
        "`[원문 SOURCE]`와 대조하여 원문에 없는 내용·과장·오귀속을 즉시 바로잡으십시오.\n"
        "2. **M6 미검증 숫자·영문 고유명사 정리**: M6 플래그에 오른 원문 미존재 영문 고유명사·"
        "저장소명·임의 숫자 범위는 `[원문 SOURCE]`에 글자 그대로 확인되지 않으면 삭제하거나 원문 표현으로 환원하십시오.\n"
        "3. **URL · SSH(git@) · CLI 명령어 1:1 일치 및 백틱 금지**: 원문 매핑표의 모든 URL·`git@` 주소·"
        "설치 명령어는 원문 행에서 결합된 대상과 프로토콜을 정확히 1:1로 일치시키고, 일반 본문 및 링크 목록의 "
        "URL을 인라인 백틱(`` ` ``)으로 감싸지 마십시오.\n"
        "4. **프롬프트 틀 문구 제거**: 프롬프트 지시문 예시 문구(예: `...명시된 이유 없음`)를 본문에 "
        "기계적으로 복사하지 말고 자연스러운 사실 서술로 고치십시오.\n"
        f"{density_rule}"
        "5. 설명·해설·코드펜스 래핑 없이 완성된 최종 노트 마크다운 본문만 출력하십시오."
    )


def sanitize_prompt_boilerplate_leaks(markdown_text: str) -> str:
    """프롬프트 지시문 예시 틀 문구가 최종 노트 본문에 잔존하면 자연스러운 표현으로 결정적 치환한다."""
    cleaned = markdown_text
    for phrase in _M6_BOILERPLATE_PHRASES:
        if phrase in cleaned:
            cleaned = cleaned.replace(phrase, "원문에 세부 설명 없음")
    return cleaned


# ---------------------------------------------------------------------------
# Codex 구독 잠금 보존 구현: 무료 Flash 보수적 3열 STT 교정표 + Luna 1회 쓰기
# ---------------------------------------------------------------------------

# 전사 오인식 3열 교정표 추출 전용 무료 Flash 체인(무료 Helium/Hydrogen/Flash-Lite/codex/sol/terra 금지).
STT_CORRECTION_TABLE_EXTRACTOR_CHAIN: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
)

_STT_BOLD_FRAG_RE = re.compile(r"\*\*(.+?)\*\*")
_STT_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_STT_AMBIGUOUS_WORD_RE = re.compile(r"(?<![가-힣])(?:또는|추정|판단\s*불가|아마도?)(?![가-힣])")
_STT_TRAILING_ETC_RE = re.compile(r"(?:(?:\s|,|·|…)등|등등)\s*$")
_STT_TIMESTAMP_T_RE = re.compile(r"\[t=\d+(?:\.\d+)?s?\]", re.IGNORECASE)
_STT_NUM_UNIT_RE = re.compile(
    r"(\d+(?:,\d+)*(?:\.\d+)?)\s*"
    r"((?:천억|백억|십억|억)(?:\s*(?:달러|불|원|명|개|건))?"
    r"|(?:천만|백만|십만|만)(?:\s*(?:달러|불|원|명|개|건))?"
    r"|(?:천|백)(?:\s*(?:달러|불|원|명|개|건))?"
    r"|달러|불|원|명|개|건|%|년도?|시간|분|초|배)"
)
_STT_RAW_NUMBER_RE = re.compile(r"\d+(?:,\d+)*(?:\.\d+)?")
_STT_YEAR_4DIGIT_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_STT_UPPER_TICKER_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{3,5}(?![A-Za-z0-9])")

_STT_BASE_SCALES: tuple[tuple[str, str, Decimal, int], ...] = (
    ("천억", "cheoneok", Decimal(100_000_000_000), 10),
    ("백억", "baekeok", Decimal(10_000_000_000), 9),
    ("십억", "sipeok", Decimal(1_000_000_000), 8),
    ("억", "eok", Decimal(100_000_000), 7),
    ("천만", "cheonman", Decimal(10_000_000), 6),
    ("백만", "baekman", Decimal(1_000_000), 5),
    ("십만", "sipman", Decimal(100_000), 4),
    ("만", "man", Decimal(10_000), 3),
    ("천", "cheon", Decimal(1_000), 2),
    ("백", "baek", Decimal(100), 1),
    ("", "base", Decimal(1), 0),
)
_STT_SCALE_SUFFIX_SPECS: tuple[tuple[str, str], ...] = (
    ("원", "won"),
    ("달러", "foreign"),
    ("불", "foreign"),
    ("명", "count_myeong"),
    ("개", "count_gae"),
    ("건", "count_geon"),
)
_STT_UNIT_CLASSES: dict[str, str] = {
    "%": "percent",
    "년": "year",
    "년도": "year",
    "시간": "duration",
    "분": "duration",
    "초": "duration",
    "배": "multiplier",
}
_STT_SCALE_MULTIPLIERS: dict[str, tuple[Decimal, int]] = {}
_STT_SCALE_SLUGS: dict[str, str] = {}
_STT_SCALE_DOMAINS: dict[str, str] = {}
_STT_SCALE_HAS_EXPLICIT_UNIT: dict[str, bool] = {}
_STT_CLASS_DOMAINS: dict[str, str] = {}
for _prefix, _slug, _mult, _rank in _STT_BASE_SCALES:
    if _prefix:
        _prefix_cls = "won_eok" if _prefix == "억" else f"scale_{_slug}"
        _STT_SCALE_MULTIPLIERS[_prefix] = (_mult, _rank)
        _STT_SCALE_SLUGS[_prefix] = _slug
        _STT_SCALE_DOMAINS[_prefix] = "won"
        _STT_SCALE_HAS_EXPLICIT_UNIT[_prefix] = False
        _STT_UNIT_CLASSES[_prefix] = _prefix_cls
        _STT_CLASS_DOMAINS[_prefix_cls] = "won"
    for _suffix, _domain in _STT_SCALE_SUFFIX_SPECS:
        _tok = f"{_prefix}{_suffix}"
        _tok_cls = f"{_domain}_{_slug}"
        _STT_SCALE_MULTIPLIERS[_tok] = (_mult, _rank)
        _STT_SCALE_SLUGS[_tok] = _slug
        _STT_SCALE_DOMAINS[_tok] = _domain
        _STT_SCALE_HAS_EXPLICIT_UNIT[_tok] = True
        _STT_UNIT_CLASSES[_tok] = _tok_cls
        _STT_CLASS_DOMAINS[_tok_cls] = _domain
_STT_SYNONYM_UNIT_CLASSES = frozenset(
    {"year"} | {f"foreign_{slug}" for _prefix, slug, _mult, _rank in _STT_BASE_SCALES}
)
_STT_EMPTY_MARKERS = frozenset({"", "없음", "-", "—", "none", "n/a"})
_STT_YEAR_CLAUSE_BOUNDARIES = frozenset({"\n", ".", "!", "?"})
_STT_YEAR_LOCAL_WINDOW_CHARS = 30


def build_stt_3col_table_system_prompt() -> str:
    """무료 Flash 전용 보수적 3열 STT 교정표 추출 시스템 프롬프트를 반환한다."""
    return (
        "# 보수적 3열 STT 교정표 추출기\n\n"
        "당신은 전사 원문에서 명백한 음성인식(STT) 오인식만 골라 **3열 마크다운 표**로 정리하는 도구입니다.\n\n"
        "## 출력 형식 (절대 규칙)\n"
        "- **바꿔 쓸 말만 담는 아래 3열 표만 출력**하십시오. 앞뒤 설명·인사·코드펜스·추가 열(4열 이상)을 절대 쓰지 마십시오.\n"
        "| 원문 오인식 표현 | 고친 말 | 확실도 |\n"
        "| --- | --- | --- |\n"
        "- 확실히 바꿀 항목이 하나도 없으면 표 본문 행을 억지로 만들지 말고 헤더만 두거나 빈 응답으로 끝내십시오.\n\n"
        "## 보수적 판정 원칙\n"
        "1. **확정 항목만 기록**: 앞뒤 문맥·반복 등장·해당 분야의 명백한 표준 표기로 **확실하게 확인되는 것만** `확정`으로 적습니다.\n"
        "2. **원문 유지 우선**: 근거가 약하거나 추측에 기대는 표현, 애매한 유사 발음, 문맥상 멀쩡한 단어는 표에 넣지 않고 원문 그대로 둡니다. `불확실` 추측 후보도 억지로 생성하지 마십시오.\n"
        "3. **외부 지식 혼입 금지**: 원문에 없는 다른 모델명·요금제·플랜명·브랜드 접두사·외부 수치를 끌어오지 마십시오.\n"
        "4. **수치·연도·단위·티커 보호**: 연도·수치·퍼센트·화폐 단위·종목 티커는 원문 내 명확한 반복이나 모순 근거 없이는 절대 바꾸지 마십시오.\n"
        "5. **단일 확정 표기**: `고친 말`에는 물음표(`?`), 슬래시(`/`), `또는`, `추정`, `판단 불가`, `아마`, 말미 `등` 같은 복수 후보나 모호한 표현을 쓰지 마십시오."
    )


def _clean_stt_cell_text(value: str) -> str:
    """표 셀의 마크다운 강조·따옴표·백틱·중복 공백을 제거한다."""
    cleaned = value.replace("**", "").replace("__", "").replace("`", "").strip()
    cleaned = cleaned.strip("\"'“”‘’").strip()
    return re.sub(r"\s+", " ", cleaned)


def _normalize_for_stt_match(value: str) -> str:
    """공백·대소문자 차이를 없애 원문 근거 대조에 사용한다."""
    return re.sub(r"\s+", "", value).casefold()


def _extract_stt_raw_fragments(raw_expr: str) -> list[str]:
    """`원문 오인식 표현` 셀에서 핵심 대조 구절(`**...**` 강조 또는 `/` 분리 조각)을 뽑는다."""
    bold_frags = [_clean_stt_cell_text(m) for m in _STT_BOLD_FRAG_RE.findall(raw_expr)]
    bold_frags = [f for f in bold_frags if f]
    if bold_frags:
        return bold_frags
    if "/" in raw_expr:
        parts = [_clean_stt_cell_text(p) for p in raw_expr.split("/")]
        parts = [p for p in parts if p]
        if parts:
            return parts
    single = _clean_stt_cell_text(raw_expr)
    return [single] if single else []


def _parse_stt_table_rows(raw_md: str) -> tuple[list[tuple[str, str, str]], int]:
    """코드펜스·앞뒤 산문을 무시하고 3열 이상의 표 본문 행만 절단해 추출한다."""
    rows: list[tuple[str, str, str]] = []
    truncated_extra_cols = 0
    for raw_line in raw_md.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```") or "|" not in line:
            continue
        inner = line.strip("|")
        cells = [cell.strip() for cell in inner.split("|")]
        if len(cells) < 3:
            continue
        if len(cells) > 3:
            truncated_extra_cols += 1
        c0, c1, c2 = cells[0], cells[1], cells[2]
        if all(_STT_SEP_CELL_RE.fullmatch(c.replace(" ", "")) for c in (c0, c1, c2)):
            continue
        h0 = _clean_stt_cell_text(c0)
        h1 = _clean_stt_cell_text(c1)
        h2 = _clean_stt_cell_text(c2)
        if ("원문" in h0 and "오인식" in h0) or h1 == "고친 말" or h2 == "확실도":
            continue
        rows.append((c0, c1, c2))
    return rows, truncated_extra_cols


def _strip_stt_non_prose(text: str) -> str:
    """STT 수치/연도/단위 대조 전 HTML 주석·URL·SSH·전사 타임스탬프를 제거한다."""
    cleaned = _M6_HTML_COMMENT_RE.sub(" ", text)
    cleaned = _M6_URL_RE.sub(" ", cleaned)
    cleaned = _M6_SSH_RE.sub(" ", cleaned)
    cleaned = _M6_TIMESTAMP_RE.sub(" ", cleaned)
    cleaned = _STT_TIMESTAMP_T_RE.sub(" ", cleaned)
    return cleaned


def _iter_stt_num_unit_with_domain(text: str) -> list[tuple[str, str, str, Decimal | None, str | None]]:
    """텍스트에서 `(숫자, 압축 단위, 단위 계급, 배수 환산값, 도메인)` 목록을 추출한다.

    `"2억 3천만 달러"`처럼 무단위 배수 뒤에 명시 단위(달러/불/명/개/건)가 바로 이어지면
    같은 구간의 앞선 배수 토큰에도 말미 도메인·배수 슬러그 계급을 전파해 원화 집합 오염을 막는다.
    """
    raw_items: list[tuple[str, str, str, int, int, Decimal | None, str | None, bool, int]] = []
    for match in _STT_NUM_UNIT_RE.finditer(text):
        num_norm = match.group(1).replace(",", "")
        unit_compact = re.sub(r"\s+", "", match.group(2))
        unit_cls = _STT_UNIT_CLASSES.get(unit_compact)
        if not unit_cls:
            continue
        scale_info = _STT_SCALE_MULTIPLIERS.get(unit_compact)
        if scale_info is not None:
            mult, rank = scale_info
            scaled: Decimal | None = Decimal(num_norm) * mult
            domain: str | None = _STT_SCALE_DOMAINS[unit_compact]
            has_unit = _STT_SCALE_HAS_EXPLICIT_UNIT[unit_compact]
        else:
            rank = -1
            scaled = None
            domain = None
            has_unit = False
        raw_items.append(
            (num_norm, unit_compact, unit_cls, match.start(), match.end(), scaled, domain, has_unit, rank)
        )

    resolved: list[tuple[str, str, str, Decimal | None, str | None]] = []
    idx = 0
    total = len(raw_items)
    while idx < total:
        item = raw_items[idx]
        if item[5] is None:
            resolved.append((item[0], item[1], item[2], None, None))
            idx += 1
            continue
        run = [item]
        j = idx + 1
        while j < total:
            prev = run[-1]
            cur = raw_items[j]
            if (
                cur[5] is not None
                and not prev[7]
                and not text[prev[4] : cur[3]].strip()
                and cur[8] < prev[8]
            ):
                run.append(cur)
                j += 1
            else:
                break
        target_domain = run[-1][6]
        for r_item in run:
            if target_domain is not None and target_domain != "won":
                eff_cls = f"{target_domain}_{_STT_SCALE_SLUGS[r_item[1]]}"
            else:
                eff_cls = r_item[2]
            resolved.append((r_item[0], r_item[1], eff_cls, r_item[5], target_domain))
        idx = j
    return resolved


def _extract_stt_num_unit_pairs(text: str) -> list[tuple[str, str, str]]:
    """텍스트에서 `(정규화 숫자, 압축 단위, 단위 계급)` 목록을 추출한다."""
    return [
        (num_norm, unit_compact, unit_cls)
        for num_norm, unit_compact, unit_cls, _scaled, _domain in _iter_stt_num_unit_with_domain(text)
    ]


def _extract_stt_scale_abs_values(
    text: str,
) -> tuple[set[Decimal], set[Decimal], set[tuple[str, Decimal]]]:
    """한글·혼합 배수 금액·외화·비화폐 수량을 세 개의 정확한 십진 절대값 집합으로 엄격 분리한다.

    반환: `(won_money_values, foreign_money_values, count_values)`
    """
    won_money_values: set[Decimal] = set()
    foreign_money_values: set[Decimal] = set()
    count_values: set[tuple[str, Decimal]] = set()

    def _record(domain: str, value: Decimal) -> None:
        if domain == "won":
            won_money_values.add(value)
        elif domain == "foreign":
            foreign_money_values.add(value)
        elif domain.startswith("count_"):
            count_values.add((domain, value))

    run_items: list[tuple[Decimal, str, bool, int, int, int]] = []

    def _flush_run() -> None:
        if not run_items:
            return
        target_domain = run_items[-1][1]
        running_sum = Decimal(0)
        for pos, (scaled, _item_domain, _has_unit, _start, _end, _rank) in enumerate(run_items):
            _record(target_domain, scaled)
            running_sum += scaled
            if pos > 0:
                _record(target_domain, running_sum)
        run_items.clear()

    for match in _STT_NUM_UNIT_RE.finditer(text):
        unit_compact = re.sub(r"\s+", "", match.group(2))
        scale_info = _STT_SCALE_MULTIPLIERS.get(unit_compact)
        if scale_info is None:
            _flush_run()
            continue
        mult, rank = scale_info
        domain = _STT_SCALE_DOMAINS[unit_compact]
        has_unit = _STT_SCALE_HAS_EXPLICIT_UNIT[unit_compact]
        scaled = Decimal(match.group(1).replace(",", "")) * mult
        continues_run = (
            bool(run_items)
            and not run_items[-1][2]
            and not text[run_items[-1][4] : match.start()].strip()
            and rank < run_items[-1][5]
        )
        if not continues_run:
            _flush_run()
        run_items.append((scaled, domain, has_unit, match.start(), match.end(), rank))
    _flush_run()
    return won_money_values, foreign_money_values, count_values


def _is_stt_year_grounded_locally(
    year_tok: str,
    fragments: Sequence[str],
    source_prose: str,
    *,
    raw_clean: str = "",
    raw_years: set[str] | frozenset[str] = frozenset(),
    require_year_unit: bool = True,
) -> bool:
    """새 4자리 연도가 `raw` 인접 문맥(동일 문장/±30자)에 실제로 존재하는지 확인한다."""
    if raw_years:
        year_frags = [
            frag
            for frag in fragments
            if any(ry in _STT_YEAR_4DIGIT_RE.findall(frag) for ry in raw_years)
        ]
        search_frags: Sequence[str] = (
            year_frags if year_frags else ([raw_clean] if raw_clean else fragments)
        )
    else:
        search_frags = fragments

    for frag in search_frags:
        compact_frag = re.sub(r"\s+", "", frag)
        if not compact_frag:
            continue
        frag_pat = r"\s*".join(re.escape(ch) for ch in compact_frag)
        for m in re.finditer(frag_pat, source_prose, re.IGNORECASE):
            left = m.start()
            left_limit = max(0, m.start() - _STT_YEAR_LOCAL_WINDOW_CHARS)
            while left > left_limit and source_prose[left - 1] not in _STT_YEAR_CLAUSE_BOUNDARIES:
                left -= 1
            right = m.end()
            right_limit = min(len(source_prose), m.end() + _STT_YEAR_LOCAL_WINDOW_CHARS)
            while right < right_limit and source_prose[right] not in _STT_YEAR_CLAUSE_BOUNDARIES:
                right += 1
            window = source_prose[left:right]
            if require_year_unit:
                if any(
                    num_norm == year_tok and unit_cls == "year"
                    for num_norm, _unit_compact, unit_cls in _extract_stt_num_unit_pairs(window)
                ):
                    return True
            elif year_tok in _STT_YEAR_4DIGIT_RE.findall(window):
                return True
    return False


def filter_conservative_3col_stt_table(raw_md: str, source_text: str) -> tuple[str, dict[str, Any]]:
    """무료 Flash가 만든 교정표를 순수 Python 결정적 규칙으로 정제해 안전한 3열 표만 남긴다."""
    stats: dict[str, Any] = {
        "input_rows": 0,
        "kept_rows": 0,
        "dropped_uncertain": 0,
        "dropped_duplicate_or_noop": 0,
        "dropped_ambiguous": 0,
        "dropped_ungrounded_raw": 0,
        "dropped_ungrounded_number": 0,
        "dropped_unit_flip": 0,
        "dropped_ungrounded_ticker": 0,
        "truncated_extra_cols": 0,
    }
    if not raw_md or not raw_md.strip():
        return "", stats

    rows, extra_cols = _parse_stt_table_rows(raw_md)
    stats["truncated_extra_cols"] = extra_cols
    stats["input_rows"] = len(rows)
    if not rows:
        return "", stats

    source_raw_no_space = _normalize_for_stt_match(source_text)
    source_prose = _strip_stt_non_prose(source_text)
    source_num_set = {m.replace(",", "") for m in _STT_RAW_NUMBER_RE.findall(source_prose)}
    source_pairs = _extract_stt_num_unit_pairs(source_prose)
    source_pair_set = set(source_pairs)
    source_pair_cls_set = {
        (num_norm, unit_cls)
        for num_norm, _unit_compact, unit_cls in source_pairs
    }
    won_money_values, foreign_money_values, count_values = _extract_stt_scale_abs_values(
        source_prose
    )

    seen_raw: set[str] = set()
    kept_rows: list[tuple[str, str]] = []

    for raw_expr, fix_expr, certainty_expr in rows:
        certainty = _clean_stt_cell_text(certainty_expr)
        if certainty != "확정":
            stats["dropped_uncertain"] += 1
            continue

        raw_clean = _clean_stt_cell_text(raw_expr)
        fix_clean = _clean_stt_cell_text(fix_expr)
        raw_norm = _normalize_for_stt_match(raw_clean)
        fix_norm = _normalize_for_stt_match(fix_clean)
        if (
            raw_clean.casefold() in _STT_EMPTY_MARKERS
            or fix_clean.casefold() in _STT_EMPTY_MARKERS
            or raw_norm == fix_norm
        ):
            stats["dropped_duplicate_or_noop"] += 1
            continue

        if (
            "?" in fix_clean
            or "/" in fix_clean
            or _STT_AMBIGUOUS_WORD_RE.search(fix_clean)
            or _STT_TRAILING_ETC_RE.search(fix_clean)
        ):
            stats["dropped_ambiguous"] += 1
            continue

        fragments = _extract_stt_raw_fragments(raw_expr)
        if not fragments or not any(_normalize_for_stt_match(f) in source_raw_no_space for f in fragments):
            stats["dropped_ungrounded_raw"] += 1
            continue

        # 4자리 연도(19xx/20xx) 변경 시 원문 내 raw 인접 문맥에 새 연도가 없으면 차단
        raw_years = set(_STT_YEAR_4DIGIT_RE.findall(raw_clean))
        fix_years = set(_STT_YEAR_4DIGIT_RE.findall(fix_clean))
        new_years = fix_years - raw_years
        grounded_new_years: set[str] = set()
        if new_years:
            year_rejected = False
            for year_tok in new_years:
                if year_tok not in source_num_set or not _is_stt_year_grounded_locally(
                    year_tok,
                    fragments,
                    source_prose,
                    raw_clean=raw_clean,
                    raw_years=raw_years,
                ):
                    stats["dropped_ungrounded_number"] += 1
                    year_rejected = True
                    break
                grounded_new_years.add(year_tok)
            if year_rejected:
                continue

        # 동일 유지 (숫자, 단위) 쌍을 소거하고 새로 생기거나 바뀐 숫자/단위/규모만 검증
        raw_counter = Counter(_extract_stt_num_unit_pairs(raw_clean))
        fix_counter = Counter(_extract_stt_num_unit_pairs(fix_clean))
        raw_rem = raw_counter - fix_counter
        fix_rem = fix_counter - raw_counter

        raw_rem_classes_by_num: dict[str, set[str]] = {}
        raw_rem_classes: set[str] = set()
        for r_num_norm, _r_unit_compact, r_cls in raw_rem.elements():
            raw_rem_classes_by_num.setdefault(r_num_norm, set()).add(r_cls)
            raw_rem_classes.add(r_cls)

        num_rejected = False
        for f_num_norm, unit_compact, new_cls in fix_rem.elements():
            if new_cls == "year" and _STT_YEAR_4DIGIT_RE.fullmatch(f_num_norm):
                is_same_year_synonym = "year" in raw_rem_classes_by_num.get(f_num_norm, set())
                is_local_year = (
                    f_num_norm in grounded_new_years
                    or is_same_year_synonym
                    or (
                        f_num_norm in raw_years
                        and _is_stt_year_grounded_locally(
                            f_num_norm,
                            fragments,
                            source_prose,
                            raw_clean=raw_clean,
                            raw_years=raw_years,
                        )
                    )
                )
                if is_local_year and (f_num_norm, new_cls) in source_pair_cls_set:
                    continue
                if f_num_norm not in source_num_set:
                    stats["dropped_ungrounded_number"] += 1
                else:
                    comparable_old = raw_rem_classes_by_num.get(f_num_norm) or raw_rem_classes
                    if comparable_old and new_cls not in comparable_old:
                        stats["dropped_unit_flip"] += 1
                    else:
                        stats["dropped_ungrounded_number"] += 1
                num_rejected = True
                break
            if (f_num_norm, unit_compact, new_cls) in source_pair_set:
                continue
            if new_cls in _STT_SYNONYM_UNIT_CLASSES and (f_num_norm, new_cls) in source_pair_cls_set:
                continue
            scale_info = _STT_SCALE_MULTIPLIERS.get(unit_compact)
            if scale_info is not None:
                domain = _STT_CLASS_DOMAINS.get(new_cls)
                abs_val = Decimal(f_num_norm) * scale_info[0]
                if domain == "won" and abs_val in won_money_values:
                    continue
                if domain == "foreign" and abs_val in foreign_money_values:
                    continue
                if domain is not None and domain.startswith("count_") and (domain, abs_val) in count_values:
                    continue
            if f_num_norm not in source_num_set:
                stats["dropped_ungrounded_number"] += 1
                num_rejected = True
                break
            comparable_old = raw_rem_classes_by_num.get(f_num_norm) or raw_rem_classes
            if comparable_old and new_cls not in comparable_old:
                stats["dropped_unit_flip"] += 1
            else:
                stats["dropped_ungrounded_number"] += 1
            num_rejected = True
            break
        if num_rejected:
            continue

        # 미근거 영문 대문자 3~5자 티커/약어 교체 차단
        raw_tickers = set(_STT_UPPER_TICKER_RE.findall(raw_clean))
        fix_tickers = set(_STT_UPPER_TICKER_RE.findall(fix_clean))
        new_tickers = fix_tickers - raw_tickers
        if raw_tickers and new_tickers:
            ungrounded_ticker = False
            for tok in new_tickers:
                if not re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])",
                    source_text,
                    re.IGNORECASE,
                ):
                    ungrounded_ticker = True
                    break
            if ungrounded_ticker:
                stats["dropped_ungrounded_ticker"] += 1
                continue

        if raw_norm in seen_raw:
            stats["dropped_duplicate_or_noop"] += 1
            continue
        seen_raw.add(raw_norm)
        kept_rows.append((raw_clean, fix_clean))

    stats["kept_rows"] = len(kept_rows)
    if not kept_rows:
        return "", stats

    out_lines = [
        "| 원문 오인식 표현 | 고친 말 | 확실도 |",
        "| --- | --- | --- |",
    ]
    for raw_clean, fix_clean in kept_rows:
        out_lines.append(f"| {raw_clean} | {fix_clean} | 확정 |")
    return "\n".join(out_lines), stats


def build_codex_luna_stt_table_addendum() -> str:
    """보수적 3열 STT 교정표를 보조 참고할 때 `gpt-6-luna` 1회 쓰기에 붙이는 시스템 지침."""
    return (
        "## 보수적 3열 STT 교정표 참고 지침\n"
        "- **원문이 유일한 최종 권위**입니다. 아래 교정표는 보조 참고 자료일 뿐이므로 맹신하지 말고 반드시 원문 문맥과 대조하십시오.\n"
        "- 원문에 없는 외부 지식(타 모델명·요금제·플랜명·브랜드 접두사·외부 수치 등)을 유입하지 마십시오.\n"
        "- 교정표의 `확정` 항목 중 실제 원문 오인식으로 확인된 것만 본문에 **괄호 병기 없이** 자연스럽게 반영하십시오.\n"
        '- 실제 본문 수정에 적용한 짝만 노트 맨 아래 `<!-- stt-normalizations: [{"raw":"원문 오인식","normalized":"고친 말"}] -->` 주석에 기록하십시오.\n'
        "- 교정표 적용을 이유로 원문의 독립 주제·사례·숫자·조건·예외를 생략하거나 축약하지 마십시오.\n"
        "- **문체(강의 중계 금지):** 사실·기능·방법·원리·기준·단계·비교 결과는 주어를 바로 세워 직접 서술합니다. "
        "「~라고 설명했다/소개했다/말했다」, 「시연에서는」, 「화자는/강사는/발표자는」을 습관적으로 붙이지 말고, "
        "개인 의견·예측·개인 경험·권고, 불확실/어림 수치·화자가 헷갈린다고 밝힌 값, 제3자 전언, 특정 질문자·사례 대상 조언처럼 구분이 꼭 필요한 자리에만 말한 사람을 밝힙니다."
    )
