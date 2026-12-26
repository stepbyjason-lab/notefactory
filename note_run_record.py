"""NoteFactory 외부 실행·검증 기록(`notefactory-run-record/v1`) 공용 계층.

노트 `.md` 본문에는 마크다운 지식 내용만 남기고, 실행·검증·수집 상태·토큰·진단
메타데이터는 노트 밖 JSON 기록으로 관리한다.
- 볼트 밖 `--out` 경로: `<note_dir>/<note_stem>.run.json` 사이드카
- 볼트 안(`--vault`, 상위에 `.obsidian`이 있는 폴더, 기본 볼트 루트 하위):
  볼트 밖 사용자 상태 디렉터리(`%LOCALAPPDATA%/NoteFactory/runs/` 또는
  `NOTEFACTORY_RUNS_DIR`)의 `<safe_stem>--<norm_path_sha16>.run.json`
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

RUN_RECORD_SCHEMA = "notefactory-run-record/v1"
RUN_RECORD_SCHEMA_VERSION = 1
DEFAULT_VAULT_ROOT = Path("D:/SecondBrain")

_SAFE_STEM_RE = re.compile(r"[^\w.\-]+", re.UNICODE)
_LEGACY_LEADING_COMMENT_RE = re.compile(r"\A<!--\r?\n(.*?)\r?\n-->\r?\n?", re.DOTALL)


class RunRecordError(ValueError):
    """실행 기록 누락·손상·판본 불일치·경로/해시 불일치 예외."""


def get_runs_dir(runs_dir: Path | None = None) -> Path:
    """볼트 대상 노트의 외부 실행 기록 저장 폴더를 반환한다."""
    if runs_dir is not None:
        return Path(runs_dir)
    env_override = os.environ.get("NOTEFACTORY_RUNS_DIR", "").strip()
    if env_override:
        return Path(env_override)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "NoteFactory" / "runs"
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "NoteFactory" / "runs"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state) / "notefactory" / "runs"
    return Path.home() / ".local" / "state" / "notefactory" / "runs"


def normalize_note_path_key(note_path: Path) -> str:
    """경로 비교 및 파일명 해시 계산을 위한 정규화 문자열 키를 반환한다."""
    resolved = Path(note_path).resolve(strict=False)
    return os.path.normcase(os.path.normpath(str(resolved)))


def _configured_vault_root() -> Path:
    env_root = os.environ.get("NOTEFACTORY_VAULT_ROOT", "").strip()
    return Path(env_root) if env_root else DEFAULT_VAULT_ROOT


def is_vault_note_path(note_path: Path, *, explicit_vault: bool = False) -> bool:
    """대상 노트 경로가 볼트 내부인지 판정한다."""
    if explicit_vault:
        return True
    resolved = Path(note_path).resolve(strict=False)
    for parent in (resolved.parent, *resolved.parent.parents):
        try:
            if (parent / ".obsidian").exists():
                return True
        except OSError:
            continue
    vault_key = normalize_note_path_key(_configured_vault_root())
    note_key = normalize_note_path_key(resolved)
    if note_key == vault_key:
        return True
    prefix = vault_key.rstrip("\\/") + os.sep
    return note_key.startswith(prefix)


def _sanitize_filename_stem(stem: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("_", stem.strip()).strip("._-")
    if not cleaned:
        return "note"
    return cleaned[:64]


def resolve_run_record_path(
    note_path: Path,
    *,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
) -> Path:
    """노트 경로에 대응하는 `.run.json` 파일 경로를 반환한다."""
    p = Path(note_path)
    if not is_vault_note_path(p, explicit_vault=explicit_vault):
        return p.with_name(f"{p.stem}.run.json")
    base_dir = get_runs_dir(runs_dir)
    safe_stem = _sanitize_filename_stem(p.stem)
    digest16 = hashlib.sha256(normalize_note_path_key(p).encode("utf-8")).hexdigest()[:16]
    return base_dir / f"{safe_stem}--{digest16}.run.json"


def compute_bytes_sha256(data: bytes) -> str:
    """바이트열의 SHA-256 hex 다이제스트를 계산한다."""
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path) -> str:
    """파일 원본 바이트의 SHA-256 hex 다이제스트를 계산한다."""
    return compute_bytes_sha256(Path(path).read_bytes())


_OS_REPLACE_RETRY_DELAYS = (0.02, 0.04, 0.08, 0.16)
_RETRYABLE_WINERRORS = (None, 5, 32)
_WINERROR_NOT_SAME_DEVICE = 17


def _is_exdev_error(exc: OSError) -> bool:
    """교차 디바이스 이동 오류(`errno.EXDEV` 또는 Windows `WinError 17`) 여부를 판정한다."""
    return (
        getattr(exc, "errno", None) == errno.EXDEV
        or (os.name == "nt" and getattr(exc, "winerror", None) == _WINERROR_NOT_SAME_DEVICE)
    )


def _write_handle_verified(handle: Any, data: bytes, *, truncate: bool) -> None:
    """버퍼를 쓰고 선택적으로 꼬리를 절단한 뒤 `flush`·`fsync`까지 완료한다."""
    handle.write(data)
    if truncate:
        handle.truncate(len(data))
    handle.flush()
    os.fsync(handle.fileno())


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Windows 일시 잠금(`PermissionError`, winerror in (None, 5, 32))만 백오프 재시도한다."""
    for attempt in range(len(_OS_REPLACE_RETRY_DELAYS) + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _RETRYABLE_WINERRORS
                or attempt >= len(_OS_REPLACE_RETRY_DELAYS)
            ):
                raise
            time.sleep(_OS_REPLACE_RETRY_DELAYS[attempt])


