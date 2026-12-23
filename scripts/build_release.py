#!/usr/bin/env python3
"""Whitelist-based safe release packager for Doubao2API.

Builds a clean release ZIP from an explicit source whitelist (and optionally a
clean ``camoufox/`` runtime directory). Before writing the archive—and again
on the written temporary archive before atomic promotion—every member path is
strictly asserted against forbidden sensitive/runtime patterns:
  - session.json, config.json
  - data/, logs/, browser_profile/, dist/, build/, scratch/, .venv/, venv/
  - *.bak*, *.sqlite*, .env*, *.corrupt*, *.cookie*, *.log*, *.tmp, *.orig, etc.

Any violation aborts immediately with a non-zero exit code.
"""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import os
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Iterable
import zipfile

# Explicit root-level source whitelist.
REQUIRED_ROOT_FILES: tuple[str, ...] = (
    "app_config.py",
    "doubao_gui.py",
    "doubao_server.py",
    "doubao_session.py",
    "doubao_worker.py",
    "telemetry.py",
    "start.cmd",
    "启动桌面版.vbs",
    "requirements.txt",
    "README.md",
    "pyproject.toml",
    ".gitignore",
)

OPTIONAL_ROOT_FILES: tuple[str, ...] = (
    "LICENSE",
    "LICENSE.md",
    "LICENSE.txt",
)

# Explicit whitelisted directories and their allowed file extensions (lowercase).
WHITELISTED_DIRS: dict[str, set[str]] = {
    "assets": {".ico", ".png", ".svg", ".webp"},
    "static": {".html", ".css", ".js", ".mjs", ".ico", ".png", ".svg", ".webp", ".woff", ".woff2"},
    "scripts": {".py", ".cmd", ".ps1", ".txt"},
    "tests": {".py"},
}

# Security blacklist enforced at EVERY depth of the final archive manifest.
FORBIDDEN_DIR_SEGMENTS: frozenset[str] = frozenset({
    "data",
    "logs",
    "browser_profile",
    "dist",
    "build",
    "scratch",
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".mcp-trash",
    "__pycache__",
    "startupcache",
    "cache2",
})

FORBIDDEN_DIR_GLOBS: tuple[str, ...] = (
    "backup_before_ui_*",
    "gmp-*",
)

FORBIDDEN_EXACT_FILENAMES: frozenset[str] = frozenset({
    "session.json",
    "config.json",
    "cookies.sqlite",
    "places.sqlite",
    "favicons.sqlite",
    "key4.db",
    "cert9.db",
    "logins.json",
    "logins.db",
    "parent.lock",
    "doubao2api.exe",
})

FORBIDDEN_FILE_GLOBS: tuple[str, ...] = (
    "*.bak",
    "*.bak*",
    "*.sqlite",
    "*.sqlite*",
    ".env",
    ".env*",
    "*.corrupt",
    "*.corrupt*",
    "*.cookie",
    "*.cookies",
    "*.log",
    "*.log.*",
    "*.tmp",
    "*.orig",
    "*.pyc",
    "*.pyo",
    "*.lnk",
    "*.zip",
)


class ReleaseSecurityError(RuntimeError):
    """Raised when a forbidden sensitive or runtime file is detected in a release manifest."""


def detect_version(repo_root: Path) -> str:
    """Read VERSION from app_config.py without importing runtime modules."""
    cfg_file = repo_root / "app_config.py"
    if cfg_file.is_file():
        text = cfg_file.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', text, flags=re.MULTILINE)
        if m:
            return m.group(1).strip()
    return "0.0.0"


def _normalize_arcname(arcname: str) -> str:
    return arcname.replace("\\", "/")


def find_security_violations(arcnames: Iterable[str]) -> list[str]:
    """Inspect archive member paths and return human-readable security violations."""
    violations: list[str] = []
    seen: set[str] = set()

    for raw in arcnames:
        norm = _normalize_arcname(raw)
        if not norm or norm.startswith("/") or norm.startswith("./"):
            violations.append(f"invalid archive path: {raw!r}")
            continue
        if re.match(r"^[a-zA-Z]:", norm):
            violations.append(f"absolute drive path forbidden: {raw!r}")
            continue

        key = norm.lower()
        if key in seen:
            violations.append(f"duplicate archive entry: {norm!r}")
            continue
        seen.add(key)

        parts = PurePosixPath(norm).parts
        if any(p in ("", ".", "..") for p in parts):
            violations.append(f"path traversal segment forbidden: {norm!r}")
            continue

        lower_parts = [p.lower() for p in parts]
        dir_parts = lower_parts[:-1]
        filename = lower_parts[-1]

        # Check every directory segment (plus full path if directory entry).
        segments_to_check = lower_parts if norm.endswith("/") else dir_parts
        matched_dir = False
        for seg in segments_to_check:
            if seg in FORBIDDEN_DIR_SEGMENTS:
                violations.append(f"forbidden directory '{seg}' in {norm!r}")
                matched_dir = True
                break
            if any(fnmatchcase(seg, pat) for pat in FORBIDDEN_DIR_GLOBS):
                violations.append(f"forbidden directory pattern in {norm!r}")
                matched_dir = True
                break
        if matched_dir or norm.endswith("/"):
            continue

        if filename in FORBIDDEN_EXACT_FILENAMES:
            violations.append(f"forbidden sensitive file '{filename}' in {norm!r}")
            continue

        for pat in FORBIDDEN_FILE_GLOBS:
            if fnmatchcase(filename, pat):
                violations.append(f"forbidden file pattern '{pat}' matched {norm!r}")
                break
        else:
            # Disallow stray .exe files outside the optional camoufox/ runtime subtree.
            if filename.endswith(".exe") and "camoufox" not in dir_parts:
                violations.append(f"unexpected executable outside camoufox/: {norm!r}")

    return violations


