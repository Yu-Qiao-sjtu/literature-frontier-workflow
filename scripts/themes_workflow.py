#!/usr/bin/env python3
"""Portable Figure 4B thematic-evolution computation with auditable cleaning.

Only basic normalization is built in.  Aliases, exclusions and conceptual rules
must be supplied in an externally reviewed profile.  No plotting or domain-term
lifecycle inference is performed.

A concept rule has the shape ``{"kind": "concept", "parameters": {...}}``;
``kind`` is an audit label and supplies no hidden vocabulary.  ``parameters``
must contain ``canonical`` and may contain ``compact_contains_any`` (direct OR
matches) and ``all_of`` (an AND list).  Each ``all_of`` condition names a target
(``basic`` or ``compact``) and exactly one of ``regex``, ``substring``,
``substrings_any`` or ``substrings_all``.  Thus every regex/substring needed by
a domain rule remains in the profile rather than in this portable module.
"""
from __future__ import annotations

import argparse
from collections import Counter
import html
import json
from pathlib import Path
import re
import time
from typing import Any, Mapping

import networkx as nx

from literature_io import (
    Record,
    load_records,
    ordered_periods,
    period_label,
    sha256,
    utc_now,
    write_csv,
    write_json,
)

DEFAULT_TOP_N = 30
DEFAULT_MAX_THEMES = 4
DEFAULT_MIN_SHARED = 1
DEFAULT_MIN_INCLUSION = .15
DEFAULT_RESOLUTION = .9
DEFAULT_SEED = 42

THEME_FIELDS = [
    "Period", "Period_index", "Period_start", "Period_end", "Theme",
    "Representative_keywords", "Documents", "Member_UTs", "All_cluster_keywords",
]
FLOW_FIELDS = [
    "From", "To", "Source_period_index", "Target_period_index", "Source_theme",
    "Target_theme", "Shared_keywords", "N_shared", "Inclusion_index",
    "Candidate_min_frequency_sum", "Flow_weight",
]
SPLIT_FIELDS = [
    "From", "Source_theme", "Source_representatives", "Target_themes",
    "Shared_counts", "Split_rule",
]
PROVENANCE_FIELDS = [
    "UT", "Record_index", "PY", "Year_status", "Period", "Period_index",
    "Original_DE_field", "Raw_keyword", "Basic_keyword", "Cleaned_keyword",
    "Inclusive_for_themes", "Rule", "Note",
]


def basic_normalize(raw: str) -> str:
    """Exact basic_normalize operation sequence from figure4b_keyword_temporal.py."""
    value = html.unescape(raw).strip().lower().replace("–", "-").replace("—", "-").replace("’", "'")
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*-\s*", "-", value)
    return value.strip(" .;,")


def _string_items(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"Profile {field_name} must be an array of strings")
    items = list(value)
    if not all(isinstance(item, str) for item in items):
        raise ValueError(f"Profile {field_name} must contain only strings")
    return items


def _condition_matches(condition: Mapping[str, Any], basic: str, compact: str) -> bool:
    if not isinstance(condition, Mapping):
        raise ValueError("Each concept-rule all_of condition must be an object")
    target = condition.get("target", "basic")
    if target not in {"basic", "compact"}:
        raise ValueError("Concept condition target must be 'basic' or 'compact'")
    value = basic if target == "basic" else compact
    matchers = [key for key in ("regex", "substring", "substrings_any", "substrings_all") if key in condition]
    if len(matchers) != 1:
        raise ValueError("Each concept condition must define exactly one matcher")
    matcher = matchers[0]
    if matcher == "regex":
        pattern = condition[matcher]
        if not isinstance(pattern, str):
            raise ValueError("A concept regex must be a string")
        return re.search(pattern, value) is not None
    if matcher == "substring":
        substring = condition[matcher]
        if not isinstance(substring, str):
            raise ValueError("A concept substring must be a string")
        return substring in value
    items = _string_items(condition[matcher], matcher)
    if matcher == "substrings_any":
        return any(item in value for item in items)
    return all(item in value for item in items)


