"""옛 NoteFactory 클론의 설정·상태 파일을 영속 홈(`NOTEFACTORY_HOME`, 기본 `~/.notefactory`)으로 안전 복사한다.

설계 불변식:
- 기본 동작은 `--dry-run`(쓰기 0건)이다. `--execute`를 명시해야 실제 복사한다.
- 원본을 삭제하거나 이동하지 않는다(복사만 수행, 원자 쓰기).
- 대상 파일이 이미 존재하면 `--force` 없이는 덮어쓰지 않고 건너뛴다.
- OS 기본 위치(`%LOCALAPPDATA%/NoteFactory` 또는 `$XDG_STATE_HOME/notefactory`)에
  `quota_state.json`이나 `runs/`가 이미 있으면 중복 복사하지 않고 안내만 출력한다.
- API 키나 파일 본문을 절대 출력하지 않는다(경로·바이트 크기·SHA-256 일치 여부만 출력).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from note_run_record import _atomic_write_bytes, get_notefactory_home  # noqa: E402


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _default_legacy_candidates() -> list[Path]:
    home = Path.home()
    return [
        home / ".claude" / "skills" / "notefactory" / "repo",
        home / ".codex" / "skills" / "notefactory" / "repo",
        home / ".gemini" / "config" / "skills" / "notefactory" / "repo",
    ]


def _default_os_state_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "NoteFactory"
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "NoteFactory"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state) / "notefactory"
    return Path.home() / ".local" / "state" / "notefactory"


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(a.resolve(strict=False)))) == os.path.normcase(
        os.path.normpath(str(b.resolve(strict=False)))
    )


def _dir_has_files(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    for root, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(root) / d).is_symlink()]
        for name in filenames:
            entry = Path(root) / name
            if not entry.is_symlink() and entry.is_file():
                return True
    return False


def _check_source_entry_safety(candidate: Path, source: Path, source_root: Path) -> str | None:
    """`source` 내부 대상 파일과 중간 부모 디렉터리의 심볼릭 링크·경로 탈출을 차단한다."""
    try:
        rel_parts = candidate.relative_to(source).parts
    except ValueError:
        return "path_escape_blocked"
    cur = source
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return "symlink_blocked"
    resolved_candidate = candidate.resolve(strict=False)
    if not resolved_candidate.is_relative_to(source_root):
        return "path_escape_blocked"
    return None


def _plan_single_entry(
    kind: str,
    src: Path,
    dst: Path,
    source: Path,
    source_root: Path,
    *,
    default_skip_reason: str | None = None,
    default_note: str = "",
) -> dict[str, Any] | None:
    """단일 원본 항목의 심볼릭 링크·경로 탈출을 먼저 검사해 복사 계획 레코드를 만든다."""
    safety_reason = _check_source_entry_safety(src, source, source_root)
    if safety_reason is not None:
        note = (
            "원본 심볼릭 링크를 추적하지 않고 건너뜁니다."
            if safety_reason == "symlink_blocked"
            else "원본 경로가 --source 트리를 벗어나 건너뜁니다."
        )
        return {"kind": kind, "src": src, "dst": dst, "skip_reason": safety_reason, "note": note}
    if not src.is_file():
        return None
    item: dict[str, Any] = {"kind": kind, "src": src, "dst": dst, "note": default_note}
    if default_skip_reason:
        item["skip_reason"] = default_skip_reason
    return item


def _plan_items(source: Path, dest_home: Path, os_state_dir: Path) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    if not source.is_dir():
        return plan

    source_root = source.resolve(strict=False)
    default_quota = os_state_dir / "quota_state.json"
    default_runs = os_state_dir / "runs"

    env_item = _plan_single_entry(
        "env_local", source / ".env.local", dest_home / ".env.local", source, source_root
    )
    if env_item is not None:
        plan.append(env_item)

    quota_dst = dest_home / "quota_state.json"
    if default_quota.is_file() and not _same_path(quota_dst, default_quota):
        quota_item = _plan_single_entry(
            "quota_state",
            source / "quota_state.json",
            quota_dst,
            source,
            source_root,
            default_skip_reason="default_os_state_exists",
            default_note=(
                f"OS 기본 한도 파일이 이미 존재해 중복 복사를 건너뜁니다: {default_quota}. "
                f"별도 NOTEFACTORY_HOME(또는 --home)을 명시하면 런타임은 새 빈 {quota_dst}를 봅니다."
            ),
        )
    else:
        quota_item = _plan_single_entry(
            "quota_state", source / "quota_state.json", quota_dst, source, source_root
        )
    if quota_item is not None:
        plan.append(quota_item)

    recollect_item = _plan_single_entry(
        "recollect_jsonl", source / "recollect.jsonl", dest_home / "recollect.jsonl", source, source_root
    )
    if recollect_item is not None:
        plan.append(recollect_item)

    runs_src = source / "runs"
    runs_dst = dest_home / "runs"
    if runs_src.is_symlink():
        plan.append(
            {
                "kind": "run_record",
                "src": runs_src,
                "dst": runs_dst,
                "skip_reason": "symlink_blocked",
                "note": "runs 디렉터리가 심볼릭 링크이므로 추적하지 않고 건너뜁니다.",
            }
        )
    elif runs_src.is_dir():
        os_runs_exists = _dir_has_files(default_runs) and not _same_path(runs_dst, default_runs)
        for root, dirnames, filenames in os.walk(runs_src, followlinks=False):
            root_path = Path(root)
            safe_dirs: list[str] = []
            for dname in sorted(dirnames):
                dir_entry = root_path / dname
                if dir_entry.is_symlink():
                    rel_dir = dir_entry.relative_to(runs_src)
                    plan.append(
                        {
                            "kind": "run_record",
                            "src": dir_entry,
                            "dst": runs_dst / rel_dir,
                            "skip_reason": "symlink_blocked",
                            "note": "하위 runs 디렉터리가 심볼릭 링크이므로 추적하지 않고 건너뜁니다.",
                        }
                    )
                else:
                    safe_dirs.append(dname)
            dirnames[:] = safe_dirs

            for fname in sorted(filenames):
                file_path = root_path / fname
                rel = file_path.relative_to(runs_src)
                if os_runs_exists:
                    run_item = _plan_single_entry(
                        "run_record",
                        file_path,
                        runs_dst / rel,
                        source,
                        source_root,
                        default_skip_reason="default_os_runs_exists",
                        default_note=f"OS 기본 runs 디렉터리에 이미 기록이 있어 중복 복사를 건너뜁니다: {default_runs}",
                    )
                else:
                    run_item = _plan_single_entry(
                        "run_record",
                        file_path,
                        runs_dst / rel,
                        source,
                        source_root,
                    )
                if run_item is not None:
                    plan.append(run_item)

    return plan


def migrate_sources(
    sources: list[Path],
    *,
    dest_home: Path,
    execute: bool = False,
    force: bool = False,
    os_state_dir: Path | None = None,
    home_explicit: bool | None = None,
) -> dict[str, Any]:
    """옛 설치 클론에서 `dest_home`으로 설정·상태 파일을 계획 또는 안전 복사한다."""
    state_dir = os_state_dir if os_state_dir is not None else _default_os_state_dir()
    is_home_explicit = (
        bool(os.environ.get("NOTEFACTORY_HOME", "").strip())
        if home_explicit is None
        else bool(home_explicit)
    )
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_dests: set[str] = set()
    mismatch_count = 0

    default_quota = state_dir / "quota_state.json"
    dest_quota = dest_home / "quota_state.json"
    if is_home_explicit and default_quota.is_file() and not _same_path(dest_quota, default_quota):
        warnings.append(
            f"OS 기본 한도 파일({default_quota})이 이미 존재합니다. 별도 NOTEFACTORY_HOME(--home)을 "
            f"명시해 실행하면 런타임은 새 빈 {dest_quota}를 보게 됩니다."
        )

    for source in sources:
        for item in _plan_items(source, dest_home, state_dir):
            src: Path = item["src"]
            dst: Path = item["dst"]
            dst_key = os.path.normcase(os.path.normpath(str(dst.resolve(strict=False))))

            record: dict[str, Any] = {
                "kind": item["kind"],
                "source": str(src),
                "dest": str(dst),
                "bytes": None,
                "sha256": "",
                "sha256_match": None,
                "status": "",
                "note": item.get("note", ""),
            }

            if item.get("skip_reason"):
                record["status"] = f"skipped_{item['skip_reason']}"
            elif _same_path(src, dst):
                record["status"] = "skipped_same_path"
                record["sha256_match"] = True
            elif dst_key in seen_dests:
                record["status"] = "skipped_duplicate_source"
                record["note"] = "앞선 후보에서 이미 동일 대상 경로를 계획/처리했습니다."
            elif (dst.exists() or dst.is_symlink()) and not force:
                record["status"] = "skipped_exists"
                record["note"] = "대상 파일이 이미 존재합니다(덮어쓰려면 --force)."
            elif not execute:
                src_bytes = src.read_bytes()
                record["bytes"] = len(src_bytes)
                record["sha256"] = _sha256_bytes(src_bytes)
                record["status"] = "would_copy"
                seen_dests.add(dst_key)
            else:
                src_bytes = src.read_bytes()
                src_sha = _sha256_bytes(src_bytes)
                size = len(src_bytes)
                record["bytes"] = size
                record["sha256"] = src_sha
                _atomic_write_bytes(dst, src_bytes)
                written_bytes = dst.read_bytes()
                dst_sha = _sha256_bytes(written_bytes)
                matched = dst_sha == src_sha and len(written_bytes) == size
                record["sha256_match"] = matched
                if matched:
                    record["status"] = "copied"
                    seen_dests.add(dst_key)
                else:
                    record["status"] = "error_sha256_mismatch"
                    mismatch_count += 1

            entries.append(record)

    return {
        "mode": "execute" if execute else "dry_run",
        "dest_home": str(dest_home),
        "sources_checked": [str(s) for s in sources],
        "copied": sum(1 for e in entries if e["status"] == "copied"),
        "would_copy": sum(1 for e in entries if e["status"] == "would_copy"),
        "skipped": sum(1 for e in entries if e["status"].startswith("skipped_")),
        "errors": mismatch_count,
        "warnings": warnings,
        "entries": entries,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_to_home.py",
        description="옛 NoteFactory 클론의 .env.local 및 상태 파일을 영속 홈(NOTEFACTORY_HOME)으로 안전 복사합니다.",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="옛 NoteFactory 클론 경로(여러 번 지정 가능; 생략 시 기본 설치 후보 경로 탐색).",
    )
    parser.add_argument(
        "--home",
        default=None,
        help="대상 영속 홈 경로(미지정 시 NOTEFACTORY_HOME 또는 ~/.notefactory).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="복사 계획만 출력하고 아무 파일도 쓰지 않습니다(기본값).",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="실제로 복사합니다(원본 삭제·이동 없음, SHA-256 일치 검증).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="대상 파일이 이미 있을 때 덮어쓰기를 허용합니다(기본: 건너뜀).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="결과를 JSON 형식으로 출력합니다(비밀값 미포함).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.source:
        sources = [Path(raw).expanduser() for raw in args.source]
        missing_sources = [str(s) for s in sources if not s.exists() or not s.is_dir()]
        if missing_sources:
            msg = f"error: --source directory not found: {', '.join(missing_sources)}"
            if args.json:
                print(
                    json.dumps(
                        {
                            "mode": "execute" if args.execute else "dry_run",
                            "errors": len(missing_sources),
                            "missing_sources": missing_sources,
                            "error": msg,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(msg, file=sys.stderr)
            return 2
    else:
        sources = [cand for cand in _default_legacy_candidates() if cand.is_dir()]
    home_explicit = bool(args.home) or bool(os.environ.get("NOTEFACTORY_HOME", "").strip())
    dest_home = Path(args.home).expanduser() if args.home else get_notefactory_home()
    report = migrate_sources(
        sources,
        dest_home=dest_home,
        execute=bool(args.execute),
        force=bool(args.force),
        home_explicit=home_explicit,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"mode={report['mode']} dest_home={report['dest_home']}")
        for warn in report["warnings"]:
            print(f"warning: {warn}")
        if not report["entries"]:
            print("No legacy files found to migrate.")
        for entry in report["entries"]:
            sha_label = entry["sha256"][:12] if entry["sha256"] else "n/a"
            print(
                f"- [{entry['status']}] {entry['source']} -> {entry['dest']} "
                f"(bytes={entry['bytes']}, sha256={sha_label}, sha256_match={entry['sha256_match']})"
            )
            if entry["note"]:
                print(f"  note: {entry['note']}")
        print(
            f"summary: copied={report['copied']} would_copy={report['would_copy']} "
            f"skipped={report['skipped']} errors={report['errors']}"
        )
    return 1 if report["errors"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
