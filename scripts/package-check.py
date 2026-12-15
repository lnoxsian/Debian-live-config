#!/usr/bin/env python3
"""Check Debian Live package lists against Debian APT repositories and export an Excel report."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import lzma
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
from xml.sax.saxutils import escape as xml_escape
import zipfile


DEFAULT_DISTS = ("oldstable", "stable", "testing", "unstable")
DEFAULT_AREAS = ("main", "non-free-firmware")
DEFAULT_ARCH = "amd64"
DEFAULT_MIRROR = "http://deb.debian.org/debian/"
DEFAULT_PACKAGE_LISTS_DIR = Path("config/package-lists")
DEFAULT_OUTPUT = Path("logs/package-check.xlsx")
DEFAULT_CACHE_DIR = Path("/tmp/debian-live-pkg-cache")

CELL_CHAR_LIMIT = 32000


@dataclass(frozen=True)
class PackageEntry:
    """Metadata for a binary package in a Debian Packages index."""

    name: str
    version: str
    depends: tuple[str, ...]
    provides: tuple[str, ...]


@dataclass
class RepoIndex:
    """In-memory index of packages and virtual provides for a Debian release."""

    dist: str
    packages: dict[str, PackageEntry]
    provides_map: dict[str, list[str]]

    def resolve_name(self, name: str) -> str | None:
        """Return concrete package name if present directly or via Provides."""
        if name in self.packages:
            return name
        providers = self.provides_map.get(name)
        if providers:
            for provider in providers:
                if provider in self.packages:
                    return provider
        return None


def parse_package_lists(package_lists_dir: Path) -> tuple[list[str], dict[str, list[str]]]:
    """Collect unique package names in order from *.list.chroot* files and their source files."""
    if not package_lists_dir.is_dir():
        raise FileNotFoundError(f"Package lists directory not found: {package_lists_dir}")

    list_files = sorted(package_lists_dir.glob("*.list.chroot*"))
    if not list_files:
        raise FileNotFoundError(f"No *.list.chroot* files found in {package_lists_dir}")

    pkg_sources: dict[str, list[str]] = {}
    packages: list[str] = []

    for list_file in list_files:
        for raw_line in list_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith("!"):
                continue
            for token in line.split():
                if token not in pkg_sources:
                    pkg_sources[token] = [list_file.name]
                    packages.append(token)
                elif list_file.name not in pkg_sources[token]:
                    pkg_sources[token].append(list_file.name)

    return packages, pkg_sources


def split_dep_clauses(raw_deps: str) -> tuple[str, ...]:
    """Split a Depends/Pre-Depends header into individual dependency clauses."""
    if not raw_deps:
        return ()
    return tuple(part.strip() for part in raw_deps.split(",") if part.strip())


def parse_provides(raw_provides: str) -> tuple[str, ...]:
    """Extract provided virtual package names without version constraints."""
    if not raw_provides:
        return ()
    names: list[str] = []
    for item in raw_provides.split(","):
        token = item.strip().split("(", 1)[0].strip()
        token = token.split(":", 1)[0].strip()
        if token:
            names.append(token)
    return tuple(names)


def parse_alternatives(clause: str) -> list[str]:
    """Return candidate package names from a dependency clause (handling 'a | b')."""
    candidates: list[str] = []
    for alt in clause.split("|"):
        name = alt.strip().split("(", 1)[0].strip()
        name = name.split(":", 1)[0].strip()
        if name:
            candidates.append(name)
    return candidates


def parse_packages_text(text: str, packages: dict[str, PackageEntry], provides_map: dict[str, list[str]]) -> None:
    """Parse deb822 Packages index content into packages and provides_map."""
    current: dict[str, str] = {}
    last_key: str | None = None

    def flush_stanza() -> None:
        nonlocal current, last_key
        name = current.get("Package")
        version = current.get("Version")
        if name and version:
            deps = split_dep_clauses(current.get("Pre-Depends", "")) + split_dep_clauses(
                current.get("Depends", "")
            )
            provides = parse_provides(current.get("Provides", ""))
            entry = PackageEntry(name=name, version=version, depends=deps, provides=provides)
            # Keep the entry if not yet seen; Debian suites normally have one version per arch.
            if name not in packages:
                packages[name] = entry
                for virt in provides:
                    provides_map.setdefault(virt, []).append(name)
        current = {}
        last_key = None

    for line in text.splitlines():
        if not line.strip():
            if current:
                flush_stanza()
            continue
        if line[0] in (" ", "\t"):
            if last_key is not None and last_key in current:
                current[last_key] = f"{current[last_key]} {line.strip()}"
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            last_key = key.strip()
            current[last_key] = val.strip()

    if current:
        flush_stanza()


def download_packages_index(
    mirror: str,
    dist: str,
    area: str,
    arch: str,
    cache_dir: Path | None,
    timeout: int = 30,
) -> str:
    """Fetch and decompress Packages.xz or Packages.gz for a dist/area/arch."""
    base_mirror = mirror.rstrip("/")
    errors: list[str] = []

    for ext, decompressor in ((".xz", lzma.decompress), (".gz", gzip.decompress), ("", None)):
        url = f"{base_mirror}/dists/{dist}/{area}/binary-{arch}/Packages{ext}"
        cache_file: Path | None = None
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
            cache_file = cache_dir / f"{dist}_{area}_{arch}_{key}.Packages{ext}"
            if cache_file.is_file():
                raw = cache_file.read_bytes()
                data = decompressor(raw) if decompressor else raw
                return data.decode("utf-8", errors="replace")

        req = urllib.request.Request(url, headers={"User-Agent": "debian-live-package-check/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if cache_file is not None:
                cache_file.write_bytes(raw)
            data = decompressor(raw) if decompressor else raw
            return data.decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{url}: {exc}")

    raise RuntimeError(f"Failed to fetch Packages index for {dist}/{area}/{arch}:\n  " + "\n  ".join(errors))


def load_repo_index(
    mirror: str,
    dist: str,
    areas: tuple[str, ...],
    arch: str,
    cache_dir: Path | None,
) -> RepoIndex:
    """Load combined Packages index across archive areas for a single Debian release."""
    packages: dict[str, PackageEntry] = {}
    provides_map: dict[str, list[str]] = {}

    for area in areas:
        text = download_packages_index(mirror, dist, area, arch, cache_dir)
        parse_packages_text(text, packages, provides_map)

    return RepoIndex(dist=dist, packages=packages, provides_map=provides_map)


def collect_package_and_depends(
    index: RepoIndex,
    root_pkgs: list[str],
) -> tuple[list[str], list[str], list[list[str]], int, int]:
    """Check root_pkgs in index and collect deduplicated dependencies and reverse usage.

    Returns (pkg_cells, unique_dep_cells, dist_sheet_rows, missing_pkg_count, missing_dep_count).
    """
    pkg_cells: list[str] = []
    missing_pkgs = 0
    dep_versions: dict[str, str] = {}
    dep_used_by: dict[str, set[str]] = {}
    missing_used_by: dict[str, set[str]] = {}

    for root_pkg in root_pkgs:
        resolved_root = index.resolve_name(root_pkg)
        if resolved_root is None:
            pkg_cells.append("MISSING")
            missing_pkgs += 1
            continue

        root_entry = index.packages[resolved_root]
        if resolved_root == root_pkg:
            pkg_cells.append(root_entry.version)
        else:
            pkg_cells.append(f"{root_entry.version} (via {resolved_root})")

        visited: set[str] = {resolved_root}
        queue: deque[str] = deque([resolved_root])

        while queue:
            curr_name = queue.popleft()
            curr_entry = index.packages[curr_name]
            for clause in curr_entry.depends:
                candidates = parse_alternatives(clause)
                if not candidates:
                    continue

                chosen_concrete: str | None = None
                for cand in candidates:
                    concrete = index.resolve_name(cand)
                    if concrete is not None:
                        chosen_concrete = concrete
                        break

                if chosen_concrete is None:
                    missing_key = " | ".join(candidates)
                    missing_used_by.setdefault(missing_key, set()).add(root_pkg)
                    continue

                if chosen_concrete not in dep_versions:
                    dep_versions[chosen_concrete] = index.packages[chosen_concrete].version
                dep_used_by.setdefault(chosen_concrete, set()).add(root_pkg)

                if chosen_concrete not in visited:
                    visited.add(chosen_concrete)
                    queue.append(chosen_concrete)

    unique_dep_cells: list[str] = []
    dist_sheet_rows: list[list[str]] = []

    for dep_name in sorted(dep_versions):
        ver = dep_versions[dep_name]
        used_by = ", ".join(sorted(dep_used_by[dep_name]))
        unique_dep_cells.append(f"{dep_name} ({ver})")
        dist_sheet_rows.append([dep_name, ver, used_by])

    for missing_key in sorted(missing_used_by):
        used_by = ", ".join(sorted(missing_used_by[missing_key]))
        unique_dep_cells.append(f"{missing_key} (MISSING)")
        dist_sheet_rows.append([missing_key, "MISSING", used_by])

    return pkg_cells, unique_dep_cells, dist_sheet_rows, missing_pkgs, len(missing_used_by)


def col_letter(col_idx: int) -> str:
    """Convert 1-based column index to Excel column letters (e.g. 1 -> A, 27 -> AA)."""
    letters: list[str] = []
    while col_idx > 0:
        col_idx, rem = divmod(col_idx - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def sanitize_xml_text(value: str) -> str:
    """Strip XML-illegal control characters before escaping."""
    cleaned = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", value)
    return xml_escape(cleaned)


def sanitize_sheet_name(name: str) -> str:
    """Sanitize and truncate an Excel worksheet name to 31 characters."""
    cleaned = re.sub(r"[:\\/?*\[\]]", "_", name).strip("'")
    return (cleaned or "Sheet")[:31]


def write_xlsx_builtin(
    output_path: Path,
    sheets: list[tuple[str, list[str], list[list[str]], list[int], bool]],
) -> None:
    """Write a styled multi-sheet .xlsx workbook using only Python standard library."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Style indices in styles.xml:
    # 0: default wrapped top-aligned
    # 1: header (bold white on dark slate)
    # 2: missing/error cell (dark red on light red)
    # 3: ok/bold first column cell
    def build_sheet_xml(
        sheet_headers: list[str],
        sheet_rows: list[list[str]],
        widths: list[int],
        freeze_top: bool,
        tab_selected: bool,
    ) -> str:
        all_rows = [sheet_headers] + sheet_rows
        max_col = col_letter(len(sheet_headers))
        max_row = len(all_rows)

        parts: list[str] = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
            f'<dimension ref="A1:{max_col}{max_row}"/>',
        ]
        selected_attr = ' tabSelected="1"' if tab_selected else ""
        if freeze_top:
            parts.append(
                f'<sheetViews><sheetView{selected_attr} workbookViewId="0">'
                '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                "</sheetView></sheetViews>"
            )
        else:
            parts.append(f'<sheetViews><sheetView{selected_attr} workbookViewId="0"/></sheetViews>')

        parts.append("<cols>")
        for idx, width in enumerate(widths, start=1):
            parts.append(f'<col min="{idx}" max="{idx}" width="{width}" customWidth="1"/>')
        parts.append("</cols>")

        parts.append("<sheetData>")
        for r_idx, row in enumerate(all_rows, start=1):
            row_attr = ' ht="24" customHeight="1"' if r_idx == 1 else ""
            parts.append(f'<row r="{r_idx}"{row_attr}>')
            for c_idx, val in enumerate(row, start=1):
                ref = f"{col_letter(c_idx)}{r_idx}"
                if r_idx == 1:
                    style_id = 1
                elif "MISSING" in val:
                    style_id = 2
                elif c_idx == 1:
                    style_id = 3
                else:
                    style_id = 0
                escaped = sanitize_xml_text(val)
                parts.append(
                    f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t xml:space="preserve">{escaped}</t></is></c>'
                )
            parts.append("</row>")
        parts.append("</sheetData>")
        if freeze_top:
            parts.append(f'<autoFilter ref="A1:{max_col}{max_row}"/>')
        parts.append("</worksheet>")
        return "".join(parts)

    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, len(sheets) + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{sheet_overrides}"
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    sheet_tags = "".join(
        f'<sheet name="{xml_escape(sanitize_sheet_name(name))}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _, _, _, _) in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheet_tags}</sheets>"
        "</workbook>"
    )

    sheet_rels = "".join(
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheets) + 1)
    )
    styles_rid = len(sheets) + 1
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{sheet_rels}"
        f'<Relationship Id="rId{styles_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="4">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FF9C0006"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="4">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFFFC7CE"/></patternFill></fill>'
        "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        '<border>'
        '<left style="thin"><color rgb="FFD9D9D9"/></left>'
        '<right style="thin"><color rgb="FFD9D9D9"/></right>'
        '<top style="thin"><color rgb="FFD9D9D9"/></top>'
        '<bottom style="thin"><color rgb="FFD9D9D9"/></bottom>'
        "</border>"
        "</borders>"
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" applyBorder="1" applyAlignment="1">'
        '<alignment vertical="top" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="left" vertical="center" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="2" fillId="3" borderId="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment vertical="top" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="3" fillId="0" borderId="1" applyFont="1" applyBorder="1" applyAlignment="1">'
        '<alignment vertical="top" wrapText="1"/></xf>'
        "</cellXfs>"
        "</styleSheet>"
    )

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        for idx, (_, sheet_headers, sheet_rows, widths, freeze_top) in enumerate(sheets, start=1):
            sheet_xml = build_sheet_xml(
                sheet_headers,
                sheet_rows,
                widths,
                freeze_top=freeze_top,
                tab_selected=(idx == 1),
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Check config/package-lists/*.list.chroot* against Debian APT repos and export an .xlsx report."
    )
    parser.add_argument(
        "--package-lists-dir",
        type=Path,
        default=DEFAULT_PACKAGE_LISTS_DIR,
        help=f"Directory containing *.list.chroot* files (default: {DEFAULT_PACKAGE_LISTS_DIR})",
    )
    parser.add_argument(
        "-m",
        "--mirror",
        default=DEFAULT_MIRROR,
        help=f"Debian archive mirror URL (default: {DEFAULT_MIRROR})",
    )
    parser.add_argument(
        "--dists",
        nargs="+",
        default=list(DEFAULT_DISTS),
        help=f"Debian releases to check (default: {' '.join(DEFAULT_DISTS)})",
    )
    parser.add_argument(
        "--areas",
        nargs="+",
        default=list(DEFAULT_AREAS),
        help=f"Archive areas to query (default: {' '.join(DEFAULT_AREAS)})",
    )
    parser.add_argument(
        "--arch",
        default=DEFAULT_ARCH,
        help=f"Target Debian architecture (default: {DEFAULT_ARCH})",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output Excel .xlsx file path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help=f"Cache directory for downloaded Packages indices (default: {DEFAULT_CACHE_DIR})",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable caching of downloaded Packages indices",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run repository checks and generate the Excel report."""
    args = parse_args(argv)
    cache_dir = None if args.no_cache else args.cache_dir

    packages, pkg_sources = parse_package_lists(args.package_lists_dir)
    print(f"Loaded {len(packages)} unique packages from {args.package_lists_dir}")

    indices: dict[str, RepoIndex] = {}
    for dist in args.dists:
        print(f"Fetching {dist} ({', '.join(args.areas)}, {args.arch}) from {args.mirror}...")
        indices[dist] = load_repo_index(
            mirror=args.mirror,
            dist=dist,
            areas=tuple(args.areas),
            arch=args.arch,
            cache_dir=cache_dir,
        )
        print(f"  Indexed {len(indices[dist].packages)} packages for {dist}")

    headers = ["packages", "source", *args.dists]

    pkg_cols: dict[str, list[str]] = {}
    dep_cols: dict[str, list[str]] = {}
    dist_sheet_rows: dict[str, list[list[str]]] = {}
    missing_pkg_counts: dict[str, int] = {}
    missing_dep_counts: dict[str, int] = {}

    for dist in args.dists:
        pkg_cells, dep_cells, per_dist_rows, missing_pkgs, missing_deps = collect_package_and_depends(
            indices[dist], packages
        )
        pkg_cols[dist] = pkg_cells
        dep_cols[dist] = dep_cells
        dist_sheet_rows[dist] = per_dist_rows
        missing_pkg_counts[dist] = missing_pkgs
        missing_dep_counts[dist] = missing_deps

    rows: list[list[str]] = []
    for i, pkg in enumerate(packages):
        source_label = ", ".join(pkg_sources[pkg])
        row = [pkg, source_label] + [pkg_cols[dist][i] for dist in args.dists]
        rows.append(row)

    summary_rows: list[list[str]] = [
        ["Generated At (UTC)", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")],
        ["Mirror", args.mirror],
        ["Architecture", args.arch],
        ["Archive Areas", ", ".join(args.areas)],
        ["Package Lists Directory", str(args.package_lists_dir)],
        ["Total Unique Packages", str(len(packages))],
    ]
    for dist in args.dists:
        summary_rows.append([f"{dist} - Missing Packages", str(missing_pkg_counts[dist])])
        summary_rows.append([f"{dist} - Unique Recursive Depends", str(len(dep_cols[dist]))])
        summary_rows.append([f"{dist} - Missing Recursive Depends", str(missing_dep_counts[dist])])

    pkg_widths = [28, 34] + [22] * len(args.dists)
    sheets: list[tuple[str, list[str], list[list[str]], list[int], bool]] = [
        ("Packages", headers, rows, pkg_widths, True),
    ]
    for dist in args.dists:
        sheets.append(
            (
                dist,
                ["depends", "version", "used-by-packages"],
                dist_sheet_rows[dist],
                [34, 24, 70],
                True,
            )
        )
    sheets.append(("Summary", ["Metric", "Value"], summary_rows, [28, 60], False))

    write_xlsx_builtin(args.output, sheets)
    print(f"Excel report written to {args.output}")
    for dist in args.dists:
        print(
            f"  {dist}: {len(packages) - missing_pkg_counts[dist]}/{len(packages)} found, "
            f"{missing_pkg_counts[dist]} missing packages, "
            f"{len(dep_cols[dist])} unique recursive depends ({missing_dep_counts[dist]} missing)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
