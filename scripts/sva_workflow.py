#!/usr/bin/env python3
"""Reusable structural-variation analysis with explicit baseline, graph and scoring protocols.

This is an independently scripted SVA implementation, not a native CiteSpace SVA
export or a claim of native CiteSpace equivalence. Importing this module performs
no data analysis and writes no files. All input/output is confined to ``main``.

Optional Sigma processing uses only supplied native Burst/Centrality columns. It
never generates burst strengths and its outputs are separate from SVA evidence.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import math
from pathlib import Path
import platform
import re
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

import networkx as nx
import numpy as np

from literature_io import (
    Record,
    load_records,
    read_csv_rows,
    sha256,
    utc_now,
    write_csv,
    write_json,
)


METHOD_SOURCE_SHA256 = "84e98a637245c56df4014762b6e9d61dded3436750c63dfbcf1cd4f295c560ee"

# Numeric defaults are copied from structural_variation_mining.py. Explicit
# overrides retain the same definitions; no approximation or sampling option is
# provided. Recent burst years are fixed configuration, never inferred from time.
DEFAULT_CONFIG: dict[str, Any] = {
    "baseline_window_years": 5,
    "baseline_top_documents_per_year": 100,
    "min_baseline_documents": 20,
    "min_baseline_nodes": 20,
    "min_baseline_edges": 20,
    "min_baseline_communities": 2,
    "louvain_seed": 42,
    "modularity_zero_tolerance": 1e-12,
    "centrality_floor": 1e-6,
    "ckl_zero_tolerance": 1e-12,
    "top_n": 10,
    "workers": 1,
    "burst_recent_years": None,
}

METHOD_CONSTANTS: dict[str, Any] = {
    "baseline_interval": "[Y-baseline_window_years, Y-1]",
    "baseline_selection": "per baseline year, descending frequency then reference_key, up to configured limit",
    "target_references": "sorted(set(nonempty normalized reference keys))",
    "reference_identity": "DOI when present, otherwise normalized full reference text",
    "edge_weight": "integer co-citation count, incremented by one",
    "louvain_weight": "weight",
    "modularity_weight": None,
    "betweenness_weight": None,
    "betweenness_normalized": False,
    "betweenness_k": None,
    "betweenness_endpoints": False,
    "harmonic_requirement": "MCR, CL and CKL all finite and strictly positive; positive denominator",
    "nan_policy": "unscored and insufficient-baseline values remain NaN",
    "native_citespace_sva_equivalence_claimed": False,
}

SVA_FIELDS = [
    "UT",
    "PY",
    "Title",
    "DOI",
    "References_total",
    "Status",
    "SVA_score_status",
    "Baseline_documents",
    "Baseline_nodes",
    "Baseline_edges",
    "Baseline_clusters",
    "References_in_baseline",
    "Novel_links",
    "Novel_between_cluster_links",
    "Novel_within_cluster_links",
    "Boundary_spanning_references",
    "MCR",
    "CL",
    "CKL",
    "Harmonic",
    "Exclusion_reason",
]
TOP_FIELDS = SVA_FIELDS + ["Rank"]


def doi_of(ref: str) -> str:
    match = re.search(r"\bDOI\s+(.+)$", ref, re.I)
    if not match:
        return ""
    value = match.group(1).strip().strip("[]")
    value = value.split(",")[0].strip().lower()
    return value.rstrip(".")


def reference_key(ref: str) -> str:
    doi = doi_of(ref)
    if doi:
        return "doi:" + doi
    value = re.sub(r"\bDOI\s+.*$", "", ref, flags=re.I).lower()
    value = re.sub(r"[^a-z0-9]+", "", value)
    return "text:" + value


def reference_label(ref: str) -> str:
    clean = re.sub(r",?\s*DOI\s+.*$", "", ref, flags=re.I).strip()
    parts = [p.strip() for p in clean.split(",")]
    author = parts[0] if parts else clean
    year = parts[1] if len(parts) > 1 else ""
    source = parts[2] if len(parts) > 2 else ""
    return f"{author} ({year}), {source}".strip()


def resolve_config(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate explicit same-definition overrides without mutating the input."""
    supplied = dict(config or {})
    unknown = sorted(set(supplied) - set(DEFAULT_CONFIG))
    if unknown:
        raise ValueError(f"Unknown SVA configuration keys: {unknown}")
    resolved = dict(DEFAULT_CONFIG)
    resolved["burst_recent_years"] = None
    resolved.update(supplied)

    positive_integers = (
        "baseline_window_years",
        "baseline_top_documents_per_year",
        "min_baseline_documents",
        "min_baseline_nodes",
        "min_baseline_edges",
        "min_baseline_communities",
        "top_n",
        "workers",
    )
    for key in positive_integers:
        value = resolved[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{key} must be a positive integer, got {value!r}")
    seed = resolved["louvain_seed"]
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"louvain_seed must be an integer, got {seed!r}")

    for key in ("modularity_zero_tolerance", "centrality_floor", "ckl_zero_tolerance"):
        value = resolved[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be numeric, got {value!r}")
        if not math.isfinite(float(value)) or float(value) < 0:
            raise ValueError(f"{key} must be finite and non-negative")
        resolved[key] = float(value)
    if resolved["centrality_floor"] <= 0:
        raise ValueError("centrality_floor must be strictly positive")

    years = resolved["burst_recent_years"]
    if years is None:
        resolved["burst_recent_years"] = []
        return resolved
    if not isinstance(years, (list, tuple)) or not years:
        raise ValueError("burst_recent_years must be a nonempty explicit list when native Burst is analyzed")
    if any(isinstance(year, bool) or not isinstance(year, int) for year in years):
        raise ValueError("burst_recent_years must contain only integers")
    if len(set(years)) != len(years):
        raise ValueError("burst_recent_years must not contain duplicates")
    resolved["burst_recent_years"] = list(years)
    return resolved


def build_reference_index(records: Iterable[Record]) -> dict[str, Any]:
    """Build the source-compatible reference index while preserving record order."""
    ref_variants: defaultdict[str, Counter[str]] = defaultdict(Counter)
    ref_doi: dict[str, str] = {}
    record_refs: dict[str, list[str]] = {}
    yearly_records: defaultdict[int, list[Record]] = defaultdict(list)
    local_citations: Counter[str] = Counter()
    annual_citations: defaultdict[str, Counter[int]] = defaultdict(Counter)
    seen_uts: set[str] = set()

    materialized = list(records)
    if not materialized:
        raise ValueError("No usable records supplied")
    for record in materialized:
        if record.ut in seen_uts:
            raise ValueError(f"Duplicate primary record ID is not analyzable: {record.ut!r}")
        seen_uts.add(record.ut)
        year = int(record.get("PY"))
        yearly_records[year].append(record)
        refs = []
        for raw in record.fields.get("CR", []):
            ref = raw.strip()
            if not ref:
                continue
            key = reference_key(ref)
            refs.append(key)
            ref_variants[key][ref] += 1
            if doi_of(ref):
                ref_doi[key] = doi_of(ref)
            local_citations[key] += 1
            annual_citations[key][year] += 1
        record_refs[record.ut] = sorted(set(refs))
    return {
        "ref_variants": ref_variants,
        "ref_doi": ref_doi,
        "record_refs": record_refs,
        "yearly_records": yearly_records,
        "local_citations": local_citations,
        "annual_citations": annual_citations,
    }


def _build_baseline(
    year: int,
    baseline_groups: Mapping[int, list[Record]],
    record_refs: Mapping[str, list[str]],
    config: Mapping[str, Any],
) -> dict[str, Any] | None:
    baseline_years = list(range(year - config["baseline_window_years"], year))
    baseline_documents = sum(len(baseline_groups.get(y, [])) for y in baseline_years)
    if baseline_documents < config["min_baseline_documents"]:
        return None

    selected = set()
    for baseline_year in baseline_years:
        counts = Counter(
            ref
            for rec in baseline_groups.get(baseline_year, [])
            for ref in record_refs[rec.ut]
        )
        selected.update(
            ref
            for ref, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[
                : config["baseline_top_documents_per_year"]
            ]
        )

    graph = nx.Graph()
    for baseline_year in baseline_years:
        for rec in baseline_groups.get(baseline_year, []):
            refs = [ref for ref in record_refs[rec.ut] if ref in selected]
            for i, left in enumerate(refs):
                for right in refs[i + 1 :]:
                    if graph.has_edge(left, right):
                        graph[left][right]["weight"] += 1
                    else:
                        graph.add_edge(left, right, weight=1)
    graph.remove_nodes_from(list(nx.isolates(graph)))
    if (
        graph.number_of_nodes() < config["min_baseline_nodes"]
        or graph.number_of_edges() < config["min_baseline_edges"]
    ):
        return None

    communities = list(
        nx.community.louvain_communities(graph, weight="weight", seed=config["louvain_seed"])
    )
    if len(communities) < config["min_baseline_communities"]:
        return None
    community_of = {
        node: index for index, community in enumerate(communities) for node in community
    }
    modularity = nx.community.modularity(graph, communities, weight=None)
    linkage = sum(
        data["weight"]
        for a, b, data in graph.edges(data=True)
        if community_of[a] != community_of[b]
    ) / len(communities)
    centrality = nx.betweenness_centrality(graph, normalized=False, weight=None)
    return {
        "graph": graph,
        "communities": communities,
        "community_of": community_of,
        "modularity": modularity,
        "linkage": linkage,
        "centrality": centrality,
        "documents": baseline_documents,
    }


def _score_year(
    year: int,
    positioned_records: list[tuple[int, Record]],
    record_refs: Mapping[str, list[str]],
    baseline: dict[str, Any] | None,
    config: Mapping[str, Any],
) -> list[tuple[int, dict[str, Any]]]:
    results: list[tuple[int, dict[str, Any]]] = []
    for position, record in positioned_records:
        ut = record.ut
        row: dict[str, Any] = {
            "UT": ut,
            "PY": year,
            "Title": record.get("TI") or "",
            "DOI": record.get("DI") or "",
            "References_total": len(record_refs[ut]),
            "Status": "baseline eligible",
            "SVA_score_status": "not scored",
        }
        if baseline is None:
            row.update(
                {
                    "Status": "insufficient baseline",
                    "SVA_score_status": "not scored",
                    "Exclusion_reason": "insufficient baseline",
                    "MCR": np.nan,
                    "CL": np.nan,
                    "CKL": np.nan,
                    "Harmonic": np.nan,
                }
            )
            results.append((position, row))
            continue

        graph = baseline["graph"]
        community_of = baseline["community_of"]
        refs = [ref for ref in record_refs[ut] if ref in graph]
        updated = graph.copy()
        novel_pairs = []
        for i, left in enumerate(refs):
            for right in refs[i + 1 :]:
                if not graph.has_edge(left, right):
                    novel_pairs.append((left, right))
                if updated.has_edge(left, right):
                    updated[left][right]["weight"] += 1
                else:
                    updated.add_edge(left, right, weight=1)

        updated_modularity = nx.community.modularity(
            updated, baseline["communities"], weight=None
        )
        mcr = (
            (baseline["modularity"] - updated_modularity)
            / baseline["modularity"]
            * 100
            if abs(baseline["modularity"]) > config["modularity_zero_tolerance"]
            else np.nan
        )
        updated_linkage = sum(
            data["weight"]
            for a, b, data in updated.edges(data=True)
            if community_of[a] != community_of[b]
        ) / len(baseline["communities"])
        novel_between = [
            (a, b) for a, b in novel_pairs if community_of[a] != community_of[b]
        ]
        novel_within = [
            (a, b) for a, b in novel_pairs if community_of[a] == community_of[b]
        ]
        boundary_refs = {ref for pair in novel_between for ref in pair}
        cl = (
            ((updated_linkage - baseline["linkage"]) / baseline["linkage"])
            * 100
            * len(boundary_refs)
            / len(record_refs[ut])
            if baseline["linkage"] > 0 and record_refs[ut]
            else np.nan
        )
        updated_centrality = nx.betweenness_centrality(
            updated, normalized=False, weight=None
        )
        nodes = list(graph.nodes)
        p = np.array([baseline["centrality"][node] for node in nodes], dtype=float)
        q = np.array([updated_centrality[node] for node in nodes], dtype=float)
        p = np.maximum(p, config["centrality_floor"])
        q = np.maximum(q, config["centrality_floor"])
        p /= p.sum()
        q /= q.sum()
        ckl = float(np.sum(p * np.log(p / q)))
        if abs(ckl) < config["ckl_zero_tolerance"]:
            ckl = 0.0
        positive_components = all(np.isfinite(v) and v > 0 for v in [mcr, cl, ckl])
        harmonic = (
            3 * mcr * cl * ckl / (mcr * cl + mcr * ckl + cl * ckl)
            if positive_components and (mcr * cl + mcr * ckl + cl * ckl) > 0
            else np.nan
        )
        row.update(
            {
                "Baseline_documents": baseline["documents"],
                "Baseline_nodes": graph.number_of_nodes(),
                "Baseline_edges": graph.number_of_edges(),
                "Baseline_clusters": len(baseline["communities"]),
                "References_in_baseline": len(refs),
                "Novel_links": len(novel_pairs),
                "Novel_between_cluster_links": len(novel_between),
                "Novel_within_cluster_links": len(novel_within),
                "Boundary_spanning_references": len(boundary_refs),
                "MCR": mcr,
                "CL": cl,
                "CKL": ckl,
                "Harmonic": harmonic,
                "SVA_score_status": "harmonic scored" if positive_components else "not scored",
                "Exclusion_reason": (
                    "" if positive_components else "one or more components non-positive/non-finite"
                ),
            }
        )
        results.append((position, row))
    return results


def _year_payload(
    year: int,
    yearly_records: Mapping[int, list[Record]],
    record_refs: Mapping[str, list[str]],
    input_positions: Mapping[str, int],
    config: Mapping[str, Any],
) -> dict[str, Any]:
    baseline_years = range(year - config["baseline_window_years"], year)
    baseline_groups = {y: list(yearly_records.get(y, [])) for y in baseline_years}
    targets = [(input_positions[rec.ut], rec) for rec in yearly_records[year]]
    needed = [rec for group in baseline_groups.values() for rec in group]
    needed.extend(rec for _, rec in targets)
    return {
        "year": year,
        "baseline_groups": baseline_groups,
        "targets": targets,
        "record_refs": {rec.ut: record_refs[rec.ut] for rec in needed},
        "config": dict(config),
    }


def _analyze_year_task(payload: Mapping[str, Any]) -> tuple[int, list[tuple[int, dict[str, Any]]]]:
    """A process-safe task using exactly the sequential baseline and score path."""
    year = payload["year"]
    config = payload["config"]
    baseline = _build_baseline(
        year, payload["baseline_groups"], payload["record_refs"], config
    )
    rows = _score_year(
        year, payload["targets"], payload["record_refs"], baseline, config
    )
    return year, rows


def _checkpoint(callback: Callable[[str, dict[str, Any]], None] | None, stage: str, **details: Any) -> None:
    if callback is not None:
        callback(stage, details)


def analyze_sva(
    records: Iterable[Record],
    config: Mapping[str, Any] | None,
    checkpoints_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Compute SVA without reading/writing files or changing caller-owned data.

    The callback, if supplied, receives only ``(stage_name, details)`` events.
    With workers > 1, independent per-year tasks use ProcessPoolExecutor. Every
    task must return exactly once; final rows are checked and restored to input
    order. Betweenness centrality remains exact (no k/sample approximation).
    """
    resolved = resolve_config(config)
    materialized = list(records)
    _checkpoint(checkpoints_callback, "reference_index_started", records=len(materialized))
    reference_index = build_reference_index(materialized)
    yearly_records = reference_index["yearly_records"]
    record_refs = reference_index["record_refs"]
    input_positions = {record.ut: i for i, record in enumerate(materialized)}
    years = sorted(yearly_records)
    payloads = {
        year: _year_payload(year, yearly_records, record_refs, input_positions, resolved)
        for year in years
    }
    _checkpoint(
        checkpoints_callback,
        "reference_index_completed",
        records=len(materialized),
        years=len(years),
        unique_references=len(reference_index["local_citations"]),
    )

    year_results: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    workers = resolved["workers"]
    if workers == 1:
        for year in years:
            result_year, rows = _analyze_year_task(payloads[year])
            if result_year != year or result_year in year_results:
                raise RuntimeError(f"Sequential SVA result mismatch for year {year}")
            year_results[result_year] = rows
    else:
        future_years = {}
        with ProcessPoolExecutor(max_workers=workers) as executor:
            for year in years:
                future = executor.submit(_analyze_year_task, payloads[year])
                future_years[future] = year
            try:
                for future in as_completed(future_years):
                    expected_year = future_years[future]
                    result_year, rows = future.result()
                    if result_year != expected_year:
                        raise RuntimeError(
                            f"Parallel SVA result mismatch: expected {expected_year}, got {result_year}"
                        )
                    if result_year in year_results:
                        raise RuntimeError(f"Duplicate parallel SVA result for year {result_year}")
                    year_results[result_year] = rows
            except Exception as exc:
                for pending in future_years:
                    pending.cancel()
                raise RuntimeError(f"Parallel SVA year task failed: {exc}") from exc
        missing = sorted(set(years) - set(year_results))
        extra = sorted(set(year_results) - set(years))
        if missing or extra:
            raise RuntimeError(f"Incomplete parallel SVA results; missing={missing}, extra={extra}")

    positioned_rows = [item for year in years for item in year_results[year]]
    positioned_rows.sort(key=lambda item: item[0])
    positions = [position for position, _ in positioned_rows]
    if positions != list(range(len(materialized))):
        raise RuntimeError("SVA result completeness/input-order verification failed")
    rows = [row for _, row in positioned_rows]

    annual_flow = []
    for year in sorted({row["PY"] for row in rows}):
        group = [row for row in rows if row["PY"] == year]
        annual_flow.append(
            {
                "PY": year,
                "Records": len(group),
                "Insufficient_baseline": sum(
                    row["Status"] == "insufficient baseline" for row in group
                ),
                "Baseline_eligible": sum(row["Status"] == "baseline eligible" for row in group),
                "Nonpositive_or_missing_components": sum(
                    row["Status"] == "baseline eligible"
                    and row["SVA_score_status"] != "harmonic scored"
                    for row in group
                ),
                "Harmonic_scored": sum(
                    row["SVA_score_status"] == "harmonic scored" for row in group
                ),
            }
        )

    eligible = [row for row in rows if np.isfinite(row.get("Harmonic", np.nan))]
    ranked = sorted(eligible, key=lambda row: (-row["Harmonic"], row["UT"]))[
        : resolved["top_n"]
    ]
    top_candidates = []
    for rank, row in enumerate(ranked, 1):
        copied = dict(row)
        copied["Rank"] = rank
        top_candidates.append(copied)
    _checkpoint(
        checkpoints_callback,
        "sva_completed",
        records=len(rows),
        harmonic_scored=len(eligible),
        top_candidates=len(top_candidates),
        workers=workers,
    )
    return {
        "rows": rows,
        "annual_flow": annual_flow,
        "top_candidates": top_candidates,
        "eligible_count": len(eligible),
        "reference_index": reference_index,
        "config": resolved,
        "input_order_verified": True,
        "parallel_results_complete": True,
    }


def derive_native_burst_sigma(
    native_rows: Iterable[Mapping[str, Any]],
    config: Mapping[str, Any] | None,
    annual_citations: Mapping[str, Mapping[int, int]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Derive Sigma only from supplied native columns; do not create Burst data."""
    resolved = resolve_config(config)
    citations = annual_citations or {}
    years = resolved["burst_recent_years"]
    if not years:
        raise ValueError("Native Burst analysis requires explicit recent_begin years in the case configuration")
    burst_rows: list[dict[str, Any]] = []
    for source_row in native_rows:
        row = dict(source_row)
        centrality = float(row["Centrality"])
        strength = float(row["Burst"])
        key = reference_key(row["keyword"])
        converted = {
            **row,
            "TC": float(row["TC"]),
            "Centrality": centrality,
            "Burst": strength,
            "PY": int(row["PY"]),
            "BurstBegin": int(row["BurstBegin"]),
            "BurstEnd": int(row["BurstEnd"]),
            "Sigma": (centrality + 1) ** strength,
            "Reference_key": key,
            "Reference": reference_label(row["keyword"]),
        }
        for year in years:
            converted[f"Citations_{year}"] = citations.get(key, {}).get(year, 0)
        burst_rows.append(converted)
    if not burst_rows:
        raise ValueError("Native Burst/Centrality input contains no rows")

    recent = [row for row in burst_rows if row["BurstBegin"] in set(years)]
    recent_top = sorted(recent, key=lambda row: (-row["Burst"], row["Reference"]))[
        : resolved["top_n"]
    ]
    sigma_top = sorted(burst_rows, key=lambda row: (-row["Sigma"], row["Reference"]))[
        : resolved["top_n"]
    ]
    sigma_all = [
        {key: value for key, value in row.items() if key != "keyword"}
        for row in sorted(burst_rows, key=lambda row: -row["Sigma"])
    ]
    return {
        "burst_rows": burst_rows,
        "recent_top": recent_top,
        "sigma_top": sigma_top,
        "sigma_all": sigma_all,
    }


def _dependency(path: Path) -> dict[str, Any]:
    exists = path.is_file()
    return {
        "path": str(path.resolve()),
        "exists": exists,
        "sha256": sha256(path) if exists else None,
    }


def _step(
    manifest: dict[str, Any], name: str, operation: Callable[[], Any]
) -> Any:
    started = time.perf_counter()
    try:
        value = operation()
    except Exception as exc:
        manifest["steps"].append(
            {
                "name": name,
                "status": "failed",
                "seconds": time.perf_counter() - started,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        raise
    manifest["steps"].append(
        {
            "name": name,
            "status": "completed",
            "seconds": time.perf_counter() - started,
            "error": None,
        }
    )
    return value


def _write_csv_artifact(
    manifest: dict[str, Any],
    out: Path,
    filename: str,
    rows: list[dict[str, Any]],
    fields: list[str],
) -> None:
    path = out / filename
    write_csv(path, rows, fields=fields)
    entry = {
        "path": str(path),
        "status": "completed",
        "rows": len(rows),
        "sha256": sha256(path),
    }
    if entry["rows"] == 0:
        entry["note"] = "Header retained; no eligible rows. See manifest notes."
    manifest["outputs"][filename] = entry


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Source-derived structural variation analysis for a supplied citation corpus",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--input",
        nargs="+",
        required=True,
        type=Path,
        help="WoS .txt and/or canonical_corpus.jsonl paths, in corpus order",
    )
    parser.add_argument("--out", required=True, type=Path, help="New output directory (must not exist)")
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Process count (default: 1; overrides config); values >1 use exact per-year processes",
    )
    parser.add_argument("--config", type=Path, help="JSON object with same-definition parameter overrides")
    parser.add_argument(
        "--burst-tsv",
        type=Path,
        help="Optional existing native Burst/Centrality TSV; no native input means Burst/Sigma is not run",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        input_paths = [path.expanduser().resolve() for path in args.input]
        out = args.out.expanduser().resolve()
        missing = [str(path) for path in input_paths if not path.is_file()]
        if missing:
            raise ValueError(f"Input files do not exist: {missing}")
        unsupported = [
            str(path)
            for path in input_paths
            if path.suffix.lower() != ".txt" and path.name != "canonical_corpus.jsonl"
        ]
        if unsupported:
            raise ValueError(f"Inputs must be WoS .txt or canonical_corpus.jsonl: {unsupported}")
        if out.exists() or out.is_symlink():
            raise ValueError(f"Refusing to use an existing output path: {out}")
        if out in input_paths:
            raise ValueError("Output path must not overwrite an input")
        if len(set(input_paths)) != len(input_paths):
            raise ValueError("Repeated input paths would duplicate records; explicit adjudication required")

        raw_config: dict[str, Any] = {}
        config_path = args.config.expanduser().resolve() if args.config else None
        if config_path is not None:
            loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(loaded, dict):
                raise ValueError("Config JSON must contain an object")
            raw_config = loaded
        config = resolve_config(raw_config)
        if args.workers is not None:
            config = resolve_config({**config, "workers": args.workers})
        burst_path = args.burst_tsv.expanduser().resolve() if args.burst_tsv else None
        if burst_path is not None and not burst_path.is_file():
            raise ValueError(f"Native Burst TSV does not exist: {burst_path}")
        if burst_path is not None and not config["burst_recent_years"]:
            raise ValueError("When --burst-tsv is used, the case config must explicitly provide burst_recent_years")
    except Exception as exc:
        print(
            json.dumps(
                {"status": "failed", "stage": "preflight", "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    started = time.perf_counter()
    out.mkdir(parents=True, exist_ok=False)
    manifest: dict[str, Any] = {
        "workflow": "independent_structural_variation_analysis",
        "script_version": "1.0.0",
        "status": "running",
        "started_at": utc_now(),
        "completed_at": None,
        "seconds": None,
        "output_directory": str(out),
        "config": config,
        "method_constants": METHOD_CONSTANTS,
        "method_source": {
            "filename": "structural_variation_mining.py",
            "source_sha256": METHOD_SOURCE_SHA256,
            "relationship": "Exact independent-Python formulas ported from the originating project; not a native CiteSpace export",
        },
        "dependencies": {
            "python": sys.version,
            "platform": platform.platform(),
            "networkx": nx.__version__,
            "numpy": np.__version__,
            "script": _dependency(Path(__file__)),
            "literature_io": _dependency(Path(__file__).with_name("literature_io.py")),
            "config_file": _dependency(config_path) if config_path else None,
        },
        "inputs": {
            "records": [_dependency(path) for path in input_paths],
            "native_burst_tsv": _dependency(burst_path) if burst_path else None,
        },
        "execution": {
            "workers": config["workers"],
            "executor": "ProcessPoolExecutor" if config["workers"] > 1 else "sequential",
            "year_tasks": "same full baseline and scoring computation per year; no sampling or approximate BC",
            "result_order": "restored to original input order with completeness checks",
        },
        "steps": [],
        "outputs": {},
        "notes": [],
        "errors": [],
    }
    if burst_path is None:
        manifest["native_burst"] = {
            "status": "not_run",
            "reason": "No --burst-tsv supplied; native Burst/Centrality data were not generated or inferred.",
            "recent_years": config["burst_recent_years"],
        }
        manifest["notes"].append(
            "Optional native Burst/Sigma was not run; absence does not affect SVA rows or scoring."
        )
    else:
        manifest["native_burst"] = {
            "status": "pending",
            "recent_years": config["burst_recent_years"],
            "formula": "(Centrality + 1) ** Burst",
            "evidence_separation": "Optional native-derived outputs are not SVA evidence.",
        }

    analysis_result: dict[str, Any] | None = None
    native_result: dict[str, list[dict[str, Any]]] | None = None
    native_fields: list[str] | None = None
    try:
        records = _step(manifest, "load_records", lambda: load_records(input_paths))
        manifest["records_loaded"] = len(records)
        manifest["inputs"]["record_order"] = "input path order and within-file original order"

        def run_analysis() -> dict[str, Any]:
            return analyze_sva(records, config)

        analysis_result = _step(manifest, "analyze_sva", run_analysis)
        rows = analysis_result["rows"]
        manifest["sva_summary"] = {
            "status": "completed",
            "records": len(rows),
            "insufficient_baseline": sum(
                row["Status"] == "insufficient baseline" for row in rows
            ),
            "baseline_eligible_not_scored": sum(
                row["Status"] == "baseline eligible"
                and row["SVA_score_status"] != "harmonic scored"
                for row in rows
            ),
            "harmonic_scored": analysis_result["eligible_count"],
            "top_candidates": len(analysis_result["top_candidates"]),
            "input_order_verified": analysis_result["input_order_verified"],
            "parallel_results_complete": analysis_result["parallel_results_complete"],
        }
        if analysis_result["eligible_count"] == 0:
            note = (
                "No finite all-positive Harmonic scores were available; "
                "sva_top_candidates.csv contains its header and zero data rows. "
                "NaN/unscored rows remain in sva_all_citing_articles.csv and are not treated as completed scores."
            )
            manifest["notes"].append(note)
            manifest["sva_summary"]["top_candidates_note"] = note

        _step(
            manifest,
            "write_sva_all_citing_articles",
            lambda: _write_csv_artifact(
                manifest, out, "sva_all_citing_articles.csv", rows, SVA_FIELDS
            ),
        )
        _step(
            manifest,
            "write_sva_annual_flow",
            lambda: _write_csv_artifact(
                manifest, out, "sva_annual_flow.csv", analysis_result["annual_flow"], [
                    "PY", "Records", "Insufficient_baseline", "Baseline_eligible",
                    "Nonpositive_or_missing_components", "Harmonic_scored",
                ]
            ),
        )
        _step(
            manifest,
            "write_sva_top_candidates",
            lambda: _write_csv_artifact(
                manifest, out, "sva_top_candidates.csv", analysis_result["top_candidates"], TOP_FIELDS
            ),
        )

        if burst_path is not None:
            native_input = _step(
                manifest,
                "read_native_burst_input",
                lambda: read_csv_rows(burst_path, delimiter="\t"),
            )

            def run_native() -> dict[str, list[dict[str, Any]]]:
                return derive_native_burst_sigma(
                    native_input, config, analysis_result["reference_index"]["annual_citations"]
                )

            native_result = _step(manifest, "derive_native_sigma", run_native)
            native_fields = list(native_result["burst_rows"][0])
            native_all_fields = [field for field in native_fields if field != "keyword"]
            _step(
                manifest,
                "write_native_recent_bursts",
                lambda: _write_csv_artifact(
                    manifest, out, "native_recent_bursts_top.csv", native_result["recent_top"], native_fields
                ),
            )
            _step(
                manifest,
                "write_native_sigma_top",
                lambda: _write_csv_artifact(
                    manifest, out, "native_sigma_top.csv", native_result["sigma_top"], native_fields
                ),
            )
            _step(
                manifest,
                "write_native_sigma_all",
                lambda: _write_csv_artifact(
                    manifest, out, "native_sigma_all_burst_references.csv",
                    native_result["sigma_all"], native_all_fields
                ),
            )
            manifest["native_burst"].update(
                {
                    "status": "completed",
                    "input_rows": len(native_result["burst_rows"]),
                    "recent_rows": sum(
                        row["BurstBegin"] in set(config["burst_recent_years"])
                        for row in native_result["burst_rows"]
                    ),
                    "recent_top_rows": len(native_result["recent_top"]),
                    "sigma_top_rows": len(native_result["sigma_top"]),
                }
            )
    except Exception as exc:
        manifest["errors"].append(f"{type(exc).__name__}: {exc}")
        if analysis_result is None:
            manifest["sva_summary"] = {
                "status": "failed",
                "reason": "Analysis did not complete; no partial rows are represented as complete.",
            }
        if burst_path is not None and native_result is None:
            manifest["native_burst"]["status"] = "failed"
            manifest["native_burst"]["reason"] = (
                "Native processing did not complete; no missing native rows are represented as complete."
            )
        elif burst_path is not None:
            manifest["native_burst"]["status"] = "partial"

    required = {
        "sva_all_citing_articles.csv",
        "sva_annual_flow.csv",
        "sva_top_candidates.csv",
    }
    native_names = {
        "native_recent_bursts_top.csv",
        "native_sigma_top.csv",
        "native_sigma_all_burst_references.csv",
    }
    completed_outputs = set(manifest["outputs"])
    sva_complete = required <= completed_outputs
    native_complete = burst_path is None or native_names <= completed_outputs
    if sva_complete and native_complete and not manifest["errors"]:
        manifest["status"] = "completed"
    elif completed_outputs or analysis_result is not None:
        manifest["status"] = "partial"
    else:
        manifest["status"] = "failed"
    manifest["expected_outputs"] = {
        name: ("completed" if name in completed_outputs else "missing_or_incomplete")
        for name in sorted(required | (native_names if burst_path is not None else set()))
    }
    manifest["seconds"] = time.perf_counter() - started
    manifest["completed_at"] = utc_now()
    write_json(out / "sva_manifest.json", manifest)
    report = {
        "status": manifest["status"],
        "manifest": str(out / "sva_manifest.json"),
        "outputs": manifest["expected_outputs"],
        "sva_summary": manifest.get("sva_summary"),
        "native_burst": manifest["native_burst"],
        "errors": manifest["errors"],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if manifest["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