def _unlink_best_effort(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _atomic_create_new_verified(path: Path, data: bytes) -> None:
    """기존 파일이 없을 때 `O_CREAT|O_EXCL`로 원자 생성·`fsync`·내용 검증한다."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "wb") as handle:
            _write_handle_verified(handle, data, truncate=False)
        if path.read_bytes() != data:
            raise OSError(f"원자 저장 검증 실패(내용 불일치): {path}")
    except BaseException:
        # os.open이 새 파일 생성에 성공한 뒤 실패한 경우에만 부분 파일을 정리한다.
        _unlink_best_effort(path)
        raise


def _restore_from_backup(path: Path, backup_path: Path, original_bytes: bytes) -> None:
    """백업 파일에서 대상 원본 바이트를 복원·검증하고 성공 시 백업 파일을 삭제한다."""
    try:
        _replace_with_retry(backup_path, path)
    except OSError:
        try:
            with path.open("r+b") as handle:
                handle.seek(0)
                _write_handle_verified(handle, original_bytes, truncate=True)
        except FileNotFoundError:
            with path.open("wb") as handle:
                _write_handle_verified(handle, original_bytes, truncate=False)
    if path.read_bytes() != original_bytes:
        raise OSError(f"백업 복원 검증 실패(내용 불일치): {path}")
    _unlink_best_effort(backup_path)


def _exdev_fallback_write_bytes(path: Path, tmp_path: Path, data: bytes) -> None:
    """`os.replace()`가 `EXDEV`/`WinError 17`로 실패할 때 무손상 폴백 저장을 수행한다.

    한계: 직접 덮어쓰기(`r+b`~`truncate`~`fsync`) 구간에서 강제 종료(`SIGKILL`/정전)되면
    대상이 반쪽 파일로 남을 수 있으나, 직전에 `fsync`·검증된 `.bak` 파일이 보존된다.
    """
    if not path.exists():
        try:
            _atomic_create_new_verified(path, data)
            return
        except FileExistsError:
            # 검사 직후 다른 프로세스·가상화 레이어에 생성됨 → 기존 파일 백업 폴백으로 전환한다.
            pass

    original_bytes = path.read_bytes()
    b_fd, backup_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".bak",
        dir=str(path.parent),
    )
    backup_path = Path(backup_name)
    try:
        with os.fdopen(b_fd, "wb") as handle:
            _write_handle_verified(handle, original_bytes, truncate=False)
        if backup_path.read_bytes() != original_bytes:
            raise OSError(f"백업 파일 검증 실패(내용 불일치): {backup_path}")
    except BaseException:
        _unlink_best_effort(backup_path)
        raise

    try:
        if original_bytes:
            # MSIX/AppContainer 가상화 레이어에서 동일 바이트 1바이트 터치로 CoW 승격을 유도한다.
            with path.open("r+b") as handle:
                handle.seek(0)
                handle.write(original_bytes[:1])
                handle.flush()
                os.fsync(handle.fileno())
            try:
                _replace_with_retry(tmp_path, path)
                _unlink_best_effort(backup_path)
                return
            except OSError as retry_exc:
                if not _is_exdev_error(retry_exc):
                    raise

        # 단순 open("wb") 선절단 대신 r+b 덮어쓰기 + truncate + fsync + 내용 검증을 수행한다.
        with path.open("r+b") as handle:
            handle.seek(0)
            _write_handle_verified(handle, data, truncate=True)
        if path.read_bytes() != data:
            raise OSError(f"원자 저장 검증 실패(내용 불일치): {path}")
    except BaseException as write_exc:
        needs_restore = True
        try:
            if path.read_bytes() == original_bytes:
                needs_restore = False
        except OSError:
            needs_restore = True
        if not needs_restore:
            _unlink_best_effort(backup_path)
            raise
        try:
            _restore_from_backup(path, backup_path, original_bytes)
        except BaseException as restore_exc:
            backup_note = (
                f"수동 복구 백업 보존: {backup_path}"
                if backup_path.exists()
                else "백업 파일이 이미 이동·삭제되어 남아 있지 않음"
            )
            raise OSError(
                f"원자 저장 실패 후 백업 복원도 실패했습니다({backup_note}): "
                f"write_error={write_exc!r}, restore_error={restore_exc!r}"
            ) from restore_exc
        raise
    _unlink_best_effort(backup_path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """임시 파일·`fsync`·`os.replace()`로 원자 저장하고 Windows 잠금 재시도·EXDEV 폴백을 제공한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            _write_handle_verified(handle, data, truncate=False)
        try:
            _replace_with_retry(tmp_path, path)
        except OSError as exc:
            if not _is_exdev_error(exc):
                raise
            _exdev_fallback_write_bytes(path, tmp_path, data)
    finally:
        _unlink_best_effort(tmp_path)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    serialized = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, serialized)


