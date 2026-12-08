"""Deterministic WoS/structured bibliographic record parsing and I/O.

Includes retained-record field normalization, explicit field mapping and canonical
JSONL serialization. Raw corpora and semantic decisions are supplied externally and
are not bundled with this module.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import csv
import hashlib
import json
from pathlib import Path
import re
from typing import Any


@dataclass
class Record:
    index: int
    source_file: str
    raw: str
    fields: dict[str, list[str]] = field(default_factory=dict)
    decision: str = "review"
    reason_code: str = ""
    reason_detail: str = ""
    evidence: str = ""
    decision_source: str = "pending"
    duplicate_of: str = ""
    confidence: str = "rule_based"
    needs_full_text: str = "no"
    verification_source: str = ""
    changed_after_verification: str = "no"

    def get(self, key: str) -> str:
        values = self.fields.get(key, [])
        return values[0] if values else ""

    def text(self, keys: tuple[str, ...] = ("TI", "AB", "DE")) -> str:
        return " ".join(" ".join(self.fields.get(key, [])) for key in keys)

    @property
    def ut(self) -> str:
        return self.get("UT")

    @property
    def year(self) -> str:
        return self.get("PY") or "未知"

    @property
    def title(self) -> str:
        return self.get("TI")

    def metadata(self) -> dict[str, Any]:
        return {
            "index": self.index, "UT": self.ut, "PY": self.year, "TI": self.title,
            "DI": self.get("DI"), "SO": self.get("SO"), "DT": self.get("DT"),
            "AU": "; ".join(self.fields.get("AU", [])),
            "DE": " ".join(self.fields.get("DE", [])),
            "ID": " ".join(self.fields.get("ID", [])), "AB": self.get("AB"),
            "TC": self.get("TC"), "source_file": self.source_file,
        }


def parse_wos_file(path: Path, start_index: int = 1) -> list[Record]:
    """Preserve tagged-record text and the original project's continuation rules."""
    records: list[Record] = []
    raw_lines: list[str] = []
    fields: dict[str, list[str]] = {}
    last_tag: str | None = None
    in_record = False
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("PT "):
            if in_record:
                raise ValueError(f"WoS record starts before the previous ER: {path}")
            in_record = True
            raw_lines = [line]
            fields = {"PT": [line[3:].strip()]}
            last_tag = "PT"
            continue
        if not in_record:
            continue
        raw_lines.append(line)
        if line == "ER":
            records.append(Record(index=start_index + len(records), source_file=path.name,
                                  raw="\n".join(raw_lines), fields=fields))
            in_record = False
            last_tag = None
            continue
        if len(line) >= 3 and line[:2].isalnum() and line[2] == " ":
            tag = line[:2]
            fields.setdefault(tag, []).append(line[3:].strip())
            last_tag = tag
        elif line.startswith("   ") and last_tag:
            if last_tag in {"AU", "AF", "CR"}:
                fields[last_tag].append(line.strip())
            else:
                fields[last_tag][-1] += " " + line.strip()
    if in_record:
        raise ValueError(f"WoS record has no closing ER: {path}")
    return records


DEFAULT_FIELD_MAP = {"source_id": "UT", "UT": "UT", "year": "PY", "PY": "PY", "title": "TI", "TI": "TI",
                     "doi": "DI", "DI": "DI", "abstract": "AB", "AB": "AB", "keywords": "DE", "DE": "DE",
                     "references": "CR", "CR": "CR", "local_citations": "LC", "global_citations": "TC", "TC": "TC"}


def read_structured(path: Path, start_index: int, field_map: dict[str, str] | None = None,
                    list_separator: str = ";") -> list[Record]:
    """Adapt explicitly supplied record formats; never manufacture citation evidence."""
    if path.suffix.lower() == ".csv":
        delimiter = ","
    elif path.suffix.lower() in {".tsv", ".tab"}:
        delimiter = "\t"
    else:
        delimiter = None
    if delimiter is not None:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            input_rows = list(csv.DictReader(handle, delimiter=delimiter))
    else:
        text = path.read_text(encoding="utf-8-sig")
        if path.suffix.lower() in {".jsonl", ".ndjson"}:
            input_rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            obj = json.loads(text)
            input_rows = obj.get("records", obj) if isinstance(obj, dict) else obj
        if not isinstance(input_rows, list):
            raise ValueError(f"Structured input must contain a records array: {path}")
    mapping = {**DEFAULT_FIELD_MAP, **(field_map or {})}
    records: list[Record] = []
    for offset, row in enumerate(input_rows):
        if not isinstance(row, dict):
            raise ValueError(f"Record {offset + 1} in {path} is not an object")
        fields: dict[str, list[str]] = {}
        for source, value in row.items():
            target = mapping.get(source, source if source.upper() in {"UT", "TI", "PY", "AB", "DE", "ID", "DI", "CR", "TC", "SO", "DT", "AU", "AF", "J9", "BP", "AR", "VL"} else None)
            if target is None or value is None:
                continue
            values = value if isinstance(value, list) else [value]
            expanded: list[str] = []
            for entry in values:
                if target == "CR" and isinstance(entry, str) and ("\n" in entry or list_separator in entry):
                    expanded.extend(item.strip() for item in re.split(r"\n|" + re.escape(list_separator), entry) if item.strip())
                else:
                    expanded.append(str(entry).strip())
            cleaned = [entry for entry in expanded if entry]
            if cleaned:
                fields.setdefault(target, []).extend(cleaned)
        if not fields.get("UT"):
            fields["UT"] = [f"ROW:{path.stem}:{offset + 1:06d}"]
        raw = "\n".join([f"{tag} " + "\n   ".join(lines) for tag, lines in fields.items()] + ["ER"])
        records.append(Record(index=start_index + offset, source_file=path.name, raw=raw, fields=fields))
    return records


