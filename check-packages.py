#!/usr/bin/env python3
"""Check that all packages in config/package-lists exist in Debian APT repos."""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import lzma
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MIRROR = "http://deb.debian.org/debian"
DEFAULT_ARCH = "amd64"
DEFAULT_AREAS = ["main", "non-free-firmware"]
DEFAULT_DISTS = ["stable"]
ALL_DISTS = ["oldstable", "stable", "testing", "unstable"]

DIST_ALIASES = {
    "old-stable": "oldstable",
}

REPO_ROOT = Path(__file__).resolve().parent
PACKAGE_LISTS_DIR = REPO_ROOT / "config" / "package-lists"
BOOTSTRAP_CONF = REPO_ROOT / "config" / "bootstrap"


@dataclass(frozen=True)
class PackageRef:
    name: str
    file: Path
    line: int


def normalize_dist(dist: str) -> str:
    return DIST_ALIASES.get(dist, dist)


def read_bootstrap_defaults() -> tuple[str, str, list[str]]:
    """Read mirror, architecture, and archive areas from config/bootstrap if present."""
    mirror = DEFAULT_MIRROR
    arch = DEFAULT_ARCH
    areas = list(DEFAULT_AREAS)

    if not BOOTSTRAP_CONF.is_file():
        return mirror, arch, areas

    kv: dict[str, str] = {}
    for raw_line in BOOTSTRAP_CONF.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        kv[key.strip()] = val.strip().strip('"').strip("'")

    if kv.get("LB_MIRROR_CHROOT"):
        mirror = kv["LB_MIRROR_CHROOT"].rstrip("/")
    if kv.get("LB_ARCHITECTURE"):
        arch = kv["LB_ARCHITECTURE"]
    if kv.get("LB_ARCHIVE_AREAS"):
        parsed_areas = kv["LB_ARCHIVE_AREAS"].split()
        if parsed_areas:
            areas = parsed_areas

    return mirror, arch, areas


def collect_package_refs(package_lists_dir: Path) -> dict[str, list[PackageRef]]:
    """Parse all package list files under config/package-lists/."""
    if not package_lists_dir.is_dir():
        raise FileNotFoundError(f"Package lists directory not found: {package_lists_dir}")

    list_files = sorted(
        p for p in package_lists_dir.iterdir()
        if p.is_file() and ".list" in p.name
    )
    if not list_files:
        raise FileNotFoundError(f"No package list files found in: {package_lists_dir}")

    packages: dict[str, list[PackageRef]] = {}
    for path in list_files:
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            for token in line.split():
                if token.startswith("#"):
                    break
                packages.setdefault(token, []).append(
                    PackageRef(name=token, file=path, line=lineno)
                )
    return packages