def assert_safe_manifest(arcnames: Iterable[str]) -> None:
    """Raise ReleaseSecurityError if ANY archive member violates security rules."""
    violations = find_security_violations(arcnames)
    if violations:
        details = "\n  - ".join(violations[:20])
        more = f"\n  ... and {len(violations) - 20} more" if len(violations) > 20 else ""
        raise ReleaseSecurityError(
            f"Release package security assertion FAILED ({len(violations)} violation(s)):\n  - {details}{more}"
        )


def _is_clean_camoufox_file(rel_parts: tuple[str, ...]) -> bool:
    """Return True if a file inside camoufox/ is a clean runtime asset, not profile/temp data."""
    lower_parts = [p.lower() for p in rel_parts]
    for seg in lower_parts[:-1]:
        if seg in FORBIDDEN_DIR_SEGMENTS or any(fnmatchcase(seg, pat) for pat in FORBIDDEN_DIR_GLOBS):
            return False
    fname = lower_parts[-1]
    if fname in FORBIDDEN_EXACT_FILENAMES:
        return False
    if any(fnmatchcase(fname, pat) for pat in FORBIDDEN_FILE_GLOBS):
        return False
    return True


def collect_release_entries(
    repo_root: Path,
    *,
    with_camoufox: bool = False,
    camoufox_dir: Path | None = None,
    prefix: str = "",
) -> list[tuple[Path, str]]:
    """Collect (source_path, archive_name) pairs strictly from explicit whitelists."""
    repo_root = repo_root.resolve()
    clean_prefix = prefix.strip().strip("/\\").replace("\\", "/")
    entries: list[tuple[Path, str]] = []

    def _arc(rel_posix: str) -> str:
        rel_posix = rel_posix.lstrip("/")
        return f"{clean_prefix}/{rel_posix}" if clean_prefix else rel_posix

    # 1. Required root source files
    missing_required = [name for name in REQUIRED_ROOT_FILES if not (repo_root / name).is_file()]
    if missing_required:
        raise FileNotFoundError(
            "Missing required release source files: " + ", ".join(missing_required)
        )
    for name in REQUIRED_ROOT_FILES:
        entries.append((repo_root / name, _arc(name)))

    # 2. Optional root files (e.g. LICENSE)
    for name in OPTIONAL_ROOT_FILES:
        p = repo_root / name
        if p.is_file():
            entries.append((p, _arc(name)))

    # 3. Whitelisted subdirectories with strict extension allowlists
    for dir_name, allowed_exts in WHITELISTED_DIRS.items():
        base_dir = repo_root / dir_name
        if not base_dir.is_dir():
            continue
        for root_str, dirnames, filenames in os.walk(base_dir):
            dirnames[:] = sorted(
                d for d in dirnames
                if d.lower() not in FORBIDDEN_DIR_SEGMENTS
                and not any(fnmatchcase(d.lower(), pat) for pat in FORBIDDEN_DIR_GLOBS)
            )
            cur_dir = Path(root_str)
            for fname in sorted(filenames):
                low = fname.lower()
                ext = Path(low).suffix
                if ext not in allowed_exts:
                    continue
                if low in FORBIDDEN_EXACT_FILENAMES or any(fnmatchcase(low, pat) for pat in FORBIDDEN_FILE_GLOBS):
                    continue
                src = cur_dir / fname
                if src.is_file():
                    rel = src.relative_to(repo_root).as_posix()
                    entries.append((src, _arc(rel)))

    # 4. Optional clean camoufox/ runtime bundle
    if with_camoufox:
        cf_dir = (camoufox_dir or (repo_root / "camoufox")).resolve()
        if not cf_dir.is_dir() or not (cf_dir / "camoufox.exe").is_file():
            raise FileNotFoundError(
                f"Clean camoufox runtime not found (expected camoufox.exe in {cf_dir})"
            )
        for root_str, dirnames, filenames in os.walk(cf_dir):
            dirnames[:] = sorted(
                d for d in dirnames
                if d.lower() not in FORBIDDEN_DIR_SEGMENTS
                and not any(fnmatchcase(d.lower(), pat) for pat in FORBIDDEN_DIR_GLOBS)
            )
            cur_dir = Path(root_str)
            for fname in sorted(filenames):
                src = cur_dir / fname
                if not src.is_file():
                    continue
                rel_parts = src.relative_to(cf_dir).parts
                if not _is_clean_camoufox_file(rel_parts):
                    continue
                rel_posix = PurePosixPath("camoufox", *rel_parts).as_posix()
                entries.append((src, _arc(rel_posix)))

    entries.sort(key=lambda pair: pair[1].lower())
    return entries