def write_run_record(
    note_path: Path,
    *,
    fields: Mapping[str, Any],
    diagnostics: Mapping[str, Any] | None = None,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
    origin_note_path: str | Path | None = None,
    origin_note_sha256: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """대응 노트의 바이트 해시와 결속된 외부 실행 기록을 원자적으로 기록한다."""
    target = Path(note_path)
    if not target.is_file():
        raise RunRecordError(f"missing note file for run record: {target}")
    note_sha256 = compute_file_sha256(target)
    vault_target = is_vault_note_path(target, explicit_vault=explicit_vault)
    record_path = resolve_run_record_path(
        target,
        explicit_vault=vault_target,
        runs_dir=runs_dir,
    )

    if vault_target and record_path.is_file():
        try:
            existing_raw = record_path.read_bytes()
            existing = json.loads(existing_raw.decode("utf-8"))
            old_sha = existing.get("note_sha256") if isinstance(existing, Mapping) else None
            if isinstance(old_sha, str) and old_sha and old_sha != note_sha256:
                history_dir = record_path.parent / "history"
                history_dir.mkdir(parents=True, exist_ok=True)
                archive_path = history_dir / f"{record_path.stem}--{old_sha[:12]}.run.json"
                if not archive_path.exists():
                    archive_path.write_bytes(existing_raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    resolved_str = str(target.resolve(strict=False))
    resolved_origin_path = (
        str(Path(origin_note_path).resolve(strict=False))
        if origin_note_path is not None
        else resolved_str
    )
    resolved_origin_sha = str(origin_note_sha256) if origin_note_sha256 is not None else note_sha256

    payload: dict[str, Any] = {
        "schema": RUN_RECORD_SCHEMA,
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "note_path": resolved_str,
        "note_sha256": note_sha256,
        "origin_note_path": resolved_origin_path,
        "origin_note_sha256": resolved_origin_sha,
        "fields": dict(fields),
        "diagnostics": dict(diagnostics or {}),
    }
    _atomic_write_json(record_path, payload)
    return record_path, payload


def write_failed_run_record(
    note_path: Path,
    *,
    fields: Mapping[str, Any],
    diagnostics: Mapping[str, Any] | None = None,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """정상 `.md` 노트를 저장하지 않고 중단한 실패 실행의 감사 기록을 `.run.json`에 원자 저장한다.

    입력 절단(`failed_input_truncated`) 등 잘린 결과를 노트로 남기면 안 되는 실패 경로 전용이며,
    기존 `write_run_record` / `validate_run_record_payload`의 정상 노트 해시 결속 계약에는
    영향을 주지 않는다.
    """
    target = Path(note_path)
    vault_target = is_vault_note_path(target, explicit_vault=explicit_vault)
    record_path = resolve_run_record_path(
        target,
        explicit_vault=vault_target,
        runs_dir=runs_dir,
    )
    resolved_str = str(target.resolve(strict=False))
    payload: dict[str, Any] = {
        "schema": RUN_RECORD_SCHEMA,
        "schema_version": RUN_RECORD_SCHEMA_VERSION,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "note_path": resolved_str,
        "note_sha256": None,
        "origin_note_path": resolved_str,
        "origin_note_sha256": None,
        "fields": dict(fields),
        "diagnostics": dict(diagnostics or {}),
    }
    _atomic_write_json(record_path, payload)
    return record_path, payload


def validate_run_record_payload(
    record: Any,
    *,
    expected_note_path: Path | None = None,
    expected_note_sha256: str | None = None,
) -> dict[str, Any]:
    """실행 기록 페이로드의 스키마·판본·대상 노트 경로·바이트 해시를 검증한다."""
    if not isinstance(record, Mapping):
        raise RunRecordError("corrupt run record: root payload must be a JSON object")
    schema = record.get("schema")
    version = record.get("schema_version")
    if schema != RUN_RECORD_SCHEMA or type(version) is not int or version != RUN_RECORD_SCHEMA_VERSION:
        raise RunRecordError(
            f"unsupported run record schema_version: schema={schema!r}, schema_version={version!r}"
        )
    rec_note_path = record.get("note_path")
    rec_note_sha = record.get("note_sha256")
    fields = record.get("fields")
    if not isinstance(rec_note_path, str) or not rec_note_path.strip():
        raise RunRecordError("corrupt run record: missing note_path")
    if not isinstance(rec_note_sha, str) or len(rec_note_sha) != 64:
        raise RunRecordError("corrupt run record: invalid note_sha256")
    if not isinstance(fields, Mapping):
        raise RunRecordError("corrupt run record: fields must be an object")

    if expected_note_path is not None:
        if normalize_note_path_key(Path(rec_note_path)) != normalize_note_path_key(expected_note_path):
            raise RunRecordError(
                f"mismatched note_path in run record: expected {expected_note_path}, got {rec_note_path}"
            )
    if expected_note_sha256 is not None:
        if rec_note_sha != expected_note_sha256:
            raise RunRecordError(
                f"mismatched note_sha256 in run record: expected {expected_note_sha256}, got {rec_note_sha}"
            )
    return dict(record)


def _locate_candidate_record_path(
    note_path: Path,
    *,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
    record_path: Path | None = None,
) -> Path:
    if record_path is not None:
        return Path(record_path)
    primary = resolve_run_record_path(note_path, explicit_vault=explicit_vault, runs_dir=runs_dir)
    if primary.is_file() or explicit_vault or is_vault_note_path(note_path):
        return primary
    external = resolve_run_record_path(note_path, explicit_vault=True, runs_dir=runs_dir)
    if external.is_file():
        return external
    return primary


def load_and_verify_run_record(
    note_path: Path,
    *,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
    record_path: Path | None = None,
) -> dict[str, Any]:
    """새 실행 산출물의 외부 기록을 엄격 검증해 반환한다(주석 폴백 금지)."""
    target = Path(note_path)
    if not target.is_file():
        raise RunRecordError(f"missing note file: {target}")
    candidate = _locate_candidate_record_path(
        target,
        explicit_vault=explicit_vault,
        runs_dir=runs_dir,
        record_path=record_path,
    )
    if not candidate.is_file():
        raise RunRecordError(f"missing run record for note: {candidate}")
    try:
        raw_text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RunRecordError(f"corrupt run record I/O error ({candidate}): {exc}") from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RunRecordError(f"corrupt JSON in run record ({candidate}): {exc}") from exc

    actual_sha = compute_file_sha256(target)
    return validate_run_record_payload(
        parsed,
        expected_note_path=target,
        expected_note_sha256=actual_sha,
    )


def find_verified_run_record_or_none(
    note_path: Path,
    *,
    explicit_vault: bool = False,
    runs_dir: Path | None = None,
) -> dict[str, Any] | None:
    """대응 `.run.json`이 존재하면 엄격 검증해 반환하고, 파일이 아예 없을 때만 None을 돌려준다."""
    target = Path(note_path)
    if not target.is_file():
        return None
    candidate = _locate_candidate_record_path(
        target,
        explicit_vault=explicit_vault,
        runs_dir=runs_dir,
    )
    if not candidate.is_file():
        return None
    return load_and_verify_run_record(
        target,
        explicit_vault=explicit_vault,
        runs_dir=runs_dir,
        record_path=candidate,
    )


def rebind_run_record(
    source_note_path: Path,
    target_note_path: Path,
    *,
    source_explicit_vault: bool = False,
    target_explicit_vault: bool = False,
    runs_dir: Path | None = None,
    verified_source_record: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """승격 또는 감싸기 후 최종 노트의 경로·해시로 실행 기록을 재결속한다."""
    if verified_source_record is not None:
        src_rec = validate_run_record_payload(verified_source_record)
    else:
        src_rec = load_and_verify_run_record(
            source_note_path,
            explicit_vault=source_explicit_vault,
            runs_dir=runs_dir,
        )
    origin_path = src_rec.get("origin_note_path") or src_rec["note_path"]
    origin_sha = src_rec.get("origin_note_sha256") or src_rec["note_sha256"]
    return write_run_record(
        target_note_path,
        fields=src_rec["fields"],
        diagnostics=src_rec.get("diagnostics") if isinstance(src_rec.get("diagnostics"), Mapping) else {},
        explicit_vault=target_explicit_vault,
        runs_dir=runs_dir,
        origin_note_path=origin_path,
        origin_note_sha256=origin_sha,
    )


def parse_legacy_html_header(note_text: str) -> dict[str, str]:
    """변경 이전 산출물 호환용: 노트 선두 HTML 주석 블록이 `key: value` 형식일 때만 파싱한다."""
    match = _LEGACY_LEADING_COMMENT_RE.match(note_text)
    if not match:
        return {}
    fields: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" not in line:
            return {}
        key, _, val = line.partition(":")
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            return {}
        fields[key] = val.strip()
    return fields
