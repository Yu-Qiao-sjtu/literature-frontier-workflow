#!/usr/bin/env python3
"""Run explicit, previously reviewed or agent-screened bibliographic cases.

This coordinator invokes the source-derived algorithms in this directory. It
is not a semantic screener, network generator or research-gap classifier.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from literature_io import Record, load_records
from literature_io import read_csv_rows, sha256, utc_now, write_csv, write_json, write_jsonl

SCRIPTS = Path(__file__).resolve().parent
COMPONENTS = {"annual", "themes", "sva", "native_sigma"}
CURATIONS = {"provided_analysis_corpus", "raw_with_decisions", "raw_needs_review"}


def fail(message: str) -> None:
    raise ValueError(message)


def resolve_path(base: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def run_command(argv: list[str], timeout: float | None) -> dict[str, Any]:
    """Run only this Skill's reviewed CLI; clean up its owned process on timeout."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    options: dict[str, Any] = {}
    if os.name != "nt":
        options["start_new_session"] = True
    else:
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    begun = time.perf_counter()
    process = subprocess.Popen(argv, cwd=SCRIPTS, env=env, text=True, encoding="utf-8",
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        stdout, stderr = process.communicate()
    result: dict[str, Any] = {
        "command": argv,
        "returncode": process.returncode,
        "seconds": time.perf_counter() - begun,
        "stdout": stdout[-12000:],
        "stderr": stderr[-12000:],
        "timed_out": timed_out,
        "status": "completed" if process.returncode == 0 and not timed_out else "failed",
    }
    return result


def read_case(path: Path) -> tuple[dict[str, Any], Path]:
    case = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(case, dict):
        fail("Case JSON must contain an object")
    records = case.get("records")
    if not isinstance(records, dict) or not isinstance(records.get("inputs"), list) or not records["inputs"]:
        fail("records.inputs must be a nonempty path array")
    if records.get("curation") not in CURATIONS:
        fail(f"records.curation must be one of {sorted(CURATIONS)}")
    requested = case.get("requested")
    if not isinstance(requested, list) or not requested or any(not isinstance(item, str) for item in requested):
        fail("requested must be a nonempty array")
    unknown = set(requested) - COMPONENTS
    if unknown or len(set(requested)) != len(requested):
        fail(f"Requested components must be distinct and in {sorted(COMPONENTS)}; invalid={sorted(unknown)}")
    if not isinstance(records.get("field_map", {}), dict):
        fail("records.field_map maps source column names to canonical WoS-style fields")
    if "annual" in requested:
        annual = case.get("annual")
        if not isinstance(annual, dict) or not isinstance(annual.get("analysis_year"), int):
            fail("Annual analysis needs an explicit integer annual.analysis_year")
    if "themes" in requested:
        theme = case.get("themes")
        if not isinstance(theme, dict) or not isinstance(theme.get("periods"), list) or not theme["periods"]:
            fail("Thematic analysis needs explicit nonoverlapping themes.periods")
    if records["curation"] == "provided_analysis_corpus":
        declaration = records.get("review_declaration")
        if not isinstance(declaration, str) or not declaration.strip():
            fail("A preselected corpus requires the task/user's explicit review_declaration; do not infer it")
    if records["curation"] == "raw_with_decisions":
        if not isinstance(records.get("decisions"), list) or not records["decisions"]:
            fail("Decision-driven application requires one or more complete CSV/TSV decision files")
    if "sva" in requested:
        if not isinstance(case.get("sva", {}).get("parameters", {}), dict):
            fail("sva.parameters must be a JSON object with the same-definition SVA overrides")
    native = case.get("native_burst", {})
    if not isinstance(native, dict) or not isinstance(native.get("field_map", {}), dict):
        fail("native_burst must be an object and native_burst.field_map an object when supplied")
    native_requested = "native_sigma" in requested or ("sva" in requested and bool(native.get("path")))
    if native.get("path") and native_requested:
        if not isinstance(native.get("recent_begin_years"), list) or not native["recent_begin_years"]:
            fail("Native Burst/Sigma needs explicit native_burst.recent_begin_years")
    resources = case.get("resources", {})
    deadline = resources.get("deadline_seconds")
    if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline) or deadline <= 0):
        fail("resources.deadline_seconds must be a positive finite number or absent")
    return case, path.parent