def build_release_zip(
    repo_root: Path,
    output_path: Path,
    *,
    with_camoufox: bool = False,
    camoufox_dir: Path | None = None,
    prefix: str = "",
    dry_run: bool = False,
) -> list[str]:
    """Validate manifest, write ZIP atomically, re-verify ZIP contents, and return member list."""
    entries = collect_release_entries(
        repo_root,
        with_camoufox=with_camoufox,
        camoufox_dir=camoufox_dir,
        prefix=prefix,
    )
    arcnames = [arc for _, arc in entries]

    # Strict pre-write assertion: abort before touching disk if any forbidden file is present.
    assert_safe_manifest(arcnames)

    if dry_run:
        return arcnames

    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f"{output_path.name}.{os.getpid()}.tmp")

    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for src, arc in entries:
                zf.write(src, arcname=arc)

        # Post-write verification against the actual ZIP central directory.
        with zipfile.ZipFile(tmp_path, mode="r") as zf:
            written_names = zf.namelist()
            assert_safe_manifest(written_names)
            if set(written_names) != set(arcnames):
                raise ReleaseSecurityError("Written ZIP manifest does not match expected whitelist.")

        os.replace(tmp_path, output_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return arcnames


def verify_existing_zip(zip_path: Path) -> list[str]:
    """Assert that an existing ZIP file contains no forbidden sensitive/runtime files."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"ZIP file not found: {zip_path}")
    with zipfile.ZipFile(zip_path, mode="r") as zf:
        names = zf.namelist()
    assert_safe_manifest(names)
    return names


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(
        description="Build a whitelist-only, privacy-checked Doubao2API release ZIP."
    )
    ap.add_argument(
        "--repo-root",
        type=Path,
        default=default_root,
        help="Repository root directory (default: parent of scripts/)",
    )
    ap.add_argument(
        "--version",
        default=None,
        help="Release version string (default: auto-detected from app_config.py)",
    )
    ap.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output ZIP path (default: dist/doubao2api-v<ver>-windows-{source|with-camoufox}.zip)",
    )
    ap.add_argument(
        "--with-camoufox",
        action="store_true",
        help="Also bundle a clean local camoufox/ browser runtime directory",
    )
    ap.add_argument(
        "--camoufox-dir",
        type=Path,
        default=None,
        help="Custom path to clean camoufox/ directory (used with --with-camoufox)",
    )
    ap.add_argument(
        "--prefix",
        default=None,
        help="Top-level directory prefix inside ZIP (default: doubao2api-v<ver>; pass '' for flat ZIP)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate whitelist and security assertions without writing the ZIP",
    )
    ap.add_argument(
        "--verify-zip",
        type=Path,
        default=None,
        help="Only run strict security assertions against an existing ZIP file",
    )
    args = ap.parse_args(argv)

    try:
        if args.verify_zip is not None:
            names = verify_existing_zip(args.verify_zip)
            print(f"[OK] Verified clean ZIP ({len(names)} entries): {args.verify_zip}")
            return 0

        repo_root = args.repo_root.resolve()
        version = (args.version or detect_version(repo_root)).lstrip("v")
        prefix = f"doubao2api-v{version}" if args.prefix is None else args.prefix
        suffix = "with-camoufox" if args.with_camoufox else "source"
        output_path = args.output or (
            repo_root / "dist" / f"doubao2api-v{version}-windows-{suffix}.zip"
        )

        members = build_release_zip(
            repo_root,
            output_path,
            with_camoufox=args.with_camoufox,
            camoufox_dir=args.camoufox_dir,
            prefix=prefix,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            print(f"[DRY-RUN OK] Security checks passed ({len(members)} whitelisted entries):")
            for name in members:
                print(f"  {name}")
        else:
            size_mb = output_path.stat().st_size / (1024 * 1024)
            print(
                f"[OK] Built clean release ZIP ({len(members)} entries, {size_mb:.2f} MB): {output_path}"
            )
        return 0
    except (ReleaseSecurityError, FileNotFoundError, ValueError, zipfile.BadZipFile) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