def fetch_area_packages(mirror: str, dist: str, area: str, arch: str, timeout: int) -> tuple[set[str], set[str]]:
    """Fetch and stream-parse Package and Provides names for one (dist, area, arch)."""
    base_url = f"{mirror.rstrip('/')}/dists/{dist}/{area}/binary-{arch}"
    candidates = [
        ("xz", f"{base_url}/Packages.xz"),
        ("gz", f"{base_url}/Packages.gz"),
    ]

    last_err: Exception | None = None
    for fmt, url in candidates:
        req = urllib.request.Request(url, headers={"User-Agent": "debian-live-pkg-check/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return _stream_parse_packages(resp, fmt)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                last_err = exc
                continue
            raise RuntimeError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc

    raise RuntimeError(f"Could not find Packages.xz or Packages.gz at {base_url} ({last_err})")


def _stream_parse_packages(stream, fmt: str) -> tuple[set[str], set[str]]:
    """Decompress a Packages.{xz,gz} stream incrementally and extract Package/Provides."""
    real_pkgs: set[str] = set()
    virtual_pkgs: set[str] = set()

    if fmt == "xz":
        decomp = lzma.LZMADecompressor()
    else:
        decomp = gzip.zlib.decompressobj(16 + gzip.zlib.MAX_WBITS)

    buf = ""
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        buf += decomp.decompress(chunk).decode("utf-8", errors="replace")
        lines = buf.split("\n")
        buf = lines.pop()
        _process_lines(lines, real_pkgs, virtual_pkgs)

    if fmt == "gz":
        buf += decomp.flush().decode("utf-8", errors="replace")
    if buf:
        _process_lines(buf.split("\n"), real_pkgs, virtual_pkgs)

    return real_pkgs, virtual_pkgs


def _process_lines(lines: list[str], real_pkgs: set[str], virtual_pkgs: set[str]) -> None:
    for line in lines:
        if line.startswith("Package: "):
            real_pkgs.add(line[9:].strip())
        elif line.startswith("Provides: "):
            for item in line[10:].split(","):
                name = item.strip().split(" ", 1)[0].strip()
                if name:
                    virtual_pkgs.add(name)


def fetch_release_codename(mirror: str, dist: str, timeout: int) -> str | None:
    """Fetch Codename from dists/<dist>/Release if available."""
    url = f"{mirror.rstrip('/')}/dists/{dist}/Release"
    req = urllib.request.Request(url, headers={"User-Agent": "debian-live-pkg-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            head = resp.read(4096).decode("utf-8", errors="replace")
            match = re.search(r"^Codename:\s*(\S+)", head, re.MULTILINE)
            return match.group(1) if match else None
    except Exception:
        return None


def check_dist(
    dist: str,
    packages: dict[str, list[PackageRef]],
    mirror: str,
    arch: str,
    areas: list[str],
    timeout: int,
) -> tuple[bool, list[str]]:
    """Check all packages against one Debian release. Returns (ok, report_lines)."""
    codename = fetch_release_codename(mirror, dist, timeout)
    label = f"{dist} ({codename})" if codename and codename != dist else dist

    real_pkgs: set[str] = set()
    virtual_pkgs: set[str] = set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(areas)) as pool:
        futures = {
            pool.submit(fetch_area_packages, mirror, dist, area, arch, timeout): area
            for area in areas
        }
        for future in concurrent.futures.as_completed(futures):
            area_real, area_virtual = future.result()
            real_pkgs.update(area_real)
            virtual_pkgs.update(area_virtual)

    missing: list[str] = []
    virtual_only: list[str] = []
    for pkg in sorted(packages):
        if pkg in real_pkgs:
            continue
        if pkg in virtual_pkgs:
            virtual_only.append(pkg)
        else:
            missing.append(pkg)

    report = [
        f"=== {label} [{arch}] ({', '.join(areas)}) ===",
        f"Checked {len(packages)} unique packages against {len(real_pkgs)} packages in repo.",
    ]

    if virtual_only:
        report.append(f"Virtual packages (provided by another package): {', '.join(virtual_only)}")

    if missing:
        report.append(f"MISSING ({len(missing)}):")
        for pkg in missing:
            locs = ", ".join(
                f"{ref.file.relative_to(REPO_ROOT)}:{ref.line}" for ref in packages[pkg]
            )
            report.append(f"  - {pkg} ({locs})")
        return False, report

    report.append("OK: All packages found.")
    return True, report


def parse_args(argv: list[str]) -> argparse.Namespace:
    mirror, arch, areas = read_bootstrap_defaults()
    parser = argparse.ArgumentParser(
        description="Verify config/package-lists packages exist in Debian APT repositories."
    )
    parser.add_argument(
        "dists",
        nargs="*",
        help="Debian releases to check (e.g. oldstable, stable, testing, unstable, sid, bookworm, trixie). Defaults to stable.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Check all standard suites: oldstable, stable, testing, unstable.",
    )
    parser.add_argument(
        "--mirror",
        default=mirror,
        help=f"Debian mirror URL (default: {mirror})",
    )
    parser.add_argument(
        "--arch",
        default=arch,
        help=f"Target architecture (default: {arch})",
    )
    parser.add_argument(
        "--areas",
        nargs="+",
        default=areas,
        help=f"Archive areas to search (default: {' '.join(areas)})",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="HTTP request timeout in seconds (default: 30)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if args.all:
        dists = list(ALL_DISTS)
    elif args.dists:
        dists = [normalize_dist(d) for d in args.dists]
    else:
        dists = list(DEFAULT_DISTS)

    try:
        packages = collect_package_refs(PACKAGE_LISTS_DIR)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    all_ok = True
    for idx, dist in enumerate(dists):
        if idx > 0:
            print()
        try:
            ok, report = check_dist(
                dist=dist,
                packages=packages,
                mirror=args.mirror,
                arch=args.arch,
                areas=args.areas,
                timeout=args.timeout,
            )
            for line in report:
                print(line)
            if not ok:
                all_ok = False
        except RuntimeError as exc:
            print(f"=== {dist} ===", file=sys.stderr)
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