def _concept_match(rule: Mapping[str, Any], basic: str, compact: str) -> tuple[bool, str, str]:
    if not isinstance(rule, Mapping):
        raise ValueError("Each concept rule must be an object")
    kind = rule.get("kind", "concept")
    parameters = rule.get("parameters")
    if not isinstance(kind, str) or not isinstance(parameters, Mapping):
        raise ValueError("A concept rule requires string kind and object parameters")
    canonical = parameters.get("canonical")
    if not isinstance(canonical, str) or not canonical:
        raise ValueError("A concept rule requires parameters.canonical")
    direct_terms = _string_items(parameters.get("compact_contains_any"), "compact_contains_any")
    direct = bool(direct_terms) and any(term in compact for term in direct_terms)
    conditions = parameters.get("all_of", [])
    if not isinstance(conditions, (list, tuple)):
        raise ValueError("Concept parameters.all_of must be an array")
    conditional = bool(conditions) and all(_condition_matches(condition, basic, compact) for condition in conditions)
    return direct or conditional, canonical, kind


def _clean_details(raw: str, profile: Mapping[str, Any] | None = None) -> tuple[str, str, str, str, bool]:
    """Return basic, canonical, rule, note, include using only the given profile."""
    if profile is not None and not isinstance(profile, Mapping):
        raise ValueError("profile must be a mapping or None")
    profile = profile or {}
    basic = basic_normalize(raw)
    compact = re.sub(r"[\s-]", "", basic)

    aliases = profile.get("aliases", {})
    alias_map = profile.get("alias_map", {})
    if not isinstance(aliases, Mapping) or not isinstance(alias_map, Mapping):
        raise ValueError("Profile aliases and alias_map must be objects")
    # alias_map is the more explicit spelling and therefore has precedence.
    reviewed_aliases = {**aliases, **alias_map}
    display_case = profile.get("display_case", {})
    if not isinstance(display_case, Mapping):
        raise ValueError("Profile display_case must be an object")
    exclude_terms = set(_string_items(profile.get("exclude_terms"), "exclude_terms"))
    concept_rules = profile.get("concept_rules", [])
    composite_rules = profile.get("composite_rules", [])
    if not isinstance(concept_rules, (list, tuple)) or not isinstance(composite_rules, (list, tuple)):
        raise ValueError("Profile concept_rules and composite_rules must be arrays")

    matched_kind = None
    canonical = None
    for rule in concept_rules:
        matched, candidate, kind = _concept_match(rule, basic, compact)
        if matched:
            canonical = candidate
            matched_kind = kind
            break
    if canonical is not None:
        rule_name = f"externally supplied concept rule ({matched_kind})"
        note = f"Merged into {canonical} by explicit profile concept rule"
    else:
        composite_match = None
        for composite in composite_rules:
            if not isinstance(composite, Mapping):
                raise ValueError("Each composite rule must be an object")
            prefix = composite.get("prefix")
            target = composite.get("canonical")
            if not isinstance(prefix, str) or not isinstance(target, str) or not target:
                raise ValueError("A composite rule requires string prefix and non-empty canonical")
            if basic.startswith(prefix):
                composite_match = target
                break
        if composite_match is not None:
            canonical = composite_match
            rule_name = "composite keyword split semantically"
            note = f"Retained as {canonical} by explicit profile composite-prefix rule"
        elif basic in reviewed_aliases:
            canonical = reviewed_aliases[basic]
            if not isinstance(canonical, str) or not canonical:
                raise ValueError("Alias canonical values must be non-empty strings")
            rule_name = "semantic synonym / abbreviation / spelling variant"
            note = f"Merged into {canonical} by externally reviewed alias"
        else:
            canonical = display_case.get(basic, basic)
            if not isinstance(canonical, str) or not canonical:
                raise ValueError("display_case values must be non-empty strings")
            rule_name = "basic normalization only"
            note = "Retained as a distinct keyword"
    include = canonical not in exclude_terms
    if not include:
        note += "; canonical term excluded by externally reviewed profile"
    return basic, canonical, rule_name, note, include


def clean_keyword(raw: str, profile=None) -> tuple[str, str, str]:
    """Return ``(basic, canonical, audit)`` with source-compatible audit layout.

    With ``profile=None`` this performs only basic normalization.  The function
    never invents aliases, exclusions, components or semantic mappings.
    """
    basic, canonical, rule_name, note, include = _clean_details(raw, profile)
    audit = rule_name + ("; included" if include else "; excluded") + "|" + note
    return basic, canonical, audit