def read_canonical_jsonl(path: Path, start_index: int = 1) -> list[Record]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("fields"), dict):
            raise ValueError("Each canonical corpus row needs a fields object")
        if any(not isinstance(value, list) for value in row["fields"].values()):
            raise ValueError(f"Canonical field values must be arrays in {path}")
        if not isinstance(row.get("raw", ""), str):
            raise ValueError(f"Canonical raw text must be a string in {path}")
    return [Record(index=start_index + i, source_file=row.get("source_file", path.name), raw=row.get("raw", ""),
                   fields={str(key): [str(item) for item in value] for key, value in row["fields"].items()})
            for i, row in enumerate(rows)]


def load_records(paths: list[Path], field_map: dict[str, str] | None = None, list_separator: str = ";") -> list[Record]:
    records: list[Record] = []
    for path in paths:
        if path.suffix.lower() == ".txt":
            batch = parse_wos_file(path, len(records) + 1)
        elif path.name == "canonical_corpus.jsonl":
            batch = read_canonical_jsonl(path, len(records) + 1)
        else:
            batch = read_structured(path, len(records) + 1, field_map, list_separator)
        records.extend(batch)
    if any(not record.ut.strip() for record in records):
        raise ValueError("Every record needs a primary identifier; structured inputs may generate traceable ROW IDs")
    duplicates = sorted(ut for ut, count in Counter(record.ut for record in records).items() if count > 1)
    if duplicates:
        raise ValueError(f"Duplicate primary record IDs require explicit adjudication: {duplicates[:12]}")
    if not records:
        raise ValueError("No usable records loaded")
    return records


def normalize_title(title: str) -> str:
    return re.sub(r"[^\w]+", "", title.casefold(), flags=re.UNICODE)


def duplicate_canonical(record: Record) -> tuple[bool, int, int, str]:
    doi = record.get("DI")
    repeated_year = bool(re.search(r"(20\d{2})\1$", doi))
    completeness = sum(bool(record.get(key)) for key in ("PD", "EA", "AR", "OA", "PM", "DI"))
    return (not repeated_year, len(record.fields), completeness, record.ut)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def write_jsonl(path: Path, records: list[Record]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps({"fields": record.fields, "raw": record.raw,
                                          "source_file": record.source_file}, ensure_ascii=False) for record in records) + "\n",
                    encoding="utf-8")


def write_wos(path: Path, records: list[Record]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["FN Literature-frontier-workflow", "VR 1.0"]
    for record in records:
        if record.raw.startswith("PT "):
            serialized = record.raw
        else:
            # A structured row is not silently classified as a journal article.
            tag_lines = [f"PT {record.get('PT') or 'Structured bibliographic record'}"]
            tag_lines.extend(f"{tag} " + "\n   ".join(values) for tag, values in record.fields.items())
            serialized = "\n".join(tag_lines + ["ER"])
        lines.extend([serialized, ""])
    lines.append("EF")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fields is None:
        if not rows:
            raise ValueError(f"Cannot infer CSV fields from empty rows: {path}")
        fields = list(rows[0])
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_csv_rows(path: Path, delimiter: str = ",") -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter=delimiter))


def ordered_periods(raw_periods: list[list[int]] | list[tuple[int, int]]) -> list[tuple[int, int]]:
    periods = [(int(period[0]), int(period[1])) for period in raw_periods]
    for start, end in periods:
        if start > end:
            raise ValueError("Invalid period boundaries")
    if any(periods[index][1] >= periods[index + 1][0] for index in range(len(periods) - 1)):
        raise ValueError("Theme-analysis periods must be ordered and non-overlapping")
    return periods


def period_label(period: tuple[int, int]) -> str:
    return str(period[0]) if period[0] == period[1] else f"{period[0]}-{period[1]}"
