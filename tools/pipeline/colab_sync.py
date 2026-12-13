#!/usr/bin/env python3
"""SHA-256 verified Mac <-> Google Colab bundle synchronization for Sift training.

Keeps macOS-only stages (Swift synthetic corpus generation, Create ML, Core ML
runtime evaluation, Swift MessageFilter tests, Ed25519 signing) local while
shipping leak-free corpora and PyTorch checkpoints cleanly to and from Colab.

Privacy boundary: CloudKit-exported samples (`remote-training.ndjson`) and
gitignored `cloudkit-*` local boundary/holdout files are NEVER included unless
`include_private_remote=True` is explicitly requested.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INPUT_BUNDLE_KIND = "sift-colab-input-bundle"
OUTPUT_BUNDLE_KIND = "sift-colab-output-bundle"
BUNDLE_SCHEMA_VERSION = 1
MANIFEST_ARCHIVE_PATH = "bundle-manifest.json"

DEFAULT_INPUT_WORK_FILES = (
    "public-corpus.ndjson",
    "conversation-training.ndjson",
    "train.curated.ndjson",
    "train.augmented.ndjson",
    "train.ndjson",
    "curation-report.json",
    "augmentation-report.json",
    "pruning-report.json",
)

PRIVATE_WORK_FILES = (
    "remote-training.ndjson",
)

PRIVATE_REPO_LOCAL_PATHS = (
    "tools/apple-trainer/Training/cloudkit-v58-reviewed-classic.json",
    "tools/apple-trainer/Evaluation/cloudkit-service-v1.ndjson",
)

ALLOWED_REPO_LOCAL_PREFIXES = (
    "tools/apple-trainer/Training/cloudkit-",
    "tools/apple-trainer/Evaluation/cloudkit-",
)

OUTPUT_WORK_FILES = (
    "train.ndjson",
    "curation-report.json",
    "augmentation-report.json",
    "pruning-report.json",
    "transformer-model/tuning-summary.json",
    "transformer-model/distillation-summary.json",
    "transformer-model/training-report.html",
    "transformer-model/metrics.jsonl",
    "transformer-model/epoch-progress.json",
    "transformer-model/SiftSignalModel.tokenizer.siftbpe",
    "transformer-model/SiftSignalModel.manifest.json",
    "pii-model/quality-report.json",
    "pii-model/SiftPIIDetector.vocab.txt",
    "pii-model/SiftPIIDetector.manifest.json",
)

OUTPUT_WORK_DIRS = (
    "transformer-model/checkpoint",
    "transformer-model/SiftSignalModel.mlpackage",
    "pii-model/checkpoint",
    "pii-model/SiftPIIDetector.mlpackage",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def taxonomy_sha256(repo_root: Path) -> str:
    taxonomy = repo_root / "packages/taxonomy/taxonomy.json"
    if not taxonomy.is_file():
        raise SystemExit(f"error: taxonomy file missing: {taxonomy}")
    return sha256_file(taxonomy)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _validate_archive_path(member_name: str) -> Path:
    if not member_name or member_name.startswith("/") or member_name.startswith("\\"):
        raise ValueError(f"unsafe absolute archive path: {member_name!r}")
    normalized = Path(member_name)
    if any(part in ("..", "") for part in normalized.parts):
        raise ValueError(f"unsafe relative archive path: {member_name!r}")
    return normalized


def _validate_repo_local_path(relative_path: str) -> Path:
    cleaned = _validate_archive_path(relative_path).as_posix()
    if not cleaned.startswith(ALLOWED_REPO_LOCAL_PREFIXES):
        raise ValueError(f"refusing to write outside allowlisted local-only paths: {cleaned}")
    return Path(cleaned)


def _add_file_entry(
    entries: list[tuple[Path, dict[str, Any]]],
    seen_archive_paths: set[str],
    source: Path,
    *,
    target: str,
    relative_path: str,
) -> None:
    rel = _validate_archive_path(relative_path).as_posix()
    archive_path = f"{target}/{rel}"
    if archive_path in seen_archive_paths:
        return
    seen_archive_paths.add(archive_path)
    entries.append(
        (
            source,
            {
                "archivePath": archive_path,
                "target": target,
                "relativePath": rel,
                "sha256": sha256_file(source),
                "byteCount": source.stat().st_size,
            },
        )
    )


def _add_directory_entries(
    entries: list[tuple[Path, dict[str, Any]]],
    seen_archive_paths: set[str],
    directory: Path,
    *,
    target: str,
    relative_root: str,
) -> None:
    if not directory.is_dir():
        return
    for item in sorted(directory.rglob("*")):
        if not item.is_file():
            continue
        rel = (Path(relative_root) / item.relative_to(directory)).as_posix()
        _add_file_entry(entries, seen_archive_paths, item, target=target, relative_path=rel)


def _write_bundle_archive(
    out_path: Path,
    manifest: dict[str, Any],
    entries: list[tuple[Path, dict[str, Any]]],
) -> dict[str, Any]:
    out_path = out_path.expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    with tarfile.open(temp_path, mode="w:gz") as archive:
        info = tarfile.TarInfo(name=MANIFEST_ARCHIVE_PATH)
        info.size = len(manifest_bytes)
        archive.addfile(info, io.BytesIO(manifest_bytes))
        for source, record in entries:
            archive.add(source, arcname=record["archivePath"], recursive=False)
    temp_path.replace(out_path)
    return manifest


def pack_input_bundle(
    *,
    repo_root: Path,
    work_dir: Path,
    out_path: Path,
    include_private_remote: bool = False,
    include_checkpoint: Path | None = None,
    include_teacher_checkpoint: Path | None = None,
    extra_work_files: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Pack corpus and optional seed checkpoints on macOS for upload to Colab."""
    entries: list[tuple[Path, dict[str, Any]]] = []
    seen: set[str] = set()

    for name in DEFAULT_INPUT_WORK_FILES:
        candidate = work_dir / name
        if candidate.is_file():
            _add_file_entry(entries, seen, candidate, target="work", relative_path=name)

    for extra in extra_work_files:
        resolved = extra.expanduser().resolve()
        if not resolved.is_file():
            raise SystemExit(f"error: extra input file does not exist: {resolved}")
        _add_file_entry(entries, seen, resolved, target="work", relative_path=f"extra/{resolved.name}")

    private_included: list[str] = []
    if include_private_remote:
        for name in PRIVATE_WORK_FILES:
            candidate = work_dir / name
            if candidate.is_file():
                _add_file_entry(entries, seen, candidate, target="work", relative_path=name)
                private_included.append(name)
        for rel in PRIVATE_REPO_LOCAL_PATHS:
            candidate = repo_root / rel
            if candidate.is_file():
                _add_file_entry(entries, seen, candidate, target="repo-local", relative_path=rel)
                private_included.append(rel)

    if include_checkpoint is not None:
        checkpoint = include_checkpoint.expanduser().resolve()
        if not checkpoint.is_dir():
            raise SystemExit(f"error: checkpoint directory does not exist: {checkpoint}")
        _add_directory_entries(
            entries,
            seen,
            checkpoint,
            target="work",
            relative_root="transformer-model/checkpoint",
        )

    if include_teacher_checkpoint is not None:
        teacher = include_teacher_checkpoint.expanduser().resolve()
        if not teacher.is_dir():
            raise SystemExit(f"error: teacher checkpoint directory does not exist: {teacher}")
        _add_directory_entries(
            entries,
            seen,
            teacher,
            target="work",
            relative_root="transformer-model/teacher-checkpoint",
        )

    if not entries:
        raise SystemExit(
            f"error: no corpus or checkpoint files found under {work_dir}; "
            "run `fetch-public` (or `curate`/`augment`/`prune`) on macOS first"
        )

    manifest = {
        "schemaVersion": BUNDLE_SCHEMA_VERSION,
        "kind": INPUT_BUNDLE_KIND,
        "createdUTC": utc_now(),
        "taxonomySHA256": taxonomy_sha256(repo_root),
        "includesPrivateRemote": bool(private_included),
        "privateItems": private_included,
        "totalBytes": sum(record["byteCount"] for _, record in entries),
        "fileCount": len(entries),
        "files": [record for _, record in entries],
    }
    return _write_bundle_archive(out_path, manifest, entries)