def build_period_themes(
    doc_keywords: dict[str, set[str]],
    period_index: int,
    *,
    top_n: int = DEFAULT_TOP_N,
    max_themes: int = DEFAULT_MAX_THEMES,
    resolution: float = DEFAULT_RESOLUTION,
    seed: int = DEFAULT_SEED,
):
    """Exact Figure 4B frequency, co-word graph, Louvain and theme ordering."""
    doc_freq = Counter(keyword for keywords in doc_keywords.values() for keyword in keywords)
    selected = [keyword for keyword, _ in sorted(doc_freq.items(), key=lambda item: (-item[1], item[0]))[:top_n]]
    graph = nx.Graph()
    graph.add_nodes_from(selected)
    doc_items = list(doc_keywords.values())
    for i, first in enumerate(selected):
        for second in selected[i + 1:]:
            weight = sum(first in keywords and second in keywords for keywords in doc_items)
            if weight:
                graph.add_edge(first, second, weight=weight)
    graph.remove_nodes_from(list(nx.isolates(graph)))
    if not graph:
        return [], doc_freq
    communities = nx.community.louvain_communities(graph, weight="weight", resolution=resolution, seed=seed)
    communities = sorted(communities, key=lambda group: (-sum(doc_freq[keyword] for keyword in group), sorted(group)[0]))
    themes = []
    for local_index, community in enumerate(communities[:max_themes]):
        keywords = sorted(community)
        representative = sorted(keywords, key=lambda keyword: (-doc_freq[keyword], keyword))[:2]
        member_docs = {ut for ut, doc_words in doc_keywords.items() if doc_words & set(keywords)}
        themes.append({
            "period_index": period_index, "local_index": local_index,
            "keywords": keywords, "representative": representative,
            "documents": member_docs, "weight": len(member_docs),
        })
    return themes, doc_freq


def _publication_year(record) -> int | None:
    raw = record.get("PY")
    if not raw or not raw.strip():
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _year_uncertainty(record) -> dict[str, Any]:
    raw = record.get("PY")
    return {
        "UT": record.ut,
        "record_index": record.index,
        "raw_PY": raw,
        "issue": "missing_PY" if not raw or not raw.strip() else "invalid_PY",
        "handling": "record and keyword provenance retained; no year guessed and no period assigned",
    }


def _theme_and_flow_rows(all_themes, all_freqs, periods, min_shared, min_inclusion):
    """Source candidate-link, strongest-successor and secondary-split rules."""
    links = []
    for period_index in range(len(periods) - 1):
        for source in all_themes[period_index]:
            for target in all_themes[period_index + 1]:
                shared = sorted(set(source["keywords"]) & set(target["keywords"]))
                inclusion = len(shared) / max(1, min(len(source["keywords"]), len(target["keywords"])))
                if len(shared) >= min_shared and inclusion >= min_inclusion:
                    value = sum(
                        min(all_freqs[period_index][word], all_freqs[period_index + 1][word])
                        for word in shared
                    )
                    links.append({
                        "source_period": period_index, "source_local": source["local_index"],
                        "target_period": period_index + 1, "target_local": target["local_index"],
                        "shared_keywords": shared, "inclusion": inclusion, "value": max(1, value),
                    })

    strongest_links = []
    split_rows = []
    for period_index in range(len(periods) - 1):
        for source in all_themes[period_index]:
            candidates = [
                link for link in links
                if link["source_period"] == period_index
                and link["source_local"] == source["local_index"]
            ]
            if not candidates:
                continue
            candidates = sorted(
                candidates,
                key=lambda link: (len(link["shared_keywords"]), link["inclusion"], link["value"]),
                reverse=True,
            )
            best = candidates[0]
            retained = [best]
            for candidate in candidates[1:]:
                if (
                    len(candidate["shared_keywords"]) >= 2
                    and candidate["inclusion"] >= .25
                    and len(candidate["shared_keywords"]) >= len(best["shared_keywords"]) / 3
                ):
                    retained.append(candidate)
            strongest_links.extend(retained)
            if len(retained) > 1:
                split_rows.append({
                    "From": period_label(periods[period_index]),
                    "Source_theme": source["local_index"],
                    "Source_representatives": "|".join(source["representative"]),
                    "Target_themes": "|".join(
                        f"{period_label(periods[period_index + 1])} T{link['target_local']}"
                        for link in retained
                    ),
                    "Shared_counts": "|".join(str(len(link["shared_keywords"])) for link in retained),
                    "Split_rule": "secondary: >=2 shared, inclusion >=0.25, shared >= strongest/3",
                })
    links = strongest_links
    for link in links:
        link["candidate_min_frequency_sum"] = link["value"]
        link["value"] = len(link["shared_keywords"])

    node_rows = []
    for period_index, themes in enumerate(all_themes):
        for theme in themes:
            node_rows.append({
                "Period": period_label(periods[period_index]),
                "Period_index": period_index,
                "Period_start": periods[period_index][0],
                "Period_end": periods[period_index][1],
                "Theme": theme["local_index"],
                "Representative_keywords": "|".join(theme["representative"]),
                "Documents": len(theme["documents"]),
                "Member_UTs": "|".join(sorted(theme["documents"])),
                "All_cluster_keywords": "|".join(theme["keywords"]),
            })
    link_rows = []
    for link in links:
        link_rows.append({
            "From": period_label(periods[link["source_period"]]),
            "To": period_label(periods[link["target_period"]]),
            "Source_period_index": link["source_period"],
            "Target_period_index": link["target_period"],
            "Source_theme": link["source_local"], "Target_theme": link["target_local"],
            "Shared_keywords": "|".join(link["shared_keywords"]),
            "N_shared": len(link["shared_keywords"]),
            "Inclusion_index": round(link["inclusion"], 4),
            "Candidate_min_frequency_sum": link["candidate_min_frequency_sum"],
            "Flow_weight": link["value"],
        })
    return node_rows, link_rows, split_rows


