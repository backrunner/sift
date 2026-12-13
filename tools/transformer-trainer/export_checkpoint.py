#!/usr/bin/env python3
"""Export a saved Sift Signal PyTorch checkpoint to Core ML and release manifest v2.

Designed for the Mac <-> Colab split workflow: train or distill on a Colab GPU
with ``--skip-export`` to produce a standard Hugging Face checkpoint plus
``tuning-summary.json`` or ``distillation-summary.json``, then run this script
on macOS (or Linux with ``coremltools``) to produce ``SiftSignalModel.mlpackage``,
``SiftSignalModel.tokenizer.siftbpe``, and ``SiftSignalModel.manifest.json``
ready for ``quantize-transformer`` and Swift validation.
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distill_mmbert import checkpoint_labels, runtime_validation_metrics, taxonomy_labels
from model_contract import MODEL_ABI_V1, model_labels
from train_mmbert import (
    DEFAULT_BACKBONE,
    directory_sha256,
    export_coreml,
    file_sha256,
    locate_repo_root,
    remote_artifacts,
    tokenizer_kind,
    write_tokenizer_artifact,
)


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--checkpoint", type=Path, required=True, help="saved Hugging Face checkpoint directory")
    parser.add_argument("--out", type=Path, default=None, help="output directory (default: checkpoint parent)")
    parser.add_argument(
        "--summary",
        type=Path,
        default=None,
        help="tuning-summary.json or distillation-summary.json (auto-discovered beside checkpoint when omitted)",
    )
    parser.add_argument("--taxonomy", type=Path, default=None, help="taxonomy.json (default: repository taxonomy)")
    parser.add_argument("--model-name", default="SiftSignalModel")
    parser.add_argument("--version", default=None, help="model version (defaults to summary version)")
    parser.add_argument("--backbone", default=None, help=f"backbone metadata (defaults to summary or {DEFAULT_BACKBONE})")
    parser.add_argument(
        "--languages",
        default=None,
        help="comma-separated language tags (defaults to summary or standard 12-language set)",
    )
    parser.add_argument("--max-length", type=int, default=None, help="fixed token length exported to Core ML")
    parser.add_argument("--quantize", choices=["fp16", "int8"], default="fp16")
    parser.add_argument("--quantization-profile", default=None)
    parser.add_argument("--release-sequence", type=int, default=4)
    parser.add_argument("--model-abi", default=MODEL_ABI_V1)
    parser.add_argument("--minimum-app-build", type=int, default=19)
    parser.add_argument("--maximum-app-build", type=int, default=2_147_483_647)
    return parser.parse_args(argv)


def discover_summary(checkpoint: Path, explicit: Path | None) -> tuple[Path | None, dict[str, Any]]:
    if explicit is not None:
        resolved = explicit.expanduser().resolve()
        if not resolved.is_file():
            raise SystemExit(f"error: summary file does not exist: {resolved}")
        return resolved, json.loads(resolved.read_text(encoding="utf-8"))
    for name in ("distillation-summary.json", "tuning-summary.json"):
        candidate = checkpoint.parent / name
        if candidate.is_file():
            return candidate, json.loads(candidate.read_text(encoding="utf-8"))
    return None, {}


def extract_distillation_provenance(summary: dict[str, Any], actual_layers: int | None = None) -> dict[str, Any] | None:
    if summary.get("algorithm") != "teacher-student-distillation":
        return None
    hyperparameters = summary.get("hyperparameters") or {}
    teacher_sha = summary.get("teacherCheckpointSHA256")
    teacher_layers = summary.get("teacherLayers")
    student_layers = summary.get("studentLayers")
    temperature = hyperparameters.get("temperature", summary.get("temperature"))
    alpha = hyperparameters.get("distillAlpha", summary.get("distillAlpha"))
    if (
        not isinstance(teacher_sha, str)
        or not teacher_sha
        or not isinstance(teacher_layers, int)
        or not isinstance(student_layers, int)
        or temperature is None
        or alpha is None
    ):
        raise ValueError("distillation-summary.json is missing required teacher/student provenance fields")
    if actual_layers is not None and actual_layers != student_layers:
        raise ValueError(
            f"checkpoint layer count ({actual_layers}) does not match distillation-summary studentLayers ({student_layers})"
        )
    return {
        "teacherCheckpointSHA256": teacher_sha,
        "teacherLayers": teacher_layers,
        "studentLayers": student_layers,
        "temperature": float(temperature),
        "distillAlpha": float(alpha),
    }


def build_manifest(
    *,
    labels: list[str],
    summary: dict[str, Any],
    version: str,
    backbone: str,
    languages: list[str],
    max_length: int,
    quantize: str,
    quantization_profile: str,
    release_sequence: int,
    model_abi: str,
    minimum_app_build: int,
    maximum_app_build: int,
    do_lower_case: bool,
    tokenizer_kind_name: str,
    tokenizer_artifact: str,
    model_artifact: str,
    package_sha256: str,
    taxonomy_sha256: str,
    tokenizer_sha256: str,
    downloadable_artifacts: list[dict[str, Any]],
    actual_layers: int | None = None,
) -> dict[str, Any]:
    distillation = extract_distillation_provenance(summary, actual_layers=actual_layers)
    algorithm = "teacher-student-distillation" if distillation is not None else str(
        summary.get("algorithm") or "supervised-sequence-classification"
    )
    trained_at = str(
        summary.get("trainedAt")
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    )
    test_accuracy = summary.get("testAccuracy")
    manifest: dict[str, Any] = {
        "schemaVersion": 2,
        "releaseSequence": release_sequence,
        "modelABI": model_abi,
        "minimumAppBuild": minimum_app_build,
        "maximumAppBuild": maximum_app_build,
        "minimumOSVersion": "18.0",
        "runtimeProfile": {
            "computeUnits": "cpuOnly",
            "modelType": "mlProgram",
            "inferenceBudgetMilliseconds": 500,
            "computePrecision": "float32",
        },
        "quantizationProfile": {
            "identifier": quantization_profile,
            "weightBits": 16 if quantize == "fp16" else 8,
            "activationBits": 32,
            "method": "baseline" if quantize == "fp16" else "ptq",
            "granularity": "per-tensor" if quantize == "fp16" else "per-channel",
        },
        "validationMetrics": runtime_validation_metrics(test_accuracy),
        "version": version,
        "trainedAt": trained_at,
        "algorithm": algorithm,
        "backbone": backbone,
        "languages": languages,
        "labels": labels,
        "maxSequenceLength": max_length,
        "doLowerCase": do_lower_case,
        "tokenizerKind": tokenizer_kind_name,
        "tokenizerArtifact": tokenizer_artifact,
        "modelArtifact": model_artifact,
        "sha256": package_sha256,
        "taxonomyHash": taxonomy_sha256,
        "tokenizerSHA256": tokenizer_sha256,
        "remoteArtifacts": downloadable_artifacts,
        "downloadBytes": sum(int(item["byteCount"]) for item in downloadable_artifacts),
        "validationAccuracy": float(summary.get("validationAccuracy") or 0.0),
        "trainingCount": int(summary.get("trainingCount") or 0),
        "validationCount": int(summary.get("validationCount") or 0),
    }
    if distillation is not None:
        manifest["distillation"] = distillation
    if test_accuracy is not None:
        manifest["testAccuracy"] = float(test_accuracy)
    if summary.get("testCount") is not None:
        manifest["testCount"] = int(summary["testCount"])
    if isinstance(summary.get("trainingParameters"), dict):
        manifest["trainingParameters"] = summary["trainingParameters"]
    return manifest


def export_checkpoint(arguments: argparse.Namespace) -> dict[str, Any]:
    checkpoint = arguments.checkpoint.expanduser().resolve()
    if not checkpoint.is_dir():
        raise SystemExit(f"error: checkpoint directory does not exist: {checkpoint}")
    out = (arguments.out.expanduser().resolve() if arguments.out else checkpoint.parent)
    summary_path, summary = discover_summary(checkpoint, arguments.summary)

    repo_root = locate_repo_root()
    taxonomy_path = (
        arguments.taxonomy.expanduser().resolve()
        if arguments.taxonomy is not None
        else repo_root / "packages/taxonomy/taxonomy.json"
    )
    if not taxonomy_path.is_file():
        raise SystemExit(f"error: taxonomy file does not exist: {taxonomy_path}")

    labels = checkpoint_labels(checkpoint)
    expected_labels = model_labels(taxonomy_labels(taxonomy_path))
    if set(labels) != expected_labels:
        missing = sorted(expected_labels - set(labels))
        extra = sorted(set(labels) - expected_labels)
        raise SystemExit(
            "error: checkpoint labels do not match taxonomy contract; "
            f"missing={missing or 'none'} extra={extra or 'none'}"
        )
    if summary.get("labels") and list(summary["labels"]) != labels:
        raise SystemExit("error: summary labels do not match checkpoint id2label mapping")

    taxonomy_sha = file_sha256(taxonomy_path)
    summary_taxonomy_sha = summary.get("taxonomySHA256")
    if summary_taxonomy_sha and summary_taxonomy_sha != taxonomy_sha:
        raise SystemExit(
            "error: summary taxonomySHA256 does not match the selected taxonomy; "
            "pass matching --taxonomy or retrain against the current taxonomy"
        )

    version = arguments.version or summary.get("version") or "signal-v1"
    backbone = arguments.backbone or summary.get("backbone") or DEFAULT_BACKBONE
    if arguments.languages:
        languages = [item.strip() for item in arguments.languages.split(",") if item.strip()]
    elif isinstance(summary.get("languages"), list) and summary["languages"]:
        languages = [str(item) for item in summary["languages"]]
    else:
        languages = ["zh", "en", "es", "pt", "fr", "de", "ru", "ja", "ko", "id", "vi", "th"]

    hyperparameters = summary.get("hyperparameters") or {}
    max_length = int(
        arguments.max_length
        or summary.get("maxSequenceLength")
        or hyperparameters.get("maxLength")
        or 96
    )
    quantization_profile = arguments.quantization_profile or (
        "fp32-baseline" if arguments.quantize == "fp16" else "w8a32-channel-ptq"
    )

    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(checkpoint, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(checkpoint, local_files_only=True)
    actual_layers = int(getattr(model.config, "num_hidden_layers", 0)) or None

    # Validate provenance before spending time on Core ML tracing/conversion.
    try:
        extract_distillation_provenance(summary, actual_layers=actual_layers)
    except ValueError as error:
        raise SystemExit(f"error: {error}") from error

    out.mkdir(parents=True, exist_ok=True)
    package_path = out / f"{arguments.model_name}.mlpackage"
    if package_path.exists():
        shutil.rmtree(package_path)

    mlmodel = export_coreml(model, labels, max_length, arguments.quantize)
    mlmodel.save(str(package_path))

    tokenizer_path = write_tokenizer_artifact(tokenizer, out, arguments.model_name)
    downloadable_artifacts = remote_artifacts([package_path, tokenizer_path], out)
    manifest = build_manifest(
        labels=labels,
        summary=summary,
        version=version,
        backbone=backbone,
        languages=languages,
        max_length=max_length,
        quantize=arguments.quantize,
        quantization_profile=quantization_profile,
        release_sequence=arguments.release_sequence,
        model_abi=arguments.model_abi,
        minimum_app_build=arguments.minimum_app_build,
        maximum_app_build=arguments.maximum_app_build,
        do_lower_case=bool(getattr(tokenizer, "do_lower_case", False)),
        tokenizer_kind_name=tokenizer_kind(tokenizer),
        tokenizer_artifact=tokenizer_path.name,
        model_artifact=package_path.name,
        package_sha256=directory_sha256(package_path),
        taxonomy_sha256=taxonomy_sha,
        tokenizer_sha256=file_sha256(tokenizer_path),
        downloadable_artifacts=downloadable_artifacts,
        actual_layers=actual_layers,
    )
    manifest_path = out / f"{arguments.model_name}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if summary_path is not None:
        print(f"summary: {summary_path}")
    print(f"model: {package_path}")
    print(f"tokenizer: {tokenizer_path}")
    print(f"manifest: {manifest_path}")
    return manifest


def main(argv: list[str] | None = None) -> None:
    export_checkpoint(parse_arguments(argv))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
