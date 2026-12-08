# Case protocol

## Paths and dependencies

`run_case.py` takes explicit `--case` and `--out` arguments. The case file must use UTF-8 JSON. Input and profile paths are resolved relative to the case file unless absolute. The output directory must be new. Parameter validation failures return nonzero; neither raw inputs nor previous analysis directories are overwritten.

The scripts were exercised with Python 3.14.6, NetworkX 3.6.1 and NumPy 2.4.6. Graph partition results must be rechecked when construction order or library versions change. The modules use only these packages plus the Python standard library. No Java, R, CiteSpace installation, network access or account credential is needed for the numerical pipeline. Inspect available libraries before execution rather than installing dependencies silently. The pipeline exports analysis tables and does not replace independently reviewed publication figures.

## Record input

`records.inputs` is an ordered list. WoS tagged `.txt` records preserve the `PT ... ER` parser and continuation behavior. `canonical_corpus.jsonl` contains objects with `fields`, `raw` and `source_file`, as written by the screening/corpus adapters. Other `.csv`, `.tsv`, `.tab`, `.json`, `.jsonl` and `.ndjson` inputs are handled as flat records, or as an object with a `records` array. Repeated primary identifiers are rejected.

`records.field_map` maps **source names to canonical fields**:

```json
{
  "record_id": "UT",
  "publication_year": "PY",
  "article_title": "TI",
  "author_keywords": "DE",
  "cited_references": "CR",
  "times_cited": "TC"
}
```

Canonical fields include `UT`, `PY`, `TI`, `AB`, `DE`, `ID`, `DI`, `CR`, `TC`, `SO`, `DT`, `AU`, `AF`, `J9`, `BP`, `AR` and `VL`. Unknown source names are ignored unless mapped, not silently guessed. Use string lists for `CR` in JSON when available; separate bibliography entries unambiguously. For `CR` strings, the adapter splits newlines and `;`. Do not put multiple citations in an unmarked prose string and expect reliable network recovery.

A generated `ROW:<file-stem>:<position>` is an internal row identifier when no usable source identifier exists, not a fabricated DOI or accession number. Verify primary-ID coverage and meaning before publication-quality analysis.

## Curation

- `provided_analysis_corpus` requires `review_declaration`, quoting or accurately reporting the task/user's explicit declaration. This mode converts and validates the chosen corpus but does not perform new semantic screening.
- `raw_needs_review` runs `screening_workflow.py prepare`: exact normalized-title deduplication, D01 duplicate retention/exclusion, full-input traceability and reading batches. It produces no final analysis corpus. Read the batches and record specific evidence and decisions. The default batch size of 55 is a workflow setting, not a universal corpus count.
- `raw_with_decisions` requires one or more complete CSV/TSV decision paths. Each raw UT must occur exactly once across those files. An optional `candidates_json` accepts a UT array (or recognized UT-list object) and enforces strict-review coverage of that candidate set. The source project's real candidate/result counts are never coded into this module.

A decision row requires the schema in `references/input-profile.template.json`. `review_stage` or the source's `decision_source` supplies the source stage; conflicting nonempty stage/source values are errors. Include/exclude, reasons, evidence, confidence, full-text status and verification history are preserved; the code does not manufacture them. For inclusion, the gate requires `strict_review`, `high`, `needs_full_text=no`, and membership in a supplied candidate set. Reviewer-name columns are optional because the source log does not contain named reviewers; an absent name must not be invented.

## Complete example

This is a template, not a scientific result or a ready-to-run answer file. Fill real paths, the collection protocol and the analysis years. Use `"curation": "raw_needs_review"` when no already reviewed corpus or decisions exist.