def analyse_themes(records, profile, config) -> dict[str, Any]:
    """Compute Figure 4B tables; ``config['periods']`` is mandatory.

    Defaults are top_n=30, max_themes=4, min_shared=1, min_inclusion=.15,
    resolution=.9 and seed=42.  Invalid/missing years are listed as uncertainties
    and retained in provenance, never assigned to a period by inference.
    """
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping with explicit periods")
    if "periods" not in config or config["periods"] is None:
        raise ValueError("Theme-analysis periods are explicit and required")
    periods = ordered_periods(config["periods"])
    if not periods:
        raise ValueError("At least one theme-analysis period is required")
    top_n = int(config.get("top_n", DEFAULT_TOP_N))
    max_themes = int(config.get("max_themes", DEFAULT_MAX_THEMES))
    min_shared = int(config.get("min_shared", DEFAULT_MIN_SHARED))
    min_inclusion = float(config.get("min_inclusion", DEFAULT_MIN_INCLUSION))
    resolution = float(config.get("resolution", DEFAULT_RESOLUTION))
    seed = int(config.get("seed", DEFAULT_SEED))
    if top_n < 1 or max_themes < 1 or min_shared < 1:
        raise ValueError("top_n, max_themes and min_shared must be >= 1")
    if not 0 <= min_inclusion <= 1:
        raise ValueError("min_inclusion must be between 0 and 1")
    duplicates = sorted(ut for ut, count in Counter(record.ut for record in records).items() if count > 1)
    if duplicates:
        raise ValueError(f"Duplicate primary record IDs require adjudication: {duplicates[:12]}")

    years = {record.ut: _publication_year(record) for record in records}
    uncertain = [_year_uncertainty(record) for record in records if years[record.ut] is None]
    period_by_ut: dict[str, int] = {}
    for period_index, (start, end) in enumerate(periods):
        for record in records:
            year = years[record.ut]
            if year is not None and start <= year <= end:
                period_by_ut[record.ut] = period_index

    period_docs: list[dict[str, set[str]]] = [dict() for _ in periods]
    for record in records:
        if record.ut in period_by_ut:
            period_docs[period_by_ut[record.ut]][record.ut] = set()

    provenance = []
    raw_de_documents = set()
    for record in records:
        period_index = period_by_ut.get(record.ut)
        year = years[record.ut]
        if year is None:
            year_status = "missing_or_invalid_year"
        elif period_index is None:
            year_status = "valid_year_outside_periods"
        else:
            year_status = "assigned"
        keywords = set()
        for field in record.fields.get("DE", []):
            for raw in field.split(";"):
                if not raw.strip():
                    continue
                raw_de_documents.add(record.ut)
                basic, canonical, rule_name, note, include = _clean_details(raw, profile)
                period = periods[period_index] if period_index is not None else None
                provenance.append({
                    "UT": record.ut, "Record_index": record.index,
                    "PY": year if year is not None else record.get("PY"),
                    "Year_status": year_status,
                    "Period": period_label(period) if period is not None else "",
                    "Period_index": period_index if period_index is not None else "",
                    "Original_DE_field": field.strip(), "Raw_keyword": raw.strip(),
                    "Basic_keyword": basic, "Cleaned_keyword": canonical,
                    "Inclusive_for_themes": include,
                    "Rule": rule_name + ("; included" if include else "; excluded"),
                    "Note": note,
                })
                if include:
                    keywords.add(canonical)
        if period_index is not None:
            period_docs[period_index][record.ut] = keywords

    all_themes = []
    all_freqs = []
    for period_index, doc_keywords in enumerate(period_docs):
        themes, freqs = build_period_themes(
            doc_keywords, period_index, top_n=top_n, max_themes=max_themes,
            resolution=resolution, seed=seed,
        )
        all_themes.append(themes)
        all_freqs.append(freqs)
    node_rows, link_rows, split_rows = _theme_and_flow_rows(
        all_themes, all_freqs, periods, min_shared, min_inclusion
    )

    period_summaries = []
    for index, period in enumerate(periods):
        doc_keywords = period_docs[index]
        no_de = sorted(ut for ut in doc_keywords if ut not in raw_de_documents)
        no_retained = sorted(ut for ut, words in doc_keywords.items() if not words)
        period_summaries.append({
            "period": period_label(period), "start": period[0], "end": period[1],
            "documents": len(doc_keywords), "themes": len(all_themes[index]),
            "documents_with_raw_DE": sum(ut in raw_de_documents for ut in doc_keywords),
            "documents_without_raw_DE_count": len(no_de),
            "documents_without_raw_DE_UT": no_de,
            "documents_without_retained_keywords_count": len(no_retained),
            "documents_without_retained_keywords_UT": no_retained,
            "coverage_caution": (
                "Missing/empty DE or profile-excluded keywords reduce thematic coverage for this window; "
                "they do not establish theme death, birth, absence, or lifecycle change."
            ),
        })
    outside = [
        {"UT": record.ut, "record_index": record.index, "PY": years[record.ut]}
        for record in records
        if years[record.ut] is not None and record.ut not in period_by_ut
    ]
    summary = {
        "workflow": "figure4b_thematic_evolution_compute",
        "records": len(records),
        "raw_keyword_occurrences": len(provenance),
        "periods": period_summaries,
        "configuration": {
            "periods": [list(period) for period in periods], "top_n": top_n,
            "max_themes": max_themes, "max_representative_keywords": 2,
            "min_shared": min_shared, "min_inclusion": min_inclusion,
            "louvain_weight": "weight", "resolution": resolution, "seed": seed,
        },
        "cleaning_profile": dict(profile or {}),
        "cleaning_profile_precedence": "concept_rules in order, then composite_rules in order, then aliases/alias_map, then display_case; exclusions apply to canonical terms",
        "records_with_missing_or_invalid_year": uncertain,
        "valid_year_records_outside_periods": outside,
        "n_theme_nodes": len(node_rows),
        "n_links": len(link_rows),
        "n_split_source_themes": len(split_rows),
        "candidate_link_rule": "shared keywords >= min_shared and inclusion = shared / min(theme keyword counts) >= min_inclusion; candidate value = sum of per-keyword minimum period document frequencies, floored at 1",
        "successor_ordering": "descending shared-keyword count, inclusion index, then candidate value; stable source/target order for exact ties",
        "secondary_successor_rule": ">=2 shared keywords; inclusion >=0.25; shared keywords >= strongest successor/3",
        "flow_weight_definition": "Final exported flow width is shared-keyword count, after successor retention, exactly as Figure 4B.",
        "theme_membership_definition": "Member_UTs contains every period document with at least one retained keyword in that community; Documents is its unique UT count.",
        "limitations": [
            "Only adjacent configured periods are linked; gaps in records/keywords can affect theme visibility.",
            "A missing theme or link is not automatic evidence of theme death, birth, disappearance, or a complete lifecycle.",
            "Records with missing/invalid PY are retained in keyword provenance but cannot inform period windows.",
            "Semantic cleaning is limited to the supplied profile; without a profile only basic normalization is performed.",
        ],
    }
    return {
        "themes": node_rows, "theme_flows": link_rows, "theme_splits": split_rows,
        "keyword_provenance": provenance, "summary": summary,
    }


