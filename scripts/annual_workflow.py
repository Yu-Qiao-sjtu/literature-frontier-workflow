#!/usr/bin/env python3
"""Portable annual-output and citation calculations derived from figure2b_citations.py.

The numerical routines preserve the source project's matching, yearly-window,
robust-z, change and descriptive-inflection rules.  This module performs no
plotting and has no import-time input/output side effects.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import statistics
import time
from typing import Any, Iterable

from literature_io import (
    Record,
    load_records,
    sha256,
    utc_now,
    write_csv,
    write_json,
)

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s,\];]+", re.I)
YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
METRICS = ("NP", "TLCS", "TGCS", "MeanTCperYear")

ANNUAL_FIELDS = (
    ["Year", "NP", "CitableYears", "TLCS", "TGCS", "MeanLCS", "MeanTC",
     "MeanLCSperYear", "MeanTCperYear"]
    + [f"{metric}_{suffix}" for metric in METRICS
       for suffix in ("robust_z", "delta", "pct_change", "surge_flag")]
)
EDGE_FIELDS = ["citing_UT", "cited_UT", "match_method", "cited_reference"]
RECORD_FIELDS = ["UT", "PY", "TI", "DI", "LCS", "GCS", "CitableYears",
                 "LCSperYear", "TCperYear"]
FLAG_FIELDS = ["Metric", "Year", "NP", "Value", "Previous_active_year",
               "Previous_value", "Change", "Percent_change", "Next_active_year",
               "Next_value", "Robust_z", "Flag", "Caution"]

METRIC_DEFINITIONS = {
    "Year": "WoS publication year (PY); missing/invalid years are not placed in a year row.",
    "NP": "Number of supplied records assigned to the publication-year cohort (documents).",
    "CitableYears": "analysis_year + 1 - PY, in years; null when this value is <= 0.",
    "LCS": "Number of distinct source records in the supplied corpus citing the target record; self-citations are excluded (citing documents).",
    "GCS": "WoS TC citation-count snapshot; a missing/empty TC is treated as 0 exactly as in the source algorithm (citations).",
    "TLCS": "Sum of LCS over records in the publication-year cohort, not citations received during that calendar year (within-corpus citing documents).",
    "TGCS": "Sum of TC/GCS over records in the publication-year cohort, not citations received during that calendar year (citations).",
    "MeanLCS": "Cohort TLCS / NP (within-corpus citing documents per document).",
    "MeanTC": "Cohort TGCS / NP (citations per document).",
    "MeanLCSperYear": "Cohort mean LCS divided by CitableYears; null for zero-NP or non-positive windows.",
    "MeanTCperYear": "Cohort mean TC divided by CitableYears; null for zero-NP or non-positive windows.",
    "LCSperYear": "Record LCS divided by analysis_year + 1 - PY when positive (within-corpus citing documents per year).",
    "TCperYear": "Record TC divided by analysis_year + 1 - PY when positive (citations per year).",
    "robust_z": "0.67448975 * (value - median) / median absolute deviation; null when MAD is zero.",
    "delta": "Current yearly value minus the immediately preceding continuous year, with a missing predecessor treated as zero as in the source.",
    "pct_change": "100 * delta / preceding continuous-year value; null when the predecessor is zero or missing.",
    "surge_flag": "Descriptive robust-z threshold flag for publication-active, computable years, not a statistical test.",
    "Inclusion_of_missing_TC": "Missing/empty TC contributes zero and is separately counted in limitations; it is not imputed from citations.",
}


def norm_doi(value: str) -> str | None:
    """Extract and normalize a DOI using the original Figure 2B expression."""
    match = DOI_RE.search(value or "")
    if not match:
        return None
    return match.group(0).strip().strip("[]().").lower()


def norm_text(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def first_author(record) -> str:
    au = (record.fields.get("AU") or [""])[0]
    return norm_text(au.split(",")[0])


def first_page(record) -> str:
    return norm_text(record.get("BP") or record.get("AR"))


def cr_biblio_keys(cr: str) -> tuple[tuple | None, tuple | None]:
    parts = [part.strip() for part in cr.split(",")]
    if len(parts) < 3:
        return None, None
    surname = norm_text(parts[0])
    year_match = YEAR_RE.search(cr)
    if not surname or not year_match:
        return None, None
    year = year_match.group(0)
    after_year = cr[year_match.end():].lstrip(" ,;")
    source = norm_text(after_year.split(",")[0])
    vol_match = re.search(r"(?:^|,)\s*V([^,]+)", cr, re.I)
    page_match = re.search(r"(?:^|,)\s*P([^,]+)", cr, re.I)
    volume = norm_text(vol_match.group(1)) if vol_match else ""
    page = norm_text(page_match.group(1)) if page_match else ""
    full = (surname, year, source, volume, page) if source and volume and page else None
    short = (surname, year, source, volume) if source and volume else None
    return full, short


def record_biblio_keys(record) -> tuple[tuple | None, tuple | None]:
    surname = first_author(record)
    year = record.get("PY")
    source = norm_text(record.get("J9") or record.get("SO"))
    volume = norm_text(record.get("VL"))
    page = first_page(record)
    full = (surname, year, source, volume, page) if surname and year and source and volume and page else None
    short = (surname, year, source, volume) if surname and year and source and volume else None
    return full, short


def unique_index(keys: list[tuple | None]) -> dict[tuple, str]:
    """Retain only bibliographic keys resolving to exactly one target UT."""
    grouped = defaultdict(set)
    for key, ut in keys:
        if key:
            grouped[key].add(ut)
    return {key: next(iter(uts)) for key, uts in grouped.items() if len(uts) == 1}


def reconstruct_local_citations(records):
    """Reconstruct deduplicated DOI > UT > unique-full > unique-short CR edges."""
    by_ut = {record.ut: record for record in records}
    doi_index = {}
    for record in records:
        doi = norm_doi(record.get("DI"))
        if doi:
            doi_index[doi] = record.ut
    full_keys, short_keys = [], []
    for record in records:
        full, short = record_biblio_keys(record)
        full_keys.append((full, record.ut))
        short_keys.append((short, record.ut))
    full_index = unique_index(full_keys)
    short_index = unique_index(short_keys)
    edges = []
    lcs = Counter()
    for citing in records:
        targets = {}
        for cr in citing.fields.get("CR", []):
            target = None
            method = ""
            doi = norm_doi(cr)
            if doi and doi in doi_index:
                target, method = doi_index[doi], "DOI"
            else:
                ut_match = re.search(r"WOS:\d+", cr, re.I)
                if ut_match and ut_match.group(0).upper() in by_ut:
                    target, method = ut_match.group(0).upper(), "UT"
                else:
                    full, short = cr_biblio_keys(cr)
                    if full and full in full_index:
                        target, method = full_index[full], "author-year-source-volume-page"
                    elif short and short in short_index:
                        target, method = short_index[short], "author-year-source-volume"
            if target and target != citing.ut:
                targets[target] = (method, cr)
        for target, (method, evidence) in targets.items():
            lcs[target] += 1
            edges.append({"citing_UT": citing.ut, "cited_UT": target,
                          "match_method": method, "cited_reference": evidence})
    return lcs, edges


def robust_z(values: list[float]) -> list[float | None]:
    if not values:
        return []
    median = statistics.median(values)
    mad = statistics.median(abs(value - median) for value in values)
    if mad == 0:
        return [None] * len(values)
    return [0.67448975 * (value - median) / mad for value in values]


def pct_change(current: float, previous: float) -> float | None:
    return (current - previous) / previous * 100 if previous > 0 else None


def _publication_year(record) -> int | None:
    raw = record.get("PY")
    if not raw or not raw.strip():
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _tc_value(record) -> int:
    # Deliberately identical to the source: only a missing/empty TC becomes 0.
    return int(record.get("TC") or 0)


def calculate(records, analysis_year: int, robust_threshold: float = 3.5):
    """Source Figure 2B annual calculation with explicit year and threshold.

    Records without a usable integer PY still participate in CR reconstruction,
    but are not silently assigned to a publication-year cohort.
    """
    lcs, edges = reconstruct_local_citations(records)
    known = [(record, _publication_year(record)) for record in records]
    known = [(record, year) for record, year in known if year is not None]
    if not known:
        return [], edges, lcs
    min_year = min(year for _, year in known)
    max_year = max(year for _, year in known)
    years = list(range(min_year, max_year + 1))
    grouped = {year: [] for year in years}
    for record, year in known:
        grouped[year].append(record)
    rows = []
    for year in years:
        group = grouped[year]
        np = len(group)
        tc_values = [_tc_value(record) for record in group]
        citable_years = analysis_year + 1 - year
        lcs_values = [lcs[record.ut] for record in group]
        mean_tc_exact = sum(tc_values) / np if np else None
        mean_lcs_exact = sum(lcs_values) / np if np else None
        mean_tc = round(mean_tc_exact, 2) if np else None
        mean_lcs = round(mean_lcs_exact, 2) if np else None
        rows.append({
            "Year": year, "NP": np,
            "CitableYears": citable_years if citable_years > 0 else None,
            "TLCS": sum(lcs_values), "TGCS": sum(tc_values),
            "MeanLCS": mean_lcs, "MeanTC": mean_tc,
            "MeanLCSperYear": round(mean_lcs_exact / citable_years, 2) if np and citable_years > 0 else None,
            "MeanTCperYear": round(mean_tc_exact / citable_years, 2) if np and citable_years > 0 else None,
        })
    for metric in METRICS:
        active = [row for row in rows if row["NP"] > 0 and row[metric] is not None]
        z_values = robust_z([float(row[metric]) for row in active])
        for row, z in zip(active, z_values):
            row[f"{metric}_robust_z"] = z
        for i, row in enumerate(rows):
            previous_value = rows[i - 1][metric] if i else 0
            previous = 0 if previous_value is None else previous_value
            row[f"{metric}_delta"] = row[metric] - previous if row[metric] is not None else None
            row[f"{metric}_pct_change"] = pct_change(row[metric], previous) if row[metric] is not None else None
            row[f"{metric}_surge_flag"] = bool(
                row["NP"] > 0
                and row.get(f"{metric}_robust_z") is not None
                and row[f"{metric}_robust_z"] >= robust_threshold
            )
    return rows, edges, lcs


def make_inflections(rows: list[dict], analysis_year: int,
                     min_articles_for_surge: int = 5,
                     quick_growth_threshold: float = 50.0,
                     complete_through_year: int | None = None) -> list[dict]:
    """Apply the original local-peak, rapid-growth and robust-high rules."""
    active = [row for row in rows if row["NP"] > 0]
    output = []
    for metric in METRICS:
        for i, row in enumerate(active):
            value = row[metric]
            previous = active[i - 1][metric] if i else None
            following = active[i + 1][metric] if i + 1 < len(active) else None
            change = value - previous if previous is not None and value is not None else None
            percent = change / previous * 100 if change is not None and previous else None
            local_peak = bool(
                previous is not None and following is not None and value is not None
                and value > previous and value > following
            )
            rapid = bool(
                percent is not None and percent >= quick_growth_threshold
                and (metric != "NP" or row["NP"] >= min_articles_for_surge)
            )
            high_outlier = row[f"{metric}_surge_flag"]
            if not (local_peak or rapid or high_outlier):
                continue
            labels = []
            if local_peak:
                labels.append("局部峰值")
            if rapid:
                labels.append(f"同比增幅≥{quick_growth_threshold:g}%")
            if high_outlier:
                labels.append("稳健高水平离群")
            late_warning = "近完整年或短引用窗口"
            if complete_through_year is not None and row["Year"] > complete_through_year:
                late_warning = "不完整年度或短引用窗口"
            caution = (
                "小样本引用率不稳定"
                if metric != "NP" and row["NP"] < min_articles_for_surge
                else (late_warning if row["Year"] >= analysis_year else "")
            )
            output.append({
                "Metric": metric, "Year": row["Year"], "NP": row["NP"], "Value": value,
                "Previous_active_year": active[i - 1]["Year"] if i else None,
                "Previous_value": previous, "Change": change, "Percent_change": percent,
                "Next_active_year": active[i + 1]["Year"] if i + 1 < len(active) else None,
                "Next_value": following, "Robust_z": row[f"{metric}_robust_z"],
                "Flag": "；".join(labels), "Caution": caution,
            })
    return output


def record_citation_rows(records, lcs: Counter, analysis_year: int) -> list[dict]:
    """Original record schema; unknown PY is retained explicitly with null rates."""
    rows = []
    for record in records:
        year = _publication_year(record)
        citable = analysis_year + 1 - year if year is not None else None
        tc = _tc_value(record)
        local = lcs[record.ut]
        rows.append({
            "UT": record.ut, "PY": year, "TI": record.get("TI"), "DI": record.get("DI"),
            "LCS": local, "GCS": tc,
            "CitableYears": citable if citable is not None and citable > 0 else None,
            "LCSperYear": round(local / citable, 4) if citable is not None and citable > 0 else None,
            "TCperYear": round(tc / citable, 4) if citable is not None and citable > 0 else None,
        })
    return sorted(rows, key=lambda row: (
        row["PY"] is None, row["PY"] if row["PY"] is not None else 0,
        -row["LCS"], -row["GCS"], row["UT"]
    ))


def _year_uncertainty(record) -> dict[str, Any]:
    raw = record.get("PY")
    return {
        "UT": record.ut,
        "record_index": record.index,
        "raw_PY": raw,
        "issue": "missing_PY" if not raw or not raw.strip() else "invalid_PY",
        "handling": "retained for record/edge output; excluded from known-year cohorts and annual rows",
    }


def analyse_annual(
    records: list[Record],
    *,
    analysis_year: int,
    min_articles_for_surge: int = 5,
    quick_growth_threshold: float = 50.0,
    robust_threshold: float = 3.5,
    complete_through_year: int | None = None,
    future_issue_years: Iterable[int] = (),
) -> dict[str, Any]:
    """Compute annual, edge, record and descriptive-flag tables without IO.

    ``analysis_year`` is deliberately required.  ``complete_through_year`` and
    ``future_issue_years`` are declarations about the export, not inferred from
    the data.  All three are copied to diagnostics and warnings for review.
    """
    analysis_year = int(analysis_year)
    if min_articles_for_surge < 1:
        raise ValueError("min_articles_for_surge must be >= 1")
    if quick_growth_threshold < 0:
        raise ValueError("quick_growth_threshold must be >= 0")
    complete_through_year = int(complete_through_year) if complete_through_year is not None else None
    future_issue_years = sorted({int(year) for year in future_issue_years})

    rows, edges, lcs = calculate(records, analysis_year, robust_threshold)
    record_rows = record_citation_rows(records, lcs, analysis_year)
    flags = make_inflections(
        rows, analysis_year, min_articles_for_surge, quick_growth_threshold, complete_through_year
    )
    valid_years = [_publication_year(record) for record in records]
    known_years = sorted({year for year in valid_years if year is not None})
    uncertain = [_year_uncertainty(record) for record, year in zip(records, valid_years) if year is None]
    no_cr = [record.ut for record in records if not record.fields.get("CR", [])]
    no_tc = [record.ut for record in records if not record.get("TC")]
    no_doi = [record.ut for record in records if not norm_doi(record.get("DI"))]

    warnings = [
        "analysis_year is a manually supplied value; verify it against the WoS export date and citation-window protocol.",
    ]
    if complete_through_year is None:
        warnings.append("No complete_through_year was declared; annual completeness must be assessed externally.")
    else:
        warnings.append(
            f"complete_through_year={complete_through_year} is a manual completeness declaration, not inferred from the records."
        )
        later = sorted(year for year in known_years if year > complete_through_year)
        if later:
            warnings.append(
                "Known publication years after the declared complete cutoff are present: "
                + ", ".join(map(str, later))
                + "; interpret their windows cautiously."
            )
    if future_issue_years:
        warnings.append(
            "Manually declared future issue/volume years: "
            + ", ".join(map(str, future_issue_years))
            + "; these are not evidence of a completed annual trend."
        )
    if uncertain:
        warnings.append(
            f"{len(uncertain)} records have missing/invalid PY and are excluded from annual cohort assignment."
        )
    if no_cr:
        warnings.append(
            f"{len(no_cr)} records have no CR entries; their outgoing local-citation evidence is unavailable."
        )
    if no_tc:
        warnings.append(
            f"{len(no_tc)} records have missing/empty TC; TC=0 is used only to preserve the source calculation and may understate GCS."
        )
    warnings.append(
        "Local citations are reconstructed only from available CR evidence and resolvable corpus targets; they are not a complete citation history."
    )

    diagnostics = {
        "records": len(records),
        "known_years": known_years,
        "annual_years": [row["Year"] for row in rows],
        "known_year_record_count": sum(year is not None for year in valid_years),
        "records_with_missing_or_invalid_year": uncertain,
        "records_without_CR_count": len(no_cr),
        "records_without_CR_UT": no_cr,
        "records_with_missing_TC_count": len(no_tc),
        "records_with_missing_TC_UT": no_tc,
        "records_without_resolvable_DOI_count": len(no_doi),
        "records_without_resolvable_DOI_UT": no_doi,
        "local_citation_links": len(edges),
        "TLCS_all_records": sum(lcs.values()),
        "TGCS_all_records": sum(_tc_value(record) for record in records),
        "match_methods": dict(Counter(edge["match_method"] for edge in edges)),
        "configuration": {
            "analysis_year": analysis_year,
            "min_articles_for_surge": min_articles_for_surge,
            "quick_growth_threshold_percent": quick_growth_threshold,
            "robust_threshold": robust_threshold,
            "complete_through_year": complete_through_year,
            "future_issue_years": future_issue_years,
            "year_configuration_source": "manual CLI/function arguments",
        },
        "warnings": warnings,
        "metric_definitions": METRIC_DEFINITIONS,
    }
    return {
        "annual_metrics": rows,
        "local_citation_edges": edges,
        "record_metrics": record_rows,
        "descriptive_flags": flags,
        "diagnostics": diagnostics,
    }


def _make_output_directory(path: Path) -> None:
    if path.exists():
        raise FileExistsError(f"Output path already exists; refusing to overwrite: {path}")
    path.mkdir(parents=True, exist_ok=False)


def _report_path(output: Path, requested: str | None) -> Path | None:
    if requested is None:
        return None
    candidate = Path(requested)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("--report-json must be a filename or relative path inside the new output directory")
    return output / candidate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", dest="inputs", type=Path, nargs="+", required=True,
                        help="WoS .txt, structured CSV/TSV/JSON/JSONL, or canonical_corpus.jsonl input(s)")
    parser.add_argument("--output", type=Path, required=True,
                        help="New output directory; an existing path is rejected")
    parser.add_argument("--analysis-year", type=int, required=True,
                        help="Manual analysis year A; citable window is A+1-PY")
    parser.add_argument("--min-articles-for-surge", type=int, default=5)
    parser.add_argument("--quick-growth-threshold", type=float, default=50.0,
                        help="Percent growth threshold; default 50")
    parser.add_argument("--robust-threshold", type=float, default=3.5,
                        help="Robust-z threshold; default 3.5")
    parser.add_argument("--complete-through-year", type=int, default=None,
                        help="Optional manually audited last complete calendar year")
    parser.add_argument("--future-issue-year", dest="future_issue_years", type=int,
                        action="append", default=[],
                        help="Manually declared future issue/volume year; repeatable")
    parser.add_argument("--report-json", nargs="?", const="report.json", default=None,
                        metavar="RELATIVE_PATH",
                        help="Optionally write tables/diagnostics as local JSON inside OUT (default filename report.json)")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.output.exists():
        raise FileExistsError(f"Output path already exists; refusing to overwrite: {args.output}")
    started = time.perf_counter()
    inputs = [path.expanduser().resolve() for path in args.inputs]
    records = load_records(inputs)
    input_manifest = [
        {"path": str(path), "sha256": sha256(path), "bytes": path.stat().st_size}
        for path in inputs
    ]
    result = analyse_annual(
        records,
        analysis_year=args.analysis_year,
        min_articles_for_surge=args.min_articles_for_surge,
        quick_growth_threshold=args.quick_growth_threshold,
        robust_threshold=args.robust_threshold,
        complete_through_year=args.complete_through_year,
        future_issue_years=args.future_issue_years,
    )
    report_path = _report_path(args.output, args.report_json)
    _make_output_directory(args.output)
    write_csv(args.output / "annual_metrics.csv", result["annual_metrics"], ANNUAL_FIELDS)
    write_csv(args.output / "local_citation_edges.csv", result["local_citation_edges"], EDGE_FIELDS)
    write_csv(args.output / "record_metrics.csv", result["record_metrics"], RECORD_FIELDS)
    write_csv(args.output / "descriptive_flags.csv", result["descriptive_flags"], FLAG_FIELDS)
    if report_path is not None:
        write_json(report_path, {
            "annual_metrics": result["annual_metrics"],
            "descriptive_flags": result["descriptive_flags"],
            "diagnostics": result["diagnostics"],
        })
    manifest = {
        "workflow": "annual_citations",
        "created_at_utc": utc_now(),
        "elapsed_seconds_measured": time.perf_counter() - started,
        "inputs": input_manifest,
        "input_row_count": len(records),
        "outputs": {
            "annual_metrics.csv": len(result["annual_metrics"]),
            "local_citation_edges.csv": len(result["local_citation_edges"]),
            "record_metrics.csv": len(result["record_metrics"]),
            "descriptive_flags.csv": len(result["descriptive_flags"]),
            **({"report_json": str(report_path.relative_to(args.output))} if report_path else {}),
        },
        **result["diagnostics"],
    }
    write_json(args.output / "manifest.json", manifest)
    print(json.dumps({
        "output": str(args.output), "records": len(records),
        "annual_rows": len(result["annual_metrics"]),
        "local_citation_edges": len(result["local_citation_edges"]),
        "elapsed_seconds_measured": manifest["elapsed_seconds_measured"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