def read_corpus(case: dict[str, Any], base: Path) -> tuple[list[Record], list[Path]]:
    field_map = case["records"].get("field_map", {})
    paths = [resolve_path(base, item) for item in case["records"]["inputs"]]
    if any(not path.is_file() for path in paths):
        fail("At least one record input does not exist")
    return load_records(paths, field_map=field_map), paths


def provide_corpus(records: list[Record], declaration: str, out: Path) -> None:
    write_jsonl(out / "canonical_corpus.jsonl", records)
    reread = load_records([out / "canonical_corpus.jsonl"])
    if [record.ut for record in reread] != [record.ut for record in records]:
        fail("Canonical-corpus round trip changed ordered record IDs")
    write_json(out / "corpus_manifest.json", {
        "status": "completed",
        "record_count": len(records),
        "semantic_screening_executed": False,
        "source_declaration": declaration,
        "note": "This is a conversion of a corpus explicitly declared by the task/user, not a new strict-review verdict.",
    })


def run_native_only(records: list[Record], case: dict[str, Any], out: Path) -> dict[str, Any]:
    from sva_workflow import build_reference_index, derive_native_burst_sigma

    native = case.get("native_burst", {})
    path = resolve_path(case["_base"], native["path"])
    rows = read_csv_rows(path, delimiter=native.get("delimiter", "\t"))
    mapping = native.get("field_map", {})
    renamed = [{target: row.get(source, "") for source, target in mapping.items()} | row for row in rows]
    config = {
        **case.get("sva", {}).get("parameters", {}),
        "burst_recent_years": native["recent_begin_years"],
    }
    result = derive_native_burst_sigma(renamed, config, build_reference_index(records)["annual_citations"])
    fields = list(result["burst_rows"][0])
    all_fields = [field for field in fields if field != "keyword"]
    write_csv(out / "native_recent_bursts_top.csv", result["recent_top"], fields)
    write_csv(out / "native_sigma_top.csv", result["sigma_top"], fields)
    write_csv(out / "native_sigma_all_burst_references.csv", result["sigma_all"], all_fields)
    write_json(out / "native_manifest.json", {
        "status": "completed", "operation": "native_burst_and_centrality_to_sigma_only",
        "input": str(path), "input_sha256": sha256(path), "recent_years": native["recent_begin_years"],
        "rows": len(rows), "recent_top": len(result["recent_top"]), "sigma_top": len(result["sigma_top"]),
        "annual_citation_counts_scope": "Observed within supplied records only; no reference rows means zero observed links, not zero citations in the world.",
        "not_native_sva": True,
    })
    return {"status": "completed", "rows": len(rows), "sigma_top": len(result["sigma_top"])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    case_path = args.case.expanduser().resolve()
    try:
        case, base = read_case(case_path)
        case["_base"] = str(base)
        records, inputs = read_corpus(case, base)
        out = args.out.expanduser().resolve()
        if out.exists() or out.is_symlink():
            fail(f"Refusing an existing output directory: {out}")
    except Exception as exc:
        print(json.dumps({"status": "failed", "stage": "preflight", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    started = time.perf_counter()
    resources = case.get("resources", {})
    deadline = resources.get("deadline_seconds")
    out.mkdir(parents=True, exist_ok=False)
    manifest: dict[str, Any] = {
        "workflow": "literature_frontier_workflow",
        "status": "running",
        "started_at_utc": utc_now(),
        "case": str(case_path),
        "case_sha256": sha256(case_path),
        "inputs": [{"path": str(path), "sha256": sha256(path)} for path in inputs],
        "record_count": len(records),
        "requested": case["requested"],
        "components": {},
        "limitations": [],
    }

    def checkpoint() -> None:
        manifest["elapsed_seconds"] = time.perf_counter() - started
        write_json(out / "workflow_manifest.json", manifest)

    checkpoint()
    curation = case["records"]["curation"]
    if curation == "raw_needs_review":
        staged = out / "input_adapter"
        write_jsonl(staged / "canonical_corpus.jsonl", records)
        result = run_command([
            sys.executable, str(SCRIPTS / "screening_workflow.py"), "prepare",
            "--input", str(staged / "canonical_corpus.jsonl"),
            "--out", str(out / "screening"),
            "--batch-size", str(case.get("batch_size", 55)),
        ], None if deadline is None else max(0.1, deadline - (time.perf_counter() - started)))
        manifest["components"]["screening"] = result
        manifest["status"] = "awaiting_agent_decisions" if result["status"] == "completed" else "failed"
        for component in case["requested"]:
            manifest["components"][component] = {"status": "not_run", "reason": "The corpus needs completed Agent/reviewer decisions before scope-dependent analysis."}
        checkpoint()
        print(json.dumps({"status": manifest["status"], "output": str(out), "review_batches": str(out / "screening"), "next": "Read each record batch and write one evidence-bearing decision per UT, then use raw_with_decisions in a new case output directory."}, ensure_ascii=False))
        return 0 if result["status"] == "completed" else 1

    if curation == "provided_analysis_corpus":
        provide_corpus(records, case["records"]["review_declaration"], out / "corpus")
        manifest["components"]["corpus"] = {"status": "completed", "mode": "provided_analysis_corpus", "semantic_screening_executed": False}
    else:
        staged = out / "input_adapter"
        write_jsonl(staged / "canonical_corpus.jsonl", records)
        decisions = [resolve_path(base, item) for item in case["records"]["decisions"]]
        argv = [sys.executable, str(SCRIPTS / "screening_workflow.py"), "apply", "--input", str(staged / "canonical_corpus.jsonl"),
                "--out", str(out / "corpus"), "--decisions", *[str(path) for path in decisions]]
        if case["records"].get("candidates_json"):
            argv.extend(["--candidates-json", str(resolve_path(base, case["records"]["candidates_json"]))])
        result = run_command(argv, None if deadline is None else max(0.1, deadline - (time.perf_counter() - started)))
        manifest["components"]["corpus"] = result
        checkpoint()
        if result["status"] != "completed":
            manifest["status"] = "failed"
            checkpoint()
            print(json.dumps({"status": "failed", "manifest": str(out / "workflow_manifest.json")}, ensure_ascii=False))
            return 1
    corpus = load_records([out / "corpus" / "canonical_corpus.jsonl"])
    checkpoint()

    if "annual" in case["requested"]:
        annual = case["annual"]
        argv = [sys.executable, str(SCRIPTS / "annual_workflow.py"), "--input", str(out / "corpus" / "canonical_corpus.jsonl"),
                "--output", str(out / "annual"), "--analysis-year", str(annual["analysis_year"]),
                "--min-articles-for-surge", str(annual.get("min_articles_for_surge", 5)),
                "--quick-growth-threshold", str(annual.get("quick_growth_threshold", 50)),
                "--robust-threshold", str(annual.get("robust_threshold", 3.5))]
        for year in annual.get("future_issue_years", []):
            argv.extend(["--future-issue-year", str(year)])
        if annual.get("complete_through_year") is not None:
            argv.extend(["--complete-through-year", str(annual["complete_through_year"])])
        manifest["components"]["annual"] = run_command(argv, None if deadline is None else max(0.1, deadline - (time.perf_counter() - started)))
        checkpoint()

    if "themes" in case["requested"]:
        theme = case["themes"]
        argv = [sys.executable, str(SCRIPTS / "themes_workflow.py"), "--input", str(out / "corpus" / "canonical_corpus.jsonl"),
                "--output", str(out / "themes")]
        for period in theme["periods"]:
            if not isinstance(period, (list, tuple)) or len(period) != 2:
                fail("Each theme period must be [start_year,end_year]")
            argv.extend(["--period", f"{period[0]}:{period[1]}"])
        if theme.get("profile_path"):
            argv.extend(["--profile", str(resolve_path(base, theme["profile_path"]))])
        # Each manifest records the explicit profile and the actual graph result.
        for case_name, cli_name in [("top_n", "top-n"), ("max_themes", "max-themes"), ("min_shared", "min-shared"),
                                    ("min_inclusion", "min-inclusion"), ("resolution", "resolution"), ("seed", "seed")]:
            if case_name in theme:
                argv.extend([f"--{cli_name}", str(theme[case_name])])
        manifest["components"]["themes"] = run_command(argv, None if deadline is None else max(0.1, deadline - (time.perf_counter() - started)))
        checkpoint()

    native = case.get("native_burst", {})
    sva_run = "sva" in case["requested"]
    native_with_sva = False
    missing_cr = [record.ut for record in corpus if not record.fields.get("CR")]
    if sva_run and len(missing_cr) == len(corpus):
        manifest["components"]["sva"] = {"status": "not_run", "reason": "No CR references were supplied for any record; baseline/co-citation SVA cannot be computed."}
        sva_run = False
    elif sva_run:
        parameters = dict(case.get("sva", {}).get("parameters", {}))
        if {"workers", "burst_recent_years"} & set(parameters):
            fail("Set SVA workers at sva.workers and native years at native_burst.recent_begin_years")
        parameters["workers"] = int(case.get("sva", {}).get("workers", 1))
        if native.get("path"):
            parameters["burst_recent_years"] = native["recent_begin_years"]
        config = out / "sva_config.resolved.json"
        write_json(config, parameters)
        argv = [sys.executable, str(SCRIPTS / "sva_workflow.py"), "--input", str(out / "corpus" / "canonical_corpus.jsonl"),
                "--out", str(out / "sva"), "--config", str(config)]
        if native.get("path"):
            native_path = resolve_path(base, native["path"])
            if not native.get("field_map", {}):
                argv.extend(["--burst-tsv", str(native_path)])
                native_with_sva = True
        manifest["components"]["sva"] = run_command(argv, None if deadline is None else max(0.1, deadline - (time.perf_counter() - started)))
        checkpoint()
    if missing_cr:
        manifest["limitations"].append({"type": "missing_CR", "records": len(missing_cr), "UTs": missing_cr,
                                       "effect": "Observed local links/citation-coded normalized references use only available CR fields; no absent link was fabricated."})

    native_requested = "native_sigma" in case["requested"]
    want_native = native_requested or ("sva" in case["requested"] and bool(native.get("path")))
    if want_native and native_with_sva:
        native_state = {"status": "not_run", "reason": "The integrated SVA/native step did not expose a completed native result; inspect the SVA manifest."}
        native_sva_manifest = out / "sva" / "sva_manifest.json"
        if native_sva_manifest.is_file():
            details = json.loads(native_sva_manifest.read_text(encoding="utf-8")).get("native_burst", {})
            native_state = {"status": details.get("status", "unknown"), "mode": "computed_with_sva",
                            "manifest": str(native_sva_manifest.relative_to(out)), "details": details}
        manifest["components"]["native_sigma"] = native_state
    elif want_native:
        if not native.get("path"):
            manifest["components"]["native_sigma"] = {"status": "not_run", "reason": "No supplied native Burst/Centrality table; no Python surrogate was substituted."}
        else:
            try:
                manifest["components"]["native_sigma"] = run_native_only(corpus, case, out / "native")
            except Exception as exc:
                manifest["components"]["native_sigma"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
    else:
        manifest["components"]["native_sigma"] = {"status": "not_run", "reason": "Not requested or no supplied native Burst/Centrality table."}
    checkpoint()

    for component in case["requested"]:
        if component not in manifest["components"]:
            manifest["components"][component] = {"status": "not_run", "reason": "No valid executable input for this operation."}
    statuses = [entry["status"] for entry in manifest["components"].values()]
    manifest["status"] = "failed" if "failed" in statuses else "computations_finished"
    manifest["semantic_synthesis"] = "Agent responsibility; not produced by this numeric coordinator"
    manifest["completed_at_utc"] = utc_now()
    checkpoint()
    print(json.dumps({"status": manifest["status"], "manifest": str(out / "workflow_manifest.json"),
                      "components": {key: value["status"] for key, value in manifest["components"].items()},
                      "elapsed_seconds": manifest["elapsed_seconds"]}, ensure_ascii=False))
    return 1 if manifest["status"] == "failed" else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        if "manifest" in locals() and "out" in locals() and out.exists():
            manifest["status"] = "failed"
            manifest["error"] = f"{type(exc).__name__}: {exc}"
            manifest["completed_at_utc"] = utc_now()
            write_json(out / "workflow_manifest.json", manifest)
        print(json.dumps({"status": "failed", "stage": "coordinator", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)