def _make_output_directory(path: Path) -> None:
    if path.exists():
        raise FileExistsError(f"Output path already exists; refusing to overwrite: {path}")
    path.mkdir(parents=True, exist_ok=False)


def _parse_period(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{4})\s*[:]\s*(\d{4})\s*", value)
    if not match:
        raise argparse.ArgumentTypeError("Period must have START:END form, for example 2003:2022")
    return int(match.group(1)), int(match.group(2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", dest="inputs", type=Path, nargs="+", required=True,
                        help="WoS .txt, structured CSV/TSV/JSON/JSONL, or canonical_corpus.jsonl input(s)")
    parser.add_argument("--output", type=Path, required=True,
                        help="New output directory; an existing path is rejected")
    parser.add_argument("--profile", type=Path, default=None,
                        help="Optional externally reviewed JSON cleaning profile; omit for basic normalization only")
    parser.add_argument("--period", type=_parse_period, action="append", required=True,
                        help="Explicit ordered/non-overlapping START:END period; repeatable and required")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N)
    parser.add_argument("--max-themes", type=int, default=DEFAULT_MAX_THEMES)
    parser.add_argument("--min-shared", type=int, default=DEFAULT_MIN_SHARED)
    parser.add_argument("--min-inclusion", type=float, default=DEFAULT_MIN_INCLUSION)
    parser.add_argument("--resolution", type=float, default=DEFAULT_RESOLUTION)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.output.exists():
        raise FileExistsError(f"Output path already exists; refusing to overwrite: {args.output}")
    started = time.perf_counter()
    inputs = [path.expanduser().resolve() for path in args.inputs]
    records = load_records(inputs)
    profile = None
    if args.profile is not None:
        profile_path = args.profile.expanduser().resolve()
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        if not isinstance(profile, dict):
            raise ValueError("Cleaning profile JSON must contain an object")
    config = {
        "periods": args.period, "top_n": args.top_n, "max_themes": args.max_themes,
        "min_shared": args.min_shared, "min_inclusion": args.min_inclusion,
        "resolution": args.resolution, "seed": args.seed,
    }
    result = analyse_themes(records, profile, config)
    _make_output_directory(args.output)
    write_csv(args.output / "themes.csv", result["themes"], THEME_FIELDS)
    write_csv(args.output / "theme_flows.csv", result["theme_flows"], FLOW_FIELDS)
    write_csv(args.output / "theme_splits.csv", result["theme_splits"], SPLIT_FIELDS)
    write_csv(args.output / "keyword_provenance.csv", result["keyword_provenance"], PROVENANCE_FIELDS)
    input_manifest = [
        {"path": str(path), "sha256": sha256(path), "bytes": path.stat().st_size}
        for path in inputs
    ]
    manifest = {
        **result["summary"],
        "created_at_utc": utc_now(),
        "elapsed_seconds_measured": time.perf_counter() - started,
        "inputs": input_manifest,
        "input_row_count": len(records),
        "profile_input": (
            {"path": str(profile_path), "sha256": sha256(profile_path), "bytes": profile_path.stat().st_size}
            if args.profile is not None else None
        ),
        "outputs": {
            "themes.csv": len(result["themes"]),
            "theme_flows.csv": len(result["theme_flows"]),
            "theme_splits.csv": len(result["theme_splits"]),
            "keyword_provenance.csv": len(result["keyword_provenance"]),
        },
    }
    write_json(args.output / "manifest.json", manifest)
    print(json.dumps({
        "output": str(args.output), "records": len(records),
        "themes": len(result["themes"]), "flows": len(result["theme_flows"]),
        "keyword_occurrences": len(result["keyword_provenance"]),
        "elapsed_seconds_measured": manifest["elapsed_seconds_measured"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
