#!/usr/bin/env python3
"""Portable, source-derived corpus screening with explicit semantic review.

Inclusion eligibility is a reviewer decision, not a measure of bibliometric
importance.  Regexes, citation scores, SVA values, ranks, and candidate status
cannot replace a record-specific semantic justification.  Only normalized-title
D01 duplicate mechanics and the strict export gate are automated here: no
scientific inclusion or exclusion verdict is inferred from record vocabulary.

``prepare`` retains input order, marks non-canonical title duplicates, and emits
blank decision templates plus reading batches.  ``apply`` requires one explicit
include/exclude verdict for every raw record before creating an output directory.
It writes no final corpus when review, evidence, or strict-gate checks fail.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Sequence

from literature_io import (
    Record,
    duplicate_canonical,
    load_records,
    normalize_title,
    parse_wos_file,
    read_canonical_jsonl,
    read_csv_rows,
    sha256,
    utc_now,
    write_csv,
    write_json,
    write_jsonl,
    write_wos,
)


DECISION_FIELDS = [
    "UT", "decision", "reason_code", "reason_detail", "evidence", "confidence",
    "needs_full_text", "verification_source", "changed_after_verification", "review_stage",
]
SCREENING_FIELDS = [
    "index", "UT", "PY", "TI", "DI", "SO", "DT", "AU", "DE", "ID", "TC", "source_file",
    "decision", "reason_code", "reason_detail", "evidence", "decision_source", "review_source",
    "original_review_stage", "original_decision_source", "duplicate_of", "confidence",
    "needs_full_text", "verification_source", "changed_after_verification",
    "reviewer_attribution", "decision_input_file", "decision_input_row", "publication_notice",
]
ANNUAL_FIELDS = ["PY", "included_n", "filename"]
REVIEWER_FIELDS = ("reviewer_attribution", "reviewed_by", "reviewer", "reviewer_id")
CORPUS_OUTPUTS = {"canonical_corpus.jsonl", "included_records.wos.txt", "included_records.csv"}
APPLY_OUTPUTS = CORPUS_OUTPUTS | {
    "annual_counts.csv", "screening_decisions.csv", "screening_summary.json",
}
PREPARE_OUTPUTS = {"preliminary_decisions.csv", "review_decisions_template.csv"}


class DataError(ValueError):
    """Validation failure with UT-addressable, non-conclusive diagnostics."""

    def __init__(self, message: str, issues: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.issues = issues or []


def _text(row: dict[str, Any], key: str) -> str:
    value = row.get(key, "")
    return "" if value is None else str(value).strip()


def _descriptor(path: Path) -> dict[str, Any]:
    return {"path": str(path), "sha256": sha256(path), "bytes": path.stat().st_size}


def _paths(paths: Sequence[Path], label: str) -> list[Path]:
    resolved = [path.expanduser().resolve() for path in paths]
    if len(set(resolved)) != len(resolved):
        raise DataError(f"Repeated {label} paths require explicit adjudication")
    missing = [str(path) for path in resolved if not path.is_file()]
    if missing:
        raise DataError(f"{label.capitalize()} files do not exist", [{"path": path, "problem": "missing"} for path in missing])
    return resolved


def _batch_features(record: Record) -> dict[str, Any]:
    metadata = record.metadata()
    return {key: metadata[key] for key in (
        "UT", "index", "TI", "AB", "DE", "ID", "DI", "PY", "DT", "SO", "AU", "source_file",
    )} | {"review_state": "agent_pending"}


def title_duplicates(records: list[Record]) -> dict[str, str]:
    """Return non-canonical UT -> canonical UT using the exact original key."""
    groups: defaultdict[str, list[Record]] = defaultdict(list)
    for record in records:
        title_key = normalize_title(record.title)
        # Missing/punctuation-only titles are not evidence of duplicate identity.
        if title_key:
            groups[title_key].append(record)
    duplicates: dict[str, str] = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        canonical = max(group, key=duplicate_canonical)
        duplicates.update({record.ut: canonical.ut for record in group if record is not canonical})
    return duplicates


def _base_row(record: Record) -> dict[str, Any]:
    row = record.metadata()
    row.pop("AB", None)
    row.update({
        "decision": "review", "reason_code": "", "reason_detail": "", "evidence": "",
        "decision_source": "agent_pending", "review_source": "agent_pending",
        "original_review_stage": "", "original_decision_source": "", "duplicate_of": "",
        "confidence": "", "needs_full_text": "", "verification_source": "",
        "changed_after_verification": "", "reviewer_attribution": "",
        "decision_input_file": "", "decision_input_row": "",
        "publication_notice": "Expression of Concern" if "Concern" in record.get("DT") else "",
    })
    return row


def preliminary_rows(records: list[Record], duplicates: dict[str, str]) -> list[dict[str, Any]]:
    """Automate only D01; every other record remains visibly agent-pending."""
    rows = []
    for record in records:
        row = _base_row(record)
        if record.ut in duplicates:
            canonical = duplicates[record.ut]
            row.update({
                "decision": "exclude", "reason_code": "D01",
                "reason_detail": f"Normalized title matches canonical record {canonical}; retain the selected copy.",
                "evidence": record.title, "decision_source": "automatic", "review_source": "automatic",
                "duplicate_of": canonical,
            })
        rows.append(row)
    return rows


def _read_candidates(path: Path | None) -> tuple[list[str] | None, dict[str, Any] | None]:
    if path is None:
        return None, None
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(value, dict):
        keys = [key for key in ("candidate_UTs", "strict_candidate_UTs", "UTs") if key in value]
        if len(keys) != 1:
            raise DataError("Candidate JSON object must contain exactly one recognized UT-list field")
        value = value[keys[0]]
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise DataError("Candidate JSON must be an array of nonempty UT strings")
    candidates = [item.strip() for item in value]
    repeated = sorted(ut for ut, count in Counter(candidates).items() if count > 1)
    if repeated:
        raise DataError("Candidate JSON contains duplicate UT IDs", [{"UT": ut, "problem": "duplicate_candidate"} for ut in repeated])
    return candidates, _descriptor(path)


def _read_decisions(paths: list[Path]) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    decisions: dict[str, dict[str, str]] = {}
    descriptors = []
    for path in paths:
        if path.suffix.lower() not in {".csv", ".tsv", ".tab"}:
            raise DataError(f"Decision input must be CSV or TSV: {path}")
        delimiter = "," if path.suffix.lower() == ".csv" else "\t"
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter=delimiter)
            header = reader.fieldnames or []
        missing_columns = sorted({"UT", "decision", "reason_code", "reason_detail", "evidence"} - set(header))
        if missing_columns or not ({"review_stage", "decision_source"} & set(header)):
            raise DataError(f"Decision schema is incomplete in {path}: missing={missing_columns}; review_stage or decision_source is required")
        rows = read_csv_rows(path, delimiter=delimiter)
        descriptors.append(_descriptor(path) | {"rows": len(rows)})
        for row_number, row in enumerate(rows, start=2):
            if None in row:
                raise DataError(f"Malformed decision row {path}:{row_number}: too many columns")
            ut = _text(row, "UT")
            if not ut:
                raise DataError(f"Blank decision UT at {path}:{row_number}")
            if ut in decisions:
                raise DataError("Duplicate decision UT within or between decision files", [{
                    "UT": ut, "problem": "duplicate_decision", "path": str(path), "row": row_number,
                }])
            copied = {str(key): ("" if value is None else str(value)) for key, value in row.items()}
            copied["_decision_input_file"] = str(path)
            copied["_decision_input_row"] = str(row_number)
            decisions[ut] = copied
    return decisions, descriptors


def _attribution(row: dict[str, str]) -> str:
    return next((_text(row, key) for key in REVIEWER_FIELDS if _text(row, key)), "")


def apply_decisions(
    records: list[Record], decisions: dict[str, dict[str, str]], duplicates: dict[str, str],
    candidates: list[str] | None,
) -> tuple[list[dict[str, Any]], list[Record], dict[str, Any]]:
    """Join and validate explicit review without replacing it by text rules."""
    raw_by_ut = {record.ut: record for record in records}
    issues: list[dict[str, Any]] = []
    for ut in sorted(set(decisions) - set(raw_by_ut)):
        issues.append({"UT": ut, "problem": "unknown_decision_id"})
    for ut in sorted(set(raw_by_ut) - set(decisions)):
        issues.append({"UT": ut, "problem": "missing_decision"})
    if issues:
        raise DataError("Decision coverage or ID resolution failed", issues)

    rows: list[dict[str, Any]] = []
    for record in records:
        supplied = decisions[record.ut]
        row = _base_row(record)
        decision = _text(supplied, "decision").lower()
        if decision not in {"include", "exclude"}:
            issues.append({"UT": record.ut, "problem": "decision_must_be_include_or_exclude"})
        for field in ("reason_code", "reason_detail", "evidence"):
            if not _text(supplied, field):
                issues.append({"UT": record.ut, "problem": f"missing_{field}"})
        original_stage = _text(supplied, "review_stage")
        original_source = _text(supplied, "decision_source")
        if original_stage and original_source and original_stage != original_source:
            issues.append({"UT": record.ut, "problem": "conflicting_review_stage_and_decision_source"})
        review_source = original_source or original_stage
        expected_duplicate = duplicates.get(record.ut, "")
        supplied_duplicate = _text(supplied, "duplicate_of")
        if supplied_duplicate and supplied_duplicate != expected_duplicate:
            issues.append({"UT": record.ut, "problem": "duplicate_of_mismatch", "expected": expected_duplicate, "supplied": supplied_duplicate})
        code = _text(supplied, "reason_code")
        if record.ut in duplicates and (decision != "exclude" or code != "D01"):
            issues.append({"UT": record.ut, "problem": "noncanonical_requires_exclude_D01", "canonical_UT": expected_duplicate})
        if record.ut not in duplicates and code == "D01":
            issues.append({"UT": record.ut, "problem": "canonical_record_cannot_be_D01"})
        for field in ("needs_full_text", "changed_after_verification"):
            value = _text(supplied, field).lower()
            if value and value not in {"yes", "no"}:
                issues.append({"UT": record.ut, "problem": f"{field}_must_be_yes_or_no"})
        row.update({
            "decision": decision, "reason_code": code,
            "reason_detail": _text(supplied, "reason_detail"), "evidence": _text(supplied, "evidence"),
            "decision_source": review_source, "review_source": review_source,
            "original_review_stage": original_stage, "original_decision_source": original_source,
            "duplicate_of": expected_duplicate, "confidence": _text(supplied, "confidence"),
            "needs_full_text": _text(supplied, "needs_full_text").lower(),
            "verification_source": _text(supplied, "verification_source"),
            "changed_after_verification": _text(supplied, "changed_after_verification").lower(),
            "reviewer_attribution": _attribution(supplied),
            "decision_input_file": supplied["_decision_input_file"],
            "decision_input_row": supplied["_decision_input_row"],
        })
        rows.append(row)
    if issues:
        raise DataError("Decision values or duplicate assignments are inconsistent", issues)

    blocking: list[dict[str, Any]] = []
    row_by_ut = {row["UT"]: row for row in rows}
    if candidates is not None:
        for ut in candidates:
            row = row_by_ut.get(ut)
            if row is None:
                blocking.append({"UT": ut, "reasons": ["candidate_id_not_in_raw_inputs"]})
                continue
            failures = []
            if row["review_source"].lower() != "strict_review":
                failures.append("candidate_not_strict_review")
            if failures:
                blocking.append({"UT": ut, "reasons": failures})
    candidate_set = set(candidates or [])
    for row in rows:
        if row["decision"] != "include":
            continue
        failures = []
        if row["confidence"].lower() != "high":
            failures.append("included_confidence_not_high")
        if row["needs_full_text"] != "no":
            failures.append("included_needs_full_text_is_not_no")
        if row["review_source"].lower() != "strict_review":
            failures.append("included_review_source_not_strict_review")
        if candidates is not None and row["UT"] not in candidate_set:
            failures.append("included_not_in_supplied_candidate_set")
        if failures:
            blocking.append({"UT": row["UT"], "reasons": failures})
    if blocking:
        raise DataError("Strict gate failed; no final corpus was generated", blocking)

    included = [record for record in records if row_by_ut[record.ut]["decision"] == "include"]
    if not included:
        raise DataError("Zero included records: refusing to generate a corpus")
    invalid_py = [record.ut for record in included if record.get("PY").strip() and not re.fullmatch(r"\d{4}", record.get("PY").strip())]
    if invalid_py:
        raise DataError("Included records have non-four-digit PY values; no year was guessed",
                        [{"UT": ut, "problem": "invalid_PY"} for ut in invalid_py])
    actual_checks = {
        "decision_covers_every_raw_ut_once": len(rows) == len(records) and {row["UT"] for row in rows} == set(raw_by_ut),
        "included_plus_excluded_equals_raw": sum(row["decision"] in {"include", "exclude"} for row in rows) == len(records),
        "included_ut_unique": len({record.ut for record in included}) == len(included),
        "included_normalized_title_unique": len({normalize_title(record.title) for record in included}) == len(included),
        "all_decisions_have_reason_and_evidence": all(row["reason_code"] and row["reason_detail"] and row["evidence"] for row in rows),
    }
    if not all(actual_checks.values()):
        failed = [name for name, passed in actual_checks.items() if not passed]
        raise DataError("Internal membership validation failed", [{"check": name} for name in failed])
    diagnostics = {
        "checks": actual_checks,
        "blocking_records": [],
        "candidate_count": len(candidates) if candidates is not None else None,
        "candidate_set_supplied": candidates is not None,
        "candidate_note": "Candidate membership and bibliometric scores do not establish inclusion eligibility.",
    }
    return rows, included, diagnostics


def _mark(manifest: dict[str, Any], out: Path, relative: str, **extra: Any) -> None:
    manifest["outputs"][relative] = _descriptor(out / relative) | {"status": "completed", **extra}


def _preflight(inputs: Sequence[Path], raw_out: Path, decision_paths: Sequence[Path] | None = None,
               candidate_path: Path | None = None) -> tuple[list[Path], Path, list[Record], dict[str, str], list[dict[str, Any]]]:
    paths = _paths(inputs, "input")
    out = raw_out.expanduser().resolve()
    if out.exists() or out.is_symlink():
        raise DataError(f"Refusing to overwrite an existing output path: {out}")
    records = load_records(paths)
    if any(not record.ut.strip() for record in records):
        raise DataError("Every raw record must have a nonempty UT")
    decisions: dict[str, dict[str, str]] = {}
    decision_descriptors: list[dict[str, Any]] = []
    if decision_paths is not None:
        decisions, decision_descriptors = _read_decisions(_paths(decision_paths, "decision"))
    if candidate_path is not None and not candidate_path.expanduser().resolve().is_file():
        raise DataError(f"Candidate file does not exist: {candidate_path}")
    return paths, out, records, decisions, decision_descriptors


def _base_manifest(workflow: str, out: Path, inputs: list[Path], records: list[Record]) -> dict[str, Any]:
    return {
        "workflow": workflow, "status": "running", "started_at_utc": utc_now(),
        "output_directory": str(out), "inputs": [_descriptor(path) for path in inputs],
        "input_record_count": len(records), "input_order": "supplied path order and within-file order",
        "outputs": {}, "notes": [
            "Semantic inclusion eligibility is not bibliometric importance and cannot be inferred by regex, SVA, score, rank, or candidate status.",
            "Only D01 normalized-title mechanics and strict-gate checks are automated.",
        ],
    }


def _write_prepare(out: Path, records: list[Record], duplicates: dict[str, str], batch_size: int,
                   manifest: dict[str, Any]) -> dict[str, Any]:
    rows = preliminary_rows(records, duplicates)
    write_csv(out / "preliminary_decisions.csv", rows, SCREENING_FIELDS)
    _mark(manifest, out, "preliminary_decisions.csv", rows=len(rows))
    # Every raw UT is present so apply can require one explicit verdict per raw record.
    template = [{"UT": record.ut, **{field: "" for field in DECISION_FIELDS if field != "UT"}} for record in records]
    write_csv(out / "review_decisions_template.csv", template, DECISION_FIELDS)
    _mark(manifest, out, "review_decisions_template.csv", rows=len(template), blank_template=True,
          populated_columns=["UT"], reviewer_attribution_columns=list(REVIEWER_FIELDS))
    pending = [record for record in records if record.ut not in duplicates]
    batches = 0
    for start in range(0, len(pending), batch_size):
        batches += 1
        relative = f"review_batch_{batches:02d}.jsonl"
        batch = pending[start:start + batch_size]
        with (out / relative).open("w", encoding="utf-8") as handle:
            for record in batch:
                handle.write(json.dumps(_batch_features(record), ensure_ascii=False) + "\n")
        _mark(manifest, out, relative, rows=len(batch))
    manifest["duplicate_count"] = len(duplicates)
    manifest["agent_pending_count"] = len(pending)
    manifest["review_batches"] = batches
    manifest["blank_template"] = True
    manifest["expected_outputs"] = {name: "completed" for name in manifest["outputs"]}
    return {"raw_records": len(records), "D01_excluded": len(duplicates), "agent_pending": len(pending), "review_batches": batches}


def _validate_wos(path: Path, expected: list[Record]) -> list[Record]:
    reparsed = parse_wos_file(path, 1)
    if [record.ut for record in reparsed] != [record.ut for record in expected]:
        raise DataError(f"WoS round-trip ordered UT membership failed: {path}")
    return reparsed


def _write_apply(out: Path, records: list[Record], rows: list[dict[str, Any]], included: list[Record],
                 diagnostics: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    included_uts = [record.ut for record in included]
    row_by_ut = {row["UT"]: row for row in rows}
    write_jsonl(out / "canonical_corpus.jsonl", included)
    canonical = read_canonical_jsonl(out / "canonical_corpus.jsonl", 1)
    if [record.ut for record in canonical] != included_uts or [record.raw for record in canonical] != [record.raw for record in included]:
        raise DataError("Canonical JSONL round-trip did not preserve ordered raw records")
    _mark(manifest, out, "canonical_corpus.jsonl", records=len(included))

    write_wos(out / "included_records.wos.txt", included)
    combined = _validate_wos(out / "included_records.wos.txt", included)
    _mark(manifest, out, "included_records.wos.txt", records=len(combined),
          header="FN Literature-frontier-workflow; portable wrapper, not byte-identical to a source export")

    included_rows = [row_by_ut[record.ut] for record in included]
    write_csv(out / "included_records.csv", included_rows, SCREENING_FIELDS)
    _mark(manifest, out, "included_records.csv", rows=len(included_rows))
    write_csv(out / "screening_decisions.csv", rows, SCREENING_FIELDS)
    _mark(manifest, out, "screening_decisions.csv", rows=len(rows))

    missing_py = [record.ut for record in included if not record.get("PY").strip()]
    annual_groups: defaultdict[str, list[Record]] = defaultdict(list)
    for record in included:
        year = record.get("PY").strip()
        if year:
            annual_groups[year].append(record)
    annual_rows = []
    reparsed_yearly: list[Record] = []
    for year in sorted(annual_groups):
        relative = f"by_year/download_{year}.txt"
        subset = annual_groups[year]
        write_wos(out / relative, subset)
        reparsed = _validate_wos(out / relative, subset)
        reparsed_yearly.extend(reparsed)
        annual_rows.append({"PY": year, "included_n": len(subset), "filename": relative})
        _mark(manifest, out, relative, records=len(reparsed))
    known_year_uts = [record.ut for record in included if record.get("PY").strip()]
    annual_membership = set(record.ut for record in reparsed_yearly) == set(known_year_uts)
    annual_sum = sum(row["included_n"] for row in annual_rows)
    annual_checks = {
        "annual_sum_equals_known_year_included": annual_sum == len(known_year_uts),
        "annual_txt_union_matches_known_year_included_ut": annual_membership and len(reparsed_yearly) == len(known_year_uts),
        "annual_file_count_matches_summary": len(list((out / "by_year").glob("download_*.txt"))) == len(annual_rows) == len(annual_groups),
        "combined_txt_matches_included_ut_ordered": [record.ut for record in combined] == included_uts,
        "missing_PY_not_assigned_to_year_slices": not (set(missing_py) & {record.ut for record in reparsed_yearly}),
    }
    if not all(annual_checks.values()):
        raise DataError("Annual membership checks failed", [{"check": key} for key, value in annual_checks.items() if not value])
    write_csv(out / "annual_counts.csv", annual_rows, ANNUAL_FIELDS)
    _mark(manifest, out, "annual_counts.csv", rows=len(annual_rows))

    duplicates_n = sum(row["reason_code"] == "D01" for row in rows)
    summary = {
        "generated_at_utc": utc_now(), "raw_records": len(records), "included": len(included),
        "excluded": len(rows) - len(included), "unique_after_title_deduplication": len(records) - duplicates_n,
        "annual_counts": {row["PY"]: row["included_n"] for row in annual_rows},
        "missing_PY_UT": missing_py, "missing_PY_count": len(missing_py),
        "exclusion_reasons": dict(sorted(Counter(row["reason_code"] for row in rows if row["decision"] == "exclude").items())),
        "inclusion_reasons": dict(sorted(Counter(row["reason_code"] for row in rows if row["decision"] == "include").items())),
        "strict_review": {
            "candidate_set_supplied": diagnostics["candidate_set_supplied"],
            "candidate_records": diagnostics["candidate_count"],
            "strict_high_confidence_included": sum(
                row["decision"] == "include" and row["review_source"].lower() == "strict_review"
                and row["confidence"].lower() == "high" and row["needs_full_text"] == "no" for row in rows
            ),
        },
        "semantic_review": {
            "records_with_verification_source": sum(bool(row["verification_source"]) for row in rows),
            "changed_after_verification": sum(row["changed_after_verification"] == "yes" for row in rows),
            "remaining_low_confidence": sum(row["confidence"].lower() == "low" for row in rows),
            "remaining_needs_full_text": sum(row["needs_full_text"] == "yes" for row in rows),
        },
        "validation": diagnostics["checks"] | annual_checks,
        "interpretation": "Eligibility reflects explicit semantic review; it is not bibliometric importance.",
    }
    write_json(out / "screening_summary.json", summary)
    _mark(manifest, out, "screening_summary.json")
    manifest["screening_summary"] = {key: summary[key] for key in (
        "raw_records", "included", "excluded", "unique_after_title_deduplication", "missing_PY_count",
    )}
    manifest["missing_PY_UT"] = missing_py
    manifest["strict_review"] = summary["strict_review"]
    manifest["validation"] = summary["validation"]
    manifest["wos_provenance_note"] = "Raw record fields/text are retained; the portable FN wrapper differs, so source-file byte-hash identity is not claimed."
    manifest["expected_outputs"] = {name: "completed" for name in manifest["outputs"]}
    return {"raw_records": len(records), "included": len(included), "excluded": len(rows) - len(included),
            "annual_slices": len(annual_rows), "missing_PY": len(missing_py)}


def _finish_failure(out: Path, manifest: dict[str, Any], exc: Exception, workflow: str) -> None:
    complete = set(manifest["outputs"])
    corpus_complete = CORPUS_OUTPUTS <= complete
    manifest["status"] = "incomplete_outputs" if workflow == "prepare" or corpus_complete else "no_complete_corpus"
    manifest["completed_at_utc"] = utc_now()
    manifest["error"] = {"type": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, DataError):
        manifest["blocking_issues"] = exc.issues
    expected = PREPARE_OUTPUTS if workflow == "prepare" else APPLY_OUTPUTS
    dynamic = set(complete) - expected
    manifest["expected_outputs"] = {
        name: ("completed" if name in complete else "missing_or_incomplete") for name in sorted(expected | dynamic)
    }
    write_json(out / "screening_manifest.json", manifest)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare", help="Create D01 audit, blank decisions, and reading batches")
    prepare.add_argument("--input", dest="inputs", type=Path, nargs="+", required=True)
    prepare.add_argument("--out", type=Path, required=True, help="New output directory; existing paths are refused")
    prepare.add_argument("--batch-size", type=int, default=55)
    apply_parser = subparsers.add_parser("apply", help="Apply explicit review and export a strict gated corpus")
    apply_parser.add_argument("--input", dest="inputs", type=Path, nargs="+", required=True)
    apply_parser.add_argument("--out", type=Path, required=True, help="New output directory; existing paths are refused")
    apply_parser.add_argument("--decisions", type=Path, nargs="+", required=True, help="Explicit CSV/TSV verdicts for every raw UT")
    apply_parser.add_argument("--candidates-json", type=Path, default=None, help="Optional externally supplied strict candidate UT array")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    started = time.perf_counter()
    try:
        if args.command == "prepare" and args.batch_size < 1:
            raise DataError("--batch-size must be a positive integer")
        candidate_path = args.candidates_json.expanduser().resolve() if args.command == "apply" and args.candidates_json else None
        inputs, out, records, decisions, decision_inputs = _preflight(
            args.inputs, args.out, args.decisions if args.command == "apply" else None, candidate_path,
        )
        duplicates = title_duplicates(records)
        candidates, candidate_input = _read_candidates(candidate_path)
        if args.command == "apply":
            rows, included, diagnostics = apply_decisions(records, decisions, duplicates, candidates)
        else:
            rows = included = diagnostics = None
    except Exception as exc:
        report = {"status": "validation_failed", "stage": "preflight", "out_created": False,
                  "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(exc, DataError) and exc.issues:
            report["blocking_issues"] = exc.issues
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        return 2

    manifest = _base_manifest(args.command, out, inputs, records)
    manifest["decision_inputs"] = decision_inputs
    manifest["candidate_input"] = candidate_input
    try:
        out.mkdir(parents=True, exist_ok=False)
    except Exception as exc:
        print(json.dumps({"status": "output_directory_creation_failed", "out_created": out.exists(),
                          "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        if args.command == "prepare":
            result = _write_prepare(out, records, duplicates, args.batch_size, manifest)
        else:
            result = _write_apply(out, records, rows, included, diagnostics, manifest)
        manifest["status"] = "completed"
        manifest["completed_at_utc"] = utc_now()
        manifest["elapsed_seconds_measured"] = time.perf_counter() - started
        write_json(out / "screening_manifest.json", manifest)
    except Exception as exc:
        _finish_failure(out, manifest, exc, args.command)
        report = {"status": manifest["status"], "out_created": True,
                  "manifest": str(out / "screening_manifest.json"), "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(exc, DataError) and exc.issues:
            report["blocking_issues"] = exc.issues
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"status": "completed", "command": args.command, "out": str(out),
                      "manifest": str(out / "screening_manifest.json"), **result,
                      "elapsed_seconds_measured": manifest["elapsed_seconds_measured"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