def pack_output_bundle(
    *,
    repo_root: Path,
    work_dir: Path,
    out_path: Path,
    include_teacher: bool = False,
    include_training_state: bool = False,
) -> dict[str, Any]:
    """Pack Colab training outputs (checkpoints, reports, optional Core ML) for Mac import."""
    entries: list[tuple[Path, dict[str, Any]]] = []
    seen: set[str] = set()

    for rel in OUTPUT_WORK_FILES:
        candidate = work_dir / rel
        if candidate.is_file():
            _add_file_entry(entries, seen, candidate, target="work", relative_path=rel)

    for rel_dir in OUTPUT_WORK_DIRS:
        candidate_dir = work_dir / rel_dir
        if candidate_dir.is_dir():
            _add_directory_entries(entries, seen, candidate_dir, target="work", relative_root=rel_dir)

    if include_teacher:
        teacher_dir = work_dir / "transformer-model/teacher-checkpoint"
        if teacher_dir.is_dir():
            _add_directory_entries(
                entries,
                seen,
                teacher_dir,
                target="work",
                relative_root="transformer-model/teacher-checkpoint",
            )

    if include_training_state:
        for state_name in (
            "transformer-model/training-state.pt",
            "transformer-model/distill-state.pt",
        ):
            state_path = work_dir / state_name
            if state_path.is_file():
                _add_file_entry(entries, seen, state_path, target="work", relative_path=state_name)

    has_model_artifact = any(
        record["relativePath"].startswith(("transformer-model/", "pii-model/"))
        for _, record in entries
    )
    if not has_model_artifact:
        raise SystemExit(
            f"error: no trained transformer or PII artifacts found under {work_dir}; "
            "run train-transformer, distill-transformer, finetune, or train-pii first"
        )

    manifest = {
        "schemaVersion": BUNDLE_SCHEMA_VERSION,
        "kind": OUTPUT_BUNDLE_KIND,
        "createdUTC": utc_now(),
        "taxonomySHA256": taxonomy_sha256(repo_root),
        "hasTransformerCheckpoint": (work_dir / "transformer-model/checkpoint/config.json").is_file(),
        "hasTransformerCoreML": (work_dir / "transformer-model/SiftSignalModel.mlpackage").is_dir(),
        "hasPIICheckpoint": (work_dir / "pii-model/checkpoint/pii-checkpoint-metadata.json").is_file(),
        "hasPIICoreML": (work_dir / "pii-model/SiftPIIDetector.mlpackage").is_dir(),
        "hasTrainingCorpus": (work_dir / "train.ndjson").is_file(),
        "totalBytes": sum(record["byteCount"] for _, record in entries),
        "fileCount": len(entries),
        "files": [record for _, record in entries],
    }
    return _write_bundle_archive(out_path, manifest, entries)


