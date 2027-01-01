#!/usr/bin/env python3
"""Validate SpiderNet source, metadata, JSONL parts and index references."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
LINKS = DATA / "c" / "links"
INDEX = DATA / "index.json"


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def load_json(path: Path):
    with path.open("r", encoding="utf-8") as stream:
        return json.load(stream)


def valid_url_line(value: str) -> bool:
    if not value or any(character.isspace() for character in value):
        return False
    try:
        parsed = urlsplit(value)
        # Accessing .port also rejects malformed port values.
        _ = parsed.port
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def validate_ledger(path: Path, kind: str, repair: bool, errors: list, repaired: list) -> None:
    if not path.exists():
        return
    valid_lines = []
    invalid = 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        value = raw.strip()
        if kind == "url":
            valid = valid_url_line(value)
        else:
            valid = bool(re.fullmatch(r"[0-9a-fA-F]{64}", value))
        if valid:
            valid_lines.append(value)
        else:
            invalid += 1
    if not invalid:
        return
    relative = path.relative_to(ROOT)
    if repair:
        atomic_text(path, "".join(value + "\n" for value in valid_lines))
        repaired.append(f"Removed {invalid} malformed line(s) from {relative}; valid entries preserved")
    else:
        errors.append(f"{relative} contains {invalid} malformed line(s)")


def atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content, encoding="utf-8")
    os.replace(temp, path)


def rebuild_index() -> dict:
    runs = []
    legacy = LINKS / "legacy-migration.done"
    if legacy.exists():
        details = load_json(legacy)
        runs.append({
            "run_id": "legacy-before-chunking",
            "date_utc": "2027-01-01",
            "new_urls": int(details.get("records", 0)),
            "parts": details.get("parts", []),
            "source": "migrated legacy crawl data",
        })
    if LINKS.exists():
        for manifest_path in sorted(LINKS.glob("*/manifest.json")):
            manifest = load_json(manifest_path)
            if not isinstance(manifest, dict) or not manifest.get("run_id"):
                raise ValueError(f"Invalid crawl manifest: {manifest_path.relative_to(ROOT)}")
            runs.append(manifest)
    if not runs:
        raise ValueError("Cannot rebuild data/index.json: no crawl manifests exist")
    return {
        "format": "spidernet-jsonl-parts-v1",
        "updated_at_utc": max((r.get("generated_at_utc", "") for r in runs), default=""),
        "storage": "data/c/links/",
        "runs": runs,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repair", action="store_true", help="safely rebuild missing or invalid index metadata")
    args = parser.parse_args()
    errors = []
    repaired = []
    warnings = []

    DATA.mkdir(parents=True, exist_ok=True)
    LINKS.mkdir(parents=True, exist_ok=True)

    # Compile source without creating __pycache__ files.
    for path in sorted((ROOT / "scripts").glob("*.py")):
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except Exception as exc:
            errors.append(f"Python syntax: {path.relative_to(ROOT)}: {exc}")

    # Validate JSON metadata. The index is handled separately for safe repair.
    for path in sorted(DATA.rglob("*.json")):
        if path == INDEX:
            continue
        try:
            load_json(path)
        except Exception as exc:
            errors.append(f"Invalid JSON {path.relative_to(ROOT)}: {exc}")

    index = None
    try:
        index = load_json(INDEX)
        if not isinstance(index, dict) or not isinstance(index.get("runs"), list):
            raise ValueError("index must be an object containing a runs array")
    except Exception as exc:
        if args.repair:
            try:
                index = rebuild_index()
                atomic_json(INDEX, index)
                repaired.append("Rebuilt data/index.json from existing crawl manifests")
            except Exception as repair_exc:
                errors.append(f"Index repair failed: {repair_exc}")
        else:
            errors.append(f"Invalid index: {exc}")

    if index is not None:
        expected_ids = set()
        for manifest_path in sorted(LINKS.glob("*/manifest.json")):
            try:
                manifest = load_json(manifest_path)
                if isinstance(manifest, dict) and manifest.get("run_id"):
                    expected_ids.add(manifest["run_id"])
            except Exception:
                # The JSON validation above reports the exact broken manifest.
                continue
        if (LINKS / "legacy-migration.done").exists():
            expected_ids.add("legacy-before-chunking")
        actual_ids = {
            run.get("run_id") for run in index.get("runs", [])
            if isinstance(run, dict) and run.get("run_id")
        }
        missing_ids = expected_ids - actual_ids
        if missing_ids:
            if args.repair:
                try:
                    index = rebuild_index()
                    atomic_json(INDEX, index)
                    repaired.append("Restored missing crawl entries in data/index.json from manifests")
                except Exception as repair_exc:
                    errors.append(f"Index repair failed: {repair_exc}")
            else:
                errors.append("data/index.json is missing crawl run(s): " + ", ".join(sorted(missing_ids)))

    if index is not None:
        for run in index.get("runs", []):
            if not isinstance(run, dict):
                errors.append("Index contains a non-object run entry")
                continue
            for relative in run.get("parts", []):
                target = ROOT / relative
                if not target.is_file():
                    errors.append(f"Missing indexed part: {relative}")
                elif target.stat().st_size == 0:
                    errors.append(f"Empty indexed part: {relative}")

    # Repair only malformed ledger lines; valid URLs and hashes are preserved.
    for filename in ("crawl_queue.txt", "seen_urls.txt", "crawled_urls.txt"):
        validate_ledger(DATA / filename, "url", args.repair, errors, repaired)
    validate_ledger(DATA / "seen_hashes.txt", "hash", args.repair, errors, repaired)

    # Validate JSONL records. Repair legacy raw spaces/Unicode in URLs by percent-encoding
    # them and recalculating the URL hash; preserve every record and all unrelated fields.
    # Immutable migrated parts are never rewritten.
    preserved_legacy_bad_urls = 0
    repaired_jsonl_urls = 0
    for path in sorted(DATA.rglob("*.jsonl")):
        temporary = path.with_name(path.name + ".repair.tmp")
        changed = False
        try:
            with path.open("r", encoding="utf-8") as stream, temporary.open("w", encoding="utf-8", newline="") as output:
                for line_number, line in enumerate(stream, 1):
                    if not line.strip():
                        errors.append(f"Blank JSONL line: {path.relative_to(ROOT)}:{line_number}")
                        output.write(line)
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                            raise ValueError("record must be an object with a string url")
                        if not valid_url_line(row["url"]):
                            if "legacy-before-chunking" in path.parts:
                                preserved_legacy_bad_urls += 1
                            elif args.repair:
                                # Spaces, line breaks and raw Unicode are legal URL data only
                                # after percent-encoding; keep URL delimiters and existing escapes.
                                candidate = quote(row["url"], safe=":/?#[]@!    # Validate every JSONL record in the data tree without rewriting immutable records.
    preserved_legacy_bad_urls = 0
    for path in sorted(DATA.rglob("*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as stream:
                for line_number, line in enumerate(stream, 1):
                    if not line.strip():
                        errors.append(f"Blank JSONL line: {path.relative_to(ROOT)}:{line_number}")
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                            raise ValueError("record must be an object with a string url")
                        if not valid_url_line(row["url"]):
                            if "legacy-before-chunking" in path.parts:
                                preserved_legacy_bad_urls += 1
                            else:
                                errors.append(f"Invalid URL in {path.relative_to(ROOT)}:{line_number}")
                        stored_hash = row.get("url_sha256")
                        if stored_hash:
                            actual_hash = hashlib.sha256(row["url"].encode("utf-8")).hexdigest()
                            if stored_hash.lower() != actual_hash:
                                errors.append(f"URL hash mismatch in {path.relative_to(ROOT)}:{line_number}")
                    except Exception as exc:
                        errors.append(f"Invalid JSONL {path.relative_to(ROOT)}:{line_number}: {exc}")
                        break
        except Exception as exc:
            errors.append(f"Cannot read JSONL {path.relative_to(ROOT)}: {exc}")
'()*+,;=%")
                                if valid_url_line(candidate):
                                    row["url"] = candidate
                                    if row.get("url_sha256"):
                                        row["url_sha256"] = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
                                    output.write(json.dumps(row, ensure_ascii=False) + "\\n")
                                    changed = True
                                    repaired_jsonl_urls += 1
                                    continue
                                errors.append(f"Invalid URL in {path.relative_to(ROOT)}:{line_number}")
                            else:
                                errors.append(f"Invalid URL in {path.relative_to(ROOT)}:{line_number}")
                        stored_hash = row.get("url_sha256")
                        if stored_hash:
                            actual_hash = hashlib.sha256(row["url"].encode("utf-8")).hexdigest()
                            if stored_hash.lower() != actual_hash:
                                errors.append(f"URL hash mismatch in {path.relative_to(ROOT)}:{line_number}")
                        output.write(line)
                    except Exception as exc:
                        errors.append(f"Invalid JSONL {path.relative_to(ROOT)}:{line_number}: {exc}")
                        output.write(line)
                        break
            if changed:
                os.replace(temporary, path)
            else:
                temporary.unlink(missing_ok=True)
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            errors.append(f"Cannot read JSONL {path.relative_to(ROOT)}: {exc}")

    if repaired_jsonl_urls:
        repaired.append(
            f"Percent-encoded {repaired_jsonl_urls} malformed URL(s) in JSONL records and refreshed their SHA-256 hashes"
        )

    if preserved_legacy_bad_urls:
        warnings.append(
            f"Preserved {preserved_legacy_bad_urls} malformed URL record(s) in immutable legacy parts; "
            "they were not rewritten or deleted."
        )

    # Verify archived snapshot part sizes and SHA-256 values against their manifests.
    for manifest_path in sorted((DATA / "snapshots").rglob("manifest.json")):
        try:
            manifest = load_json(manifest_path)
            for part in manifest.get("parts", []):
                part_path = manifest_path.parent / part["file"]
                if not part_path.is_file():
                    errors.append(f"Missing snapshot part: {part_path.relative_to(ROOT)}")
                    continue
                if part_path.stat().st_size != part.get("bytes"):
                    errors.append(f"Snapshot size mismatch: {part_path.relative_to(ROOT)}")
                digest = hashlib.sha256(part_path.read_bytes()).hexdigest()
                if digest != part.get("sha256"):
                    errors.append(f"Snapshot checksum mismatch: {part_path.relative_to(ROOT)}")
        except Exception as exc:
            errors.append(f"Cannot verify snapshot {manifest_path.relative_to(ROOT)}: {exc}")

    for warning in warnings:
        print(f"WARNING: {warning}")
    for item in repaired:
        print(f"REPAIRED: {item}")
    if errors:
        print("SpiderNet health check failed:")
        for item in errors:
            print(f"ERROR: {item}")
        return 1
    print("SpiderNet health check passed: Python, JSON, JSONL and index references are valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