```json
{
  "schema_version": 1,
  "task": "Describe the bibliometric question and its corpus scope",
  "records": {
    "inputs": ["records.wos.txt"],
    "field_map": {},
    "curation": "provided_analysis_corpus",
    "review_declaration": null
  },
  "requested": ["annual", "themes", "sva"],
  "annual": {
    "analysis_year": 2026,
    "complete_through_year": 2025,
    "future_issue_years": [2027],
    "min_articles_for_surge": 5,
    "quick_growth_threshold": 50,
    "robust_threshold": 3.5
  },
  "themes": {
    "profile_path": "reviewed-domain-profile.json",
    "periods": [[2000, 2019], [2020, 2023], [2024, 2026]],
    "top_n": 30,
    "max_themes": 4,
    "min_shared": 1,
    "min_inclusion": 0.15,
    "resolution": 0.9,
    "seed": 42
  },
  "sva": {
    "workers": 4,
    "parameters": {
      "baseline_window_years": 5,
      "baseline_top_documents_per_year": 100,
      "min_baseline_documents": 20,
      "min_baseline_nodes": 20,
      "min_baseline_edges": 20,
      "min_baseline_communities": 2,
      "louvain_seed": 42,
      "top_n": 10
    }
  },
  "native_burst": {
    "path": "optional-supplied-native-CitationBurstHistory.tsv",
    "recent_begin_years": [2025, 2026],
    "field_map": {},
    "delimiter": "\t"
  },
  "resources": {"deadline_seconds": 900}
}
```

`analysis_year` is required for annual calculations. `complete_through_year` and `future_issue_years` are **manual declarations about the export**, not years inferred from the data or current date. Age-normalized windows use `analysis_year + 1 - PY`. Periods are explicit ordered nonoverlapping integer pairs. Do not copy example years to an unknown corpus without inspection.

Core SVA defaults preserve the actual project calculations. `workers` defaults to 1 unless explicitly set; workers greater than 1 partition full, exact computations by year and restore original input order. There is no approximate-Betweenness or sampling option. Do not claim sampling speedups or a universal runtime bound on a new corpus. `resources.deadline_seconds` bounds child-process waits; a timeout leaves incomplete/partial steps visible.

The SVA `parameters` object accepts only documented SVA overrides. Place process count in `sva.workers` and native recent-Burst start years in `native_burst.recent_begin_years`, not in `parameters`. Native recent years default to **none**, so an old corpus's recent window cannot leak into another case.

## Keyword profile

Without a profile, only HTML/whitespace/hyphen/case normalization is performed. The reviewed profile supplies:

- `aliases` (or `alias_map`) and `display_case`, ordinary JSON objects;
- `exclude_terms`, canonical concepts excluded from theme computation;
- `concept_rules`: ordered explicit rules with `canonical` plus `compact_contains_any` and/or `all_of` conditions;
- `composite_rules`: ordered literal prefix splitting/retention decisions.

Alias keys are compared with the already basic-normalized term. **Preserve literal legacy keys when replaying the source; do not normalize alias keys again in an implied attempt to clean them.** Additional key normalization can change graph membership; do not silently apply it to a reviewed historical profile. Review each alias and its field evidence before applying it to a new domain.

Both `Basic_keyword` and `Cleaned_keyword` are exported for each occurrence. The profile does not receive SVA scores, eligibility decisions, theme labels or historical answers from another field. Use a **separate**, explicitly reviewed domain profile for each new corpus. Project profiles, raw corpora and review decisions remain external to the Skill.

## Native Burst/Sigma

A supplied table needs `keyword`, `TC`, `Centrality`, `Burst`, `PY`, `BurstBegin`, `BurstEnd`, or explicit `native_burst.field_map` entries to those names. With SVA and an ordinary native table, the integrated computation derives Sigma alongside SVA. If only `native_sigma` is requested, CR is absent, or the native header needs renaming, the native-only adapter performs the optional calculation without relabeling it as SVA.

The formula is `(Centrality + 1) ** Burst`. Recent-Burst start years are explicit; within-corpus citation columns count only observed records/references, not universal citation totals. Missing Burst/Centrality data means the operation is not run, not simulated in Python.