def extract_verified_bundle(
    *,
    bundle_path: Path,
    expected_kind: str,
    repo_root: Path,
    work_dir: Path,
    allow_taxonomy_mismatch: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Extract and SHA-256 verify a Mac <-> Colab bundle."""
    bundle_path = bundle_path.expanduser().resolve()
    if not bundle_path.is_file():
        raise SystemExit(f"error: bundle does not exist: {bundle_path}")

    with tarfile.open(bundle_path, mode="r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}
        for name, member in members.items():
            _validate_archive_path(name)
            if not member.isfile():
                raise ValueError(f"unsupported non-file entry in bundle: {name!r}")
        if MANIFEST_ARCHIVE_PATH not in members:
            raise SystemExit(f"error: bundle is missing {MANIFEST_ARCHIVE_PATH}: {bundle_path}")

        manifest_stream = archive.extractfile(members[MANIFEST_ARCHIVE_PATH])
        assert manifest_stream is not None
        manifest = json.loads(manifest_stream.read().decode("utf-8"))

        if manifest.get("schemaVersion") != BUNDLE_SCHEMA_VERSION or manifest.get("kind") != expected_kind:
            raise SystemExit(
                f"error: unexpected bundle kind/schema: got kind={manifest.get('kind')!r} "
                f"schema={manifest.get('schemaVersion')!r}, expected {expected_kind!r}"
            )

        current_taxonomy = taxonomy_sha256(repo_root)
        if not allow_taxonomy_mismatch and manifest.get("taxonomySHA256") != current_taxonomy:
            raise SystemExit(
                "error: bundle taxonomySHA256 does not match this checkout's packages/taxonomy/taxonomy.json; "
                "sync git revisions or pass --allow-taxonomy-mismatch"
            )

        planned: list[tuple[dict[str, Any], Path]] = []
        manifest_archive_paths: set[str] = {MANIFEST_ARCHIVE_PATH}
        for record in manifest.get("files", []):
            archive_path = _validate_archive_path(str(record["archivePath"])).as_posix()
            manifest_archive_paths.add(archive_path)
            if archive_path not in members:
                raise SystemExit(f"error: bundle is missing manifest file: {archive_path}")
            target = record.get("target")
            rel = _validate_archive_path(str(record["relativePath"]))
            if target == "work":
                destination = (work_dir / rel).resolve()
                if not destination.is_relative_to(work_dir.resolve()):
                    raise ValueError(f"destination escapes work_dir: {destination}")
            elif target == "repo-local":
                if expected_kind != INPUT_BUNDLE_KIND:
                    raise ValueError("output bundles cannot write repo-local files")
                safe_rel = _validate_repo_local_path(rel.as_posix())
                destination = (repo_root / safe_rel).resolve()
                if not destination.is_relative_to(repo_root.resolve()):
                    raise ValueError(f"destination escapes repo_root: {destination}")
            else:
                raise ValueError(f"unsupported bundle target: {target!r}")
            planned.append((record, destination))

        unexpected = set(members) - manifest_archive_paths
        if unexpected:
            raise SystemExit(f"error: bundle contains unmanifested files: {', '.join(sorted(unexpected))}")

        if not force:
            collisions = [
                dest
                for _, dest in planned
                if dest.exists() and dest.name in ("config.json", "model.safetensors", "pii-checkpoint-metadata.json")
            ]
            if collisions:
                raise SystemExit(
                    "error: destination already contains checkpoint artifacts "
                    f"(e.g. {collisions[0]}); pass --force or a fresh --work-dir"
                )

        work_dir.mkdir(parents=True, exist_ok=True)
        for record, destination in planned:
            destination.parent.mkdir(parents=True, exist_ok=True)
            stream = archive.extractfile(members[record["archivePath"]])
            assert stream is not None
            temp_dest = destination.with_suffix(destination.suffix + ".tmp")
            with temp_dest.open("wb") as handle:
                shutil.copyfileobj(stream, handle)
            actual_sha = sha256_file(temp_dest)
            actual_size = temp_dest.stat().st_size
            if actual_sha != record["sha256"] or actual_size != int(record["byteCount"]):
                temp_dest.unlink(missing_ok=True)
                raise SystemExit(
                    f"error: checksum mismatch for {record['archivePath']}: "
                    f"expected {record['sha256']} ({record['byteCount']} bytes), "
                    f"got {actual_sha} ({actual_size} bytes)"
                )
            temp_dest.replace(destination)

    return manifest
