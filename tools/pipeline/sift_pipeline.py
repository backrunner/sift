#!/usr/bin/env python3
"""Sift end-to-end training pipeline.

One command drives the whole flow — dataset download/refresh, CloudKit sample
export, quality curation + coverage audit, both model trainings (with optional
checkpoint resume), and Core ML installation into the iOS app:

    python3 tools/pipeline/sift_pipeline.py all --install-ios \
        --version-classic NEW_VERSION \
        --classic-baseline-model /path/to/published/SiftSMSClassifier.mlmodel

Stages (run individually with `--only`, or drop some with `--skip`):

  fetch-public       multilingual synthetic seed rows + public SMS datasets (macOS)
                     (swift run SiftAppleTrainer --build-public-corpus)
  fetch-remote       opt-in user samples from the CloudKit public database
                     (pnpm export:training; skipped politely without creds)
  curate             merge + quality-filter + placeholder rehydration +
                     dedupe + optional embedding label-noise filter
                     (curate_dataset.py), then coverage audit
  augment            add versioned, leak-free semantic and boundary variants
                     with per-label diversity caps
  prune              remove high-similarity same-label/language repetitions
                     while preserving reviewed boundaries and provenance
  train-classic      Create ML model (macOS; swift run SiftAppleTrainer --input …)
  train-transformer  mmBERT teacher fine-tuning (macOS or Colab GPU)
  distill-transformer  release-qualified 12-layer student from the teacher checkpoint
  export-transformer export a saved PyTorch checkpoint to Core ML (.mlpackage + manifest)
  quantize-transformer  build every configured W8/W4 candidate and run the
                     external holdout/action evaluation (macOS)
  select-transformer  select only a candidate with device evidence and all
                     quality gates; writes selected-candidate.json
  finetune           incremental update: resume the latest transformer
                     checkpoint on the freshly curated corpus with a low
                     learning rate instead of retraining from scratch
  train-pii          optional Core ML PII redaction model (macOS or Colab GPU)
  export-pii         export a saved PII checkpoint to Core ML with install gates
  colab-all          run Colab GPU stages (curate -> augment -> prune -> train -> distill)
  colab-pack         pack Mac corpus/checkpoint into a SHA-256 verified Colab input bundle
  colab-unpack       unpack and verify a Colab input bundle into --work-dir
  colab-export-bundle  pack Colab checkpoints and reports into a verified output bundle
  colab-import       import and verify a Colab output bundle on Mac

Everything lands under build/pipeline/ (or --work-dir / SIFT_PIPELINE_WORK_DIR,
e.g. Google Drive in Colab). The pipeline is deterministic given the same inputs
and seeds, and each stage validates its own inputs so a failed stage can be
re-run in isolation.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from classic_gate import require_non_regression
from colab_sync import (
    INPUT_BUNDLE_KIND,
    OUTPUT_BUNDLE_KIND,
    extract_verified_bundle,
    pack_input_bundle,
    pack_output_bundle,
)

STAGES = ["fetch-public", "fetch-remote", "curate", "augment", "prune", "train-classic", "train-transformer", "distill-transformer", "quantize-transformer"]
COLAB_STAGES = ["curate", "augment", "prune", "train-transformer", "distill-transformer"]
EXTRA_COMMANDS = (
    "select-transformer",
    "finetune",
    "train-signal-approved",
    "export-transformer",
    "train-pii",
    "export-pii",
    "colab-all",
    "colab-pack",
    "colab-unpack",
    "colab-export-bundle",
    "colab-import",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
APPLE_TRAINER = REPO_ROOT / "tools/apple-trainer"
TRANSFORMER_TRAINER = REPO_ROOT / "tools/transformer-trainer"
PII_TRAINER = REPO_ROOT / "tools/pii-trainer"
PIPELINE_DIR = REPO_ROOT / "build/pipeline"

PUBLIC_CORPUS = PIPELINE_DIR / "public-corpus.ndjson"
REMOTE_CORPUS = PIPELINE_DIR / "remote-training.ndjson"
TRAIN_SET = PIPELINE_DIR / "train.ndjson"
UNPRUNED_TRAIN_SET = PIPELINE_DIR / "train.augmented.ndjson"
CURATED_SET = PIPELINE_DIR / "train.curated.ndjson"
REJECTED_SET = PIPELINE_DIR / "rejected.ndjson"
CURATION_REPORT = PIPELINE_DIR / "curation-report.json"
AUGMENTATION_REPORT = PIPELINE_DIR / "augmentation-report.json"
PRUNING_REPORT = PIPELINE_DIR / "pruning-report.json"
PRUNING_REJECTED_SET = PIPELINE_DIR / "pruning-rejected.ndjson"
CONVERSATION_TRAIN_SET = PIPELINE_DIR / "conversation-training.ndjson"
CLASSIC_OUT = PIPELINE_DIR / "apple-model"
TRANSFORMER_OUT = PIPELINE_DIR / "transformer-model"
PII_OUT = PIPELINE_DIR / "pii-model"
PROMOTION_TEST_SET = APPLE_TRAINER / "Evaluation" / "promotion-regressions.ndjson"
CLASSIFICATION_TEST_SET = APPLE_TRAINER / "Evaluation" / "classification-regressions.ndjson"
BILLING_CARD_TEST_SET = APPLE_TRAINER / "Evaluation" / "billing-card-regressions.ndjson"
CONVERSATION_TEST_SET = TRANSFORMER_TRAINER / "Evaluation" / "conversation-regressions.ndjson"
FEIZHU_TEST_SET = APPLE_TRAINER / "Evaluation" / "feizhu-boundary.ndjson"
CRUISE_TICKETING_TEST_SET = APPLE_TRAINER / "Evaluation" / "cruise-ticketing-boundary.ndjson"
GENERALIZATION_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-blind-v1.ndjson"
GENERALIZATION_ACCEPTANCE_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v1.ndjson"
GENERALIZATION_ACCEPTANCE_V2_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v2.ndjson"
GENERALIZATION_ACCEPTANCE_V3_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v3.ndjson"
GENERALIZATION_ACCEPTANCE_V4_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v4.ndjson"
GENERALIZATION_ACCEPTANCE_V5_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v5.ndjson"
GENERALIZATION_ACCEPTANCE_V6_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v6.ndjson"
GENERALIZATION_ACCEPTANCE_V7_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v7.ndjson"
GENERALIZATION_ACCEPTANCE_V8_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v8.ndjson"
GENERALIZATION_ACCEPTANCE_V9_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v9.ndjson"
GENERALIZATION_ACCEPTANCE_V10_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v10.ndjson"
GENERALIZATION_ACCEPTANCE_V11_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v11.ndjson"
GENERALIZATION_ACCEPTANCE_V12_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v12.ndjson"
GENERALIZATION_ACCEPTANCE_V13_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v13.ndjson"
GENERALIZATION_ACCEPTANCE_V14_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v14.ndjson"
GENERALIZATION_ACCEPTANCE_V15_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v15.ndjson"
GENERALIZATION_ACCEPTANCE_V16_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v16.ndjson"
GENERALIZATION_ACCEPTANCE_V17_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v17.ndjson"
GENERALIZATION_ACCEPTANCE_V18_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v18.ndjson"
GENERALIZATION_ACCEPTANCE_V19_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v19.ndjson"
GENERALIZATION_ACCEPTANCE_V20_TEST_SET = APPLE_TRAINER / "Evaluation" / "generalization-acceptance-v20.ndjson"
CLOUDKIT_SERVICE_TEST_SET = APPLE_TRAINER / "Evaluation" / "cloudkit-service-v1.ndjson"
TRAINING_SUPPLEMENTS = (
    APPLE_TRAINER / "Training" / "feizhu-boundary-supplement.ndjson",
    APPLE_TRAINER / "Training" / "feizhu-promotion-supplement.ndjson",
    APPLE_TRAINER / "Training" / "cruise-ticketing-supplement.ndjson",
    APPLE_TRAINER / "Training" / "cloud-service-expiry-supplement.ndjson",
    APPLE_TRAINER / "Training" / "model-generalization-v27-supplement.ndjson",
    APPLE_TRAINER / "Training" / "acceptance-v1-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "advance-fee-boundary-v2-supplement.ndjson",
    APPLE_TRAINER / "Training" / "cloud-expiry-boundary-v2-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v2-v3-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v4-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v4-targeted-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v5-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v6-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v7-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v8-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v8-r2-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v9-regression-variants.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v10-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v11-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v12-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v13-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v14-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "generalization-v16-regression-supplement.ndjson",
    APPLE_TRAINER / "Training" / "travel-credential-boundary-v17-supplement.ndjson",
    APPLE_TRAINER / "Training" / "travel-trust-boundary-v18-supplement.ndjson",
    APPLE_TRAINER / "Training" / "operational-confidence-boundary-v20-supplement.ndjson",
)
TRACKED_BOUNDARY_AUGMENTATION_CONFIGS = (
    APPLE_TRAINER / "Training" / "generalization-v48-hard-boundaries.json",
    APPLE_TRAINER / "Training" / "generalization-v49-hard-boundaries.json",
    APPLE_TRAINER / "Training" / "generalization-v50-digital-fulfillment.json",
)
LOCAL_BOUNDARY_AUGMENTATION_CONFIGS = (
    APPLE_TRAINER / "Training" / "cloudkit-v58-reviewed-classic.json",
)
BOUNDARY_AUGMENTATION_CONFIGS = TRACKED_BOUNDARY_AUGMENTATION_CONFIGS + LOCAL_BOUNDARY_AUGMENTATION_CONFIGS


@dataclass(frozen=True)
class PipelinePaths:
    pipeline_dir: Path
    public_corpus: Path
    remote_corpus: Path
    train_set: Path
    unpruned_train_set: Path
    curated_set: Path
    rejected_set: Path
    curation_report: Path
    augmentation_report: Path
    pruning_report: Path
    pruning_rejected_set: Path
    conversation_train_set: Path
    classic_out: Path
    transformer_out: Path
    pii_out: Path


def resolve_paths(arguments: argparse.Namespace) -> PipelinePaths:
    work_dir = getattr(arguments, "work_dir", None)
    if work_dir is None:
        env_work_dir = os.environ.get("SIFT_PIPELINE_WORK_DIR", "").strip()
        work_dir = Path(env_work_dir) if env_work_dir else None
    if work_dir is None:
        return PipelinePaths(
            pipeline_dir=PIPELINE_DIR,
            public_corpus=PUBLIC_CORPUS,
            remote_corpus=REMOTE_CORPUS,
            train_set=TRAIN_SET,
            unpruned_train_set=UNPRUNED_TRAIN_SET,
            curated_set=CURATED_SET,
            rejected_set=REJECTED_SET,
            curation_report=CURATION_REPORT,
            augmentation_report=AUGMENTATION_REPORT,
            pruning_report=PRUNING_REPORT,
            pruning_rejected_set=PRUNING_REJECTED_SET,
            conversation_train_set=CONVERSATION_TRAIN_SET,
            classic_out=CLASSIC_OUT,
            transformer_out=TRANSFORMER_OUT,
            pii_out=PII_OUT,
        )
    base = work_dir.expanduser().resolve()
    return PipelinePaths(
        pipeline_dir=base,
        public_corpus=base / "public-corpus.ndjson",
        remote_corpus=base / "remote-training.ndjson",
        train_set=base / "train.ndjson",
        unpruned_train_set=base / "train.augmented.ndjson",
        curated_set=base / "train.curated.ndjson",
        rejected_set=base / "rejected.ndjson",
        curation_report=base / "curation-report.json",
        augmentation_report=base / "augmentation-report.json",
        pruning_report=base / "pruning-report.json",
        pruning_rejected_set=base / "pruning-rejected.ndjson",
        conversation_train_set=base / "conversation-training.ndjson",
        classic_out=base / "apple-model",
        transformer_out=base / "transformer-model",
        pii_out=base / "pii-model",
    )


def default_boundary_augmentation_configs() -> list[Path]:
    return [
        *TRACKED_BOUNDARY_AUGMENTATION_CONFIGS,
        *(path for path in LOCAL_BOUNDARY_AUGMENTATION_CONFIGS if path.exists()),
    ]


def is_colab_environment() -> bool:
    if any(os.environ.get(var) for var in ("COLAB_RELEASE_TAG", "COLAB_GPU", "COLAB_JUPYTER_IP")):
        return True
    return Path("/content").is_dir() and importlib.util.find_spec("google.colab") is not None


def ml_runner_prefix(arguments: argparse.Namespace) -> list[str]:
    runner = getattr(arguments, "runner", "auto")
    explicit_python = getattr(arguments, "python", None)
    if explicit_python:
        if runner == "uv":
            raise SystemExit("error: --python cannot combine with --runner uv")
        return [str(explicit_python)]
    if runner == "python":
        return [sys.executable]
    if runner == "uv":
        require_tool("uv", "Install uv (https://docs.astral.sh/uv), or pass --runner python.")
        return ["uv", "run"]
    if is_colab_environment():
        return [sys.executable]
    require_tool("uv", "Install uv (https://docs.astral.sh/uv), or pass --runner python.")
    return ["uv", "run"]


def should_skip_export(arguments: argparse.Namespace) -> bool:
    if getattr(arguments, "export_coreml", False):
        return False
    if getattr(arguments, "skip_export", False):
        return True
    return is_colab_environment()


def require_macos(stage: str, hint: str) -> None:
    if sys.platform != "darwin":
        raise SystemExit(f"error: stage `{stage}` requires macOS (current platform: {sys.platform}). {hint}")


def format_display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def holdout_test_sets() -> tuple[Path, ...]:
    listed = (
        CLASSIFICATION_TEST_SET,
        PROMOTION_TEST_SET,
        BILLING_CARD_TEST_SET,
        CONVERSATION_TEST_SET,
        FEIZHU_TEST_SET,
        CRUISE_TICKETING_TEST_SET,
        GENERALIZATION_TEST_SET,
        GENERALIZATION_ACCEPTANCE_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V2_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V3_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V4_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V5_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V6_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V7_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V8_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V9_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V10_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V11_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V12_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V13_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V14_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V15_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V16_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V17_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V18_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V19_TEST_SET,
        GENERALIZATION_ACCEPTANCE_V20_TEST_SET,
    )
    # Derived from submitted samples, so it stays out of the public repository.
    return listed + tuple(path for path in (CLOUDKIT_SERVICE_TEST_SET,) if path.exists())


def parse_arguments(raw_arguments: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="all", choices=["all", *STAGES, *EXTRA_COMMANDS], help="stage to run (default all)")
    parser.add_argument('--signal-study-profile',type=Path,default=None,
                        help='Explicit reviewed research profile; retired historical inputs are not a default')
    parser.add_argument('--signal-study-out',type=Path,default=PIPELINE_DIR/'signal-approved-study',
                        help='fresh output directory for the frozen approved Signal research profile')
    parser.add_argument('--signal-resume-state',type=Path,default=None,
                        help='epoch-boundary optimizer/scheduler/RNG state for the identical approved plan')
    parser.add_argument("--skip", default="", help=f"comma-separated stages to skip out of: {','.join(STAGES)}")
    parser.add_argument("--only", default="", help="comma-separated stages to run (overrides command/--skip)")

    runtime = parser.add_argument_group("runtime & colab")
    runtime.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="pipeline artifact directory (defaults to build/pipeline or $SIFT_PIPELINE_WORK_DIR; point to Google Drive on Colab)",
    )
    runtime.add_argument(
        "--runner",
        choices=["auto", "uv", "python"],
        default="auto",
        help="ML Python runner: auto picks sys.executable on Colab and `uv run` locally",
    )
    runtime.add_argument(
        "--python",
        default=None,
        help="explicit Python executable for ML stages (implies non-uv execution)",
    )
    runtime.add_argument(
        "--amp",
        choices=["off", "auto", "bf16", "fp16"],
        default="off",
        help="CUDA mixed precision for transformer/distillation/PII stages (recommended: auto on Colab GPU)",
    )
    export_group = runtime.add_mutually_exclusive_group()
    export_group.add_argument(
        "--skip-export",
        action="store_true",
        help="train PyTorch checkpoints only without Core ML export (default inside Colab)",
    )
    export_group.add_argument(
        "--export-coreml",
        action="store_true",
        help="force Core ML export even when running inside Colab",
    )
    runtime.add_argument(
        "--auto-resume",
        action="store_true",
        help="persist epoch-boundary state under --work-dir and auto-resume after Colab disconnects",
    )
    runtime.add_argument(
        "--checkpoint",
        type=Path,
        default=None,
        help="explicit checkpoint directory for export-transformer or export-pii",
    )
    runtime.add_argument("--bundle", type=Path, default=None, help="bundle .tar.gz path for colab-pack/unpack/export-bundle/import")
    runtime.add_argument(
        "--include-private-remote",
        action="store_true",
        help="opt-in for colab-pack: include remote-training.ndjson and local cloudkit-* configs/holdouts",
    )
    runtime.add_argument(
        "--include-checkpoint",
        type=Path,
        default=None,
        help="optional seed checkpoint directory to pack into a Colab input bundle",
    )
    runtime.add_argument(
        "--include-teacher-checkpoint",
        type=Path,
        default=None,
        help="optional teacher checkpoint directory to pack into a Colab input bundle",
    )
    runtime.add_argument(
        "--include-teacher",
        action="store_true",
        help="include transformer-model/teacher-checkpoint in colab-export-bundle",
    )
    runtime.add_argument(
        "--include-training-state",
        action="store_true",
        help="include training-state.pt / distill-state.pt in colab-export-bundle",
    )
    runtime.add_argument("--allow-taxonomy-mismatch", action="store_true", help="allow unpacking/importing a bundle with a different taxonomy hash")
    runtime.add_argument("--force", action="store_true", help="allow overwriting existing checkpoints during colab-unpack/colab-import")

    corpus = parser.add_argument_group("dataset")
    corpus.add_argument("--per-label", type=int, default=80, help="Chinese synthetic rows per label")
    corpus.add_argument("--core-per-label", type=int, default=60, help="en/ja synthetic rows per label")
    corpus.add_argument("--intl-per-label", type=int, default=16, help="rows per covered label for other languages")
    corpus.add_argument("--public-per-label", type=int, default=500, help="max public-dataset rows per label")
    corpus.add_argument(
        "--public-source-policy",
        choices=["curated", "all"],
        default="curated",
        help="curated keeps sources with explicit reuse terms; all opts into undeclared-license sources",
    )
    corpus.add_argument("--seed-languages", default="all", help="seed languages passed to SiftAppleTrainer")
    corpus.add_argument("--extra-input", type=Path, action="append", default=[], help="additional NDJSON merged during curation (repeatable)")
    corpus.add_argument("--signal-review-directory", type=Path, default=None,
                        help="hash-bound reviewed Signal corpus package; used by train/distill/quantize/finetune")
    corpus.add_argument("--reviewed-public-directory", type=Path, default=None,
                        help="reviewed public package: train.ndjson, test.ndjson and import-report.json; adds its frozen holdout to every training isolation check")
    corpus.add_argument("--extra-holdout", type=Path, action="append", default=[],
                        help="additional private or source holdout, excluded at curation/augmentation and before training (repeatable)")

    remote = parser.add_argument_group("cloudkit")
    remote.add_argument("--cloudkit-env", choices=["development", "production"], default="production")
    remote.add_argument("--require-remote", action="store_true", help="fail instead of skipping when CloudKit creds are missing")

    quality = parser.add_argument_group("quality")
    quality.add_argument("--model-filter", choices=["off", "auto", "on"], default="auto", help="embedding label-noise filter during curation")
    quality.add_argument("--hard-floor", type=float, default=-0.15, help="margin below which rows always drop")
    quality.add_argument("--gray-keep", type=float, default=0.7, help="fraction of gray-zone rows kept per label")
    quality.add_argument("--min-core-rows", type=int, default=10, help="audit floor per label for zh/en/ja")
    quality.add_argument("--strict-audit", action="store_true", help="fail the pipeline on core-language coverage gaps")
    quality.add_argument("--remote-disagreement-keep", type=float, default=0.5, help="keep fraction for high-confidence CloudKit/model disagreements")
    quality.add_argument(
        "--max-rows-per-source-label-language",
        type=int,
        default=500,
        help="deterministic source diversity cap applied before model filtering (0 disables)",
    )
    quality.add_argument(
        "--augmentation-config",
        type=Path,
        default=TRANSFORMER_TRAINER / "generalization-augmentation.json",
    )
    quality.add_argument(
        "--boundary-config",
        type=Path,
        action="append",
        default=None,
        help="versioned JSON boundary configs merged during augmentation (repeatable; defaults to tracked + existing local configs)",
    )
    quality.add_argument("--max-augmented-per-label", type=int, default=120)
    quality.add_argument("--max-variants-per-row", type=int, default=1)
    quality.add_argument(
        "--semantic-prune-threshold",
        type=float,
        default=0.96,
        help="same-label/language cosine threshold for removing semantic repetitions",
    )
    quality.add_argument(
        "--cross-label-similarity-threshold",
        type=float,
        default=0.96,
        help="same-language cross-label cosine threshold that fails pruning",
    )
    quality.add_argument(
        "--min-rows-per-label-language",
        type=int,
        default=20,
        help="minimum rows preserved in each label/language bucket during pruning",
    )

    training = parser.add_argument_group("training")
    training.add_argument("--version-classic", default="maxent-generalization-v50-seed29-r32")
    training.add_argument(
        "--display-version-classic",
        default=None,
        help="short numeric version shown in the app UI for the classic model (e.g. 1.1); forwarded to the trainer's --display-version",
    )
    training.add_argument(
        "--algorithm-classic",
        choices=["maxent", "bert", "auto"],
        default="maxent",
        help="Create ML classic algorithm; maxent is the current validated default",
    )
    training.add_argument("--split-seed-classic", type=int, default=42, help="classic model holdout split seed")
    training.add_argument("--classic-training-input", type=Path, default=None, help="reviewed Classic-only corpus; isolated against all external holdouts")
    training.add_argument("--validation-fraction-classic", type=float, default=0.15, help="internal validation fraction; 0 trains on all leak-free rows")
    training.add_argument("--classic-baseline-model", type=Path, default=None, help="published Classic .mlmodel matching BuiltinModels.lock.json; required for --install-ios")
    training.add_argument("--version-transformer", default="signal-v4-generalization-v50-r32-distilled-12l")
    training.add_argument("--model-abi", default="sift-signal-v1")
    training.add_argument("--backbone", default="jhu-clsp/mmBERT-small", help="transformer backbone")
    training.add_argument("--device", choices=["auto", "cpu", "cuda", "mps"], default="auto")
    training.add_argument("--quantize", choices=["fp16", "int8"], default="int8")
    training.add_argument("--quantization-profiles", type=Path, default=TRANSFORMER_TRAINER / "quantization-profiles.json")
    training.add_argument("--release-sequence", type=int, default=4)
    training.add_argument("--minimum-app-build", type=int, default=19)
    training.add_argument("--maximum-app-build", type=int, default=2_147_483_647)
    training.add_argument("--calibration-limit", type=int, default=256)
    training.add_argument(
        "--qat-model",
        action="append",
        default=[],
        metavar="PROFILE_ID=MLPACKAGE",
        help="QAT FP16 export for a W4 fallback profile; repeat for multiple profiles",
    )
    training.add_argument(
        "--truncate-layers",
        type=int,
        default=0,
        help="encoder layers kept for experiments; 0 preserves the full model",
    )
    training.add_argument(
        "--distill-teacher-checkpoint",
        type=Path,
        default=None,
        help="teacher checkpoint for distill-transformer; defaults to transformer-model/teacher-checkpoint",
    )
    training.add_argument("--distill-temperature", type=float, default=2.0)
    training.add_argument("--distill-alpha", type=float, default=0.7)
    training.add_argument(
        "--distillation-gate",
        type=Path,
        action="append",
        default=[],
        help=(
            "gate JSON produced by check_distillation_gate.py for select-transformer; "
            "repeat for multiple candidates (auto-discovered beside quantization reports when omitted)"
        ),
    )
    training.add_argument(
        "--max-sequence-length",
        type=int,
        default=96,
        help="fixed token length exported to Core ML",
    )
    training.add_argument("--resume-from", type=Path, default=None, help="mmBERT checkpoint dir (e.g. build/pipeline/transformer-model/checkpoint)")
    training.add_argument("--learning-rate", type=float, default=None, help="supervised fine-tuning LR; finetune defaults to 1e-5")
    training.add_argument("--num-epochs", type=int, default=3)
    training.add_argument("--batch-size", type=int, default=8)
    training.add_argument("--warmup-ratio", type=float, default=0.06)
    training.add_argument(
        "--train-new-label-rows-only",
        action="store_true",
        help="on checkpoint label expansion, update only newly added classifier rows",
    )
    training.add_argument(
        "--train-label-rows",
        default="",
        help="comma-separated classifier labels to update while preserving all other output rows",
    )
    training.add_argument(
        "--boundary-loss-weight",
        type=float,
        default=1.0,
        help="loss multiplier for reviewed boundary rows without duplicating corpus samples",
    )
    training.add_argument(
        "--selected-label-loss-weight",
        type=float,
        default=1.0,
        help="positive-row loss multiplier for labels selected by --train-label-rows",
    )
    training.add_argument("--install-ios", action="store_true", help="install trained artifacts into apps/ios/GeneratedModels")

    pii = parser.add_argument_group("pii")
    pii.add_argument("--pii-version", default="pii-boundary-v9", help="version tag for train-pii / export-pii")
    pii.add_argument("--pii-backbone", default="distilbert-base-multilingual-cased")
    pii.add_argument("--pii-samples", type=int, default=20000)
    pii.add_argument("--pii-epochs", type=int, default=2)
    pii.add_argument("--pii-batch-size", type=int, default=32)
    pii.add_argument("--pii-learning-rate", type=float, default=5e-5)
    pii.add_argument("--pii-quantize", choices=["fp16", "int8"], default="int8")

    if raw_arguments is None:
        raw_arguments = sys.argv[1:]
    if raw_arguments[:1] == ["--"]:
        raw_arguments = raw_arguments[1:]
    return parser.parse_args(raw_arguments)


def run(command: list[str], cwd: Path, extra_env: dict[str, str] | None = None) -> None:
    print(f"  $ {' '.join(str(part) for part in command)}  (cwd={cwd.relative_to(REPO_ROOT)})")
    env = {**os.environ, **(extra_env or {})}
    result = subprocess.run(command, cwd=cwd, env=env)
    if result.returncode != 0:
        raise SystemExit(f"error: stage command failed with exit code {result.returncode}")


def require_tool(name: str, hint: str) -> None:
    if shutil.which(name) is None:
        raise SystemExit(f"error: `{name}` is required for this stage. {hint}")


def normalized_text(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip()


def near_duplicate_signature(text: str) -> str:
    collapsed = re.sub(r"\d+", "0", normalized_text(text).lower())
    return re.sub(r"[\W_]+", "", collapsed, flags=re.UNICODE)[:80]


def load_texts(path: Path) -> list[str]:
    texts: list[str] = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            text = normalized_text(str(json.loads(line).get("text", "")))
            if not text:
                raise SystemExit(f"error: missing text at {path}:{number}")
            texts.append(text)
    return texts


def reviewed_public_paths(arguments: argparse.Namespace) -> tuple[Path | None, tuple[Path, ...]]:
    extra = tuple(path.expanduser().resolve() for path in getattr(arguments, "extra_holdout", []))
    directory = getattr(arguments, "reviewed_public_directory", None)
    if directory is None:
        return None, extra
    directory = directory.expanduser().resolve()
    report = json.loads((directory / "import-report.json").read_text())
    manifest = Path(report["manifestPath"])
    if hashlib.sha256(manifest.read_bytes()).hexdigest() != report["manifestSHA256"]:
        raise SystemExit("error: reviewed public manifest checksum mismatch; re-import the package")
    for name, field in (("train.ndjson", "trainSHA256"), ("test.ndjson", "testSHA256")):
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != report[field]:
            raise SystemExit("error: reviewed public dataset checksum mismatch; re-import the package")
    return directory / "train.ndjson", (directory / "test.ndjson", *extra)


def require_holdout_isolation(path: Path, extra_holdouts: tuple[Path, ...] = ()) -> None:
    sys.path.insert(0, str(REPO_ROOT / "tools/transformer-trainer"))
    from sms_signatures import semantic_signature
    holdout_texts = [
        text
        for holdout_path in (*holdout_test_sets(), *extra_holdouts)
        for text in load_texts(holdout_path)
    ]
    holdout_exact = {text.lower() for text in holdout_texts}
    holdout_near = {near_duplicate_signature(text) for text in holdout_texts}
    holdout_families = {semantic_signature(text) for text in holdout_texts}
    exact_collisions = 0
    near_collisions = 0
    for text in load_texts(path):
        if text.lower() in holdout_exact:
            exact_collisions += 1
        elif (near_duplicate_signature(text) in holdout_near or
              semantic_signature(text) in holdout_families):
            near_collisions += 1
    if exact_collisions or near_collisions:
        raise SystemExit(
            "error: refusing to train on holdout-contaminated corpus: "
            f"{exact_collisions} exact and {near_collisions} near collisions; rerun the curate stage"
        )


def signal_training_set(arguments: argparse.Namespace) -> tuple[Path, tuple[Path, ...]]:
    """Use a reviewed Signal package only while corpus, decisions and holdouts match."""
    paths = resolve_paths(arguments)
    directory = getattr(arguments, "signal_review_directory", None)
    if directory is None:
        if paths.train_set.exists():
            unreviewed = ("huggingface:codesignal/sms-spam-collection",
                          "github:reportsmishing/Smishing-Dataset-IMC25",
                          "github:Cypher-Z/FBS_SMS_Dataset", "cloudkit:production")
            with paths.train_set.open() as handle:
                if any(json.loads(line).get("source", "").startswith(unreviewed)
                       for line in handle if line.strip()):
                    raise SystemExit("error: Signal corpus contains unreviewed coarse public/CloudKit labels; "
                                     "supply --signal-review-directory after content review")
        return paths.train_set, reviewed_public_paths(arguments)[1]
    report = json.loads((directory.expanduser().resolve() / "corpus-review.json").read_text())
    path = Path(report["outputPath"])
    manifest = Path(report["reviewManifestPath"])
    if (hashlib.sha256(path.read_bytes()).hexdigest() != report["outputSHA256"] or
            hashlib.sha256(manifest.read_bytes()).hexdigest() != report["manifestSHA256"]):
        raise SystemExit("error: reviewed Signal corpus/decisions changed; rerun corpus review")
    for name, expected in json.loads(manifest.read_text()).get("reviewedSourcesSHA256", {}).items():
        source = (REPO_ROOT / name).resolve()
        if not source.is_relative_to(REPO_ROOT) or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise SystemExit("error: public source review changed; rerun corpus review")
    mandatory = {str(p.resolve()) for p in holdout_test_sets()}
    if not mandatory.issubset(report["holdouts"]):
        raise SystemExit("error: reviewed Signal package omits mandatory holdouts")
    holdouts = tuple(Path(p) for p in report["holdouts"])
    if any(hashlib.sha256(p.read_bytes()).hexdigest() != report["holdouts"][str(p)] for p in holdouts):
        raise SystemExit("error: Signal holdout changed; rerun corpus review")
    return path, (*holdouts, *reviewed_public_paths(arguments)[1])


def inspect_resumable_state(state_path: Path) -> str:
    """Return 'missing', 'incomplete', or 'completed' for an epoch-boundary state file."""
    if not state_path.is_file():
        return "missing"
    try:
        import torch

        payload = torch.load(state_path, map_location="cpu", weights_only=True)
        extra = payload.get("extra") if isinstance(payload, dict) else None
        if isinstance(extra, dict) and (extra.get("stopReason") or extra.get("completed")):
            return "completed"
    except Exception:
        # If the orchestrator runs in stdlib Python while torch lives in the
        # trainer venv, fall back to assuming an existing state file is resumable.
        return "incomplete"
    return "incomplete"


def stage_fetch_public(arguments: argparse.Namespace) -> None:
    require_macos(
        "fetch-public",
        "Run `pnpm pipeline -- fetch-public` and `pnpm pipeline -- colab-pack` on macOS, then unpack on Colab.",
    )
    require_tool("swift", "Install Xcode command line tools.")
    paths = resolve_paths(arguments)
    paths.pipeline_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            "swift", "run", "-q", "SiftAppleTrainer",
            "--build-public-corpus", str(paths.public_corpus),
            "--per-label", str(arguments.per_label),
            "--core-per-label", str(arguments.core_per_label),
            "--intl-per-label", str(arguments.intl_per_label),
            "--public-per-label", str(arguments.public_per_label),
            "--public-source-policy", arguments.public_source_policy,
            "--languages", arguments.seed_languages,
        ],
        cwd=APPLE_TRAINER,
    )


def stage_fetch_remote(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    if not os.environ.get("CLOUDKIT_KEY_ID") or not os.environ.get("CLOUDKIT_PRIVATE_KEY"):
        message = "CloudKit credentials missing (CLOUDKIT_KEY_ID / CLOUDKIT_PRIVATE_KEY)"
        if arguments.require_remote:
            raise SystemExit(f"error: {message}")
        if paths.remote_corpus.exists():
            print(f"  preserving existing CloudKit export: {format_display_path(paths.remote_corpus)} ({message})")
        else:
            print(f"  skipping remote export: {message}")
        return
    require_tool("pnpm", "Install pnpm (https://pnpm.io).")
    paths.pipeline_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            "pnpm", "--filter", "@sift/cloudkit-tools", "export", "--",
            "--env", arguments.cloudkit_env,
            "--out", str(paths.remote_corpus),
        ],
        cwd=REPO_ROOT,
    )


def stage_curate(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    paths.pipeline_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            sys.executable,
            str(TRANSFORMER_TRAINER / "generate_conversation_corpus.py"),
            "--out", str(paths.conversation_train_set),
            "--holdout", str(CONVERSATION_TEST_SET),
            "--per-language", "220",
            "--seed", "42",
        ],
        cwd=REPO_ROOT,
    )
    public_input = paths.public_corpus
    reviewed_input, reviewed_holdouts = reviewed_public_paths(arguments)
    if reviewed_input is not None:
        sys.path.insert(0, str(TRANSFORMER_TRAINER))
        from import_reviewed_public import filter_coarse_rows

        report = json.loads((reviewed_input.parent / "import-report.json").read_text())
        manifest = json.loads(Path(report["manifestPath"]).read_text())
        rows = [json.loads(line) for line in paths.public_corpus.read_text().splitlines() if line.strip()]
        rows = filter_coarse_rows(rows, manifest, Path(report["sourceCache"]))
        public_input = paths.pipeline_dir / "public-corpus-reviewed.ndjson"
        public_input.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    inputs = [public_input, paths.conversation_train_set, *TRAINING_SUPPLEMENTS]
    if reviewed_input is not None:
        inputs.append(reviewed_input)
    if paths.remote_corpus.exists():
        inputs.append(paths.remote_corpus)
    inputs.extend(path.expanduser().resolve() for path in arguments.extra_input)
    existing = [path for path in inputs if path.exists()]
    if not existing:
        raise SystemExit("error: no curation inputs exist; run fetch-public or colab-unpack first")

    # The rule tier is stdlib-only; the ML runner is needed only when the
    # embedding label-noise filter may run.
    if arguments.model_filter == "off":
        runner = [sys.executable]
    else:
        runner = ml_runner_prefix(arguments)

    command = [
        *runner, "curate_dataset.py",
        "--inputs", *[str(path) for path in existing],
        "--out", str(paths.curated_set),
        "--rejected", str(paths.rejected_set),
        "--report", str(paths.curation_report),
        *[
            argument
            for holdout_path in (*holdout_test_sets(), *reviewed_holdouts)
            for argument in ("--holdout", str(holdout_path))
        ],
        "--model-filter", arguments.model_filter,
        "--hard-floor", str(arguments.hard_floor),
        "--gray-keep", str(arguments.gray_keep),
        "--min-core-rows", str(arguments.min_core_rows),
        "--remote-disagreement-keep", str(arguments.remote_disagreement_keep),
        "--max-rows-per-source-label-language", str(arguments.max_rows_per_source_label_language),
        "--audit",
    ]
    if arguments.strict_audit:
        command.append("--strict-audit")
    run(command, cwd=TRANSFORMER_TRAINER)


def stage_augment(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    if not paths.curated_set.exists():
        raise SystemExit("error: run curate before augment")
    boundary_configs = (
        arguments.boundary_config
        if arguments.boundary_config is not None
        else default_boundary_augmentation_configs()
    )
    run(
        [
            sys.executable, str(TRANSFORMER_TRAINER / "augment_dataset.py"),
            "--input", str(paths.curated_set),
            "--config", str(arguments.augmentation_config),
            *[
                argument
                for boundary_config in boundary_configs
                for argument in ("--boundary-config", str(boundary_config))
            ],
            *[
                argument
                for holdout_path in (*holdout_test_sets(), *reviewed_public_paths(arguments)[1])
                for argument in ("--holdout", str(holdout_path))
            ],
            "--taxonomy", str(REPO_ROOT / "packages/taxonomy/taxonomy.json"),
            "--out", str(paths.unpruned_train_set),
            "--report", str(paths.augmentation_report),
            "--max-augmented-per-label", str(arguments.max_augmented_per_label),
            "--max-variants-per-row", str(arguments.max_variants_per_row),
        ],
        cwd=REPO_ROOT,
    )


def stage_prune(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    if not paths.unpruned_train_set.exists():
        raise SystemExit(f"error: {paths.unpruned_train_set} missing; run the augment stage first")
    run(
        [
            *runner, "prune_dataset.py",
            "--input", str(paths.unpruned_train_set),
            "--out", str(paths.train_set),
            "--rejected", str(paths.pruning_rejected_set),
            "--report", str(paths.pruning_report),
            "--similarity-threshold", str(arguments.semantic_prune_threshold),
            "--cross-label-threshold", str(arguments.cross_label_similarity_threshold),
            "--min-rows-per-label-language", str(arguments.min_rows_per_label_language),
        ],
        cwd=TRANSFORMER_TRAINER,
    )
    require_holdout_isolation(paths.train_set, reviewed_public_paths(arguments)[1])


def stage_train_classic(arguments: argparse.Namespace) -> None:
    require_macos("train-classic", "Create ML classic training requires macOS with full Xcode.")
    require_tool("swift", "Install Xcode command line tools.")
    paths = resolve_paths(arguments)
    training_set = (arguments.classic_training_input or paths.train_set).resolve()
    if not training_set.exists():
        raise SystemExit(f"error: {training_set} missing; run the augment and prune stages first")
    require_holdout_isolation(training_set, reviewed_public_paths(arguments)[1])
    baseline_model = arguments.classic_baseline_model
    if arguments.install_ios and baseline_model is None:
        raise SystemExit("error: --install-ios requires --classic-baseline-model from the published built-in bundle")
    if baseline_model is not None:
        lock = json.loads((REPO_ROOT / "apps/ios/BuiltinModels.lock.json").read_text())
        if not baseline_model.is_file() or hashlib.sha256(baseline_model.read_bytes()).hexdigest() != lock["classic"]["modelSHA256"]:
            raise SystemExit("error: Classic baseline must match BuiltinModels.lock.json")
        if baseline_model.resolve() == (paths.classic_out / "SiftSMSClassifier.mlmodel").resolve():
            raise SystemExit("error: Classic baseline must be outside the candidate output directory")
        if arguments.install_ios and arguments.version_classic == lock["classic"]["version"]:
            raise SystemExit("error: Classic candidate needs a new version before installation")
    command = [
        "swift", "run", "-q", "SiftAppleTrainer",
        "--input", str(training_set),
        "--out", str(paths.classic_out),
        "--algorithm", arguments.algorithm_classic,
        "--split-seed", str(arguments.split_seed_classic),
        "--validation-fraction", str(arguments.validation_fraction_classic),
        "--version", arguments.version_classic,
        "--test-input", str(PROMOTION_TEST_SET),
    ]
    if arguments.display_version_classic:
        command += ["--display-version", arguments.display_version_classic]
    run(command, cwd=APPLE_TRAINER)
    run(
        [
            "swift", "run", "--package-path", str(REPO_ROOT / "apps/ios"),
            "ClassicMessageFilterArtifactTests",
            "--model", str(paths.classic_out / "SiftSMSClassifier.mlmodel"),
            "--fixed", str(CLASSIFICATION_TEST_SET),
            "--promotion", str(PROMOTION_TEST_SET),
            "--billing", str(BILLING_CARD_TEST_SET),
            "--conversation", str(CONVERSATION_TEST_SET),
            "--output", str(paths.classic_out / "classic-message-filter-report.json"),
        ],
        cwd=REPO_ROOT,
    )
    if baseline_model is not None:
        baseline_report = paths.classic_out / "published-baseline-report.json"
        run(
            [
                "swift", "run", "--package-path", str(REPO_ROOT / "apps/ios"),
                "ClassicMessageFilterArtifactTests",
                "--model", str(baseline_model.resolve()),
                "--fixed", str(CLASSIFICATION_TEST_SET),
                "--promotion", str(PROMOTION_TEST_SET),
                "--billing", str(BILLING_CARD_TEST_SET),
                "--conversation", str(CONVERSATION_TEST_SET),
                "--output", str(baseline_report),
            ],
            cwd=REPO_ROOT,
        )
        candidate = json.loads((paths.classic_out / "classic-message-filter-report.json").read_text())
        baseline = json.loads(baseline_report.read_text())
        for report, model in ((baseline, baseline_model), (candidate, paths.classic_out / "SiftSMSClassifier.mlmodel")):
            if report.get("modelSHA256") != hashlib.sha256(model.read_bytes()).hexdigest():
                raise SystemExit("error: Classic comparison report does not match its model")
        comparison = require_non_regression(candidate, baseline)
        (paths.classic_out / "baseline-comparison.json").write_text(json.dumps(comparison, indent=2) + "\n")
    # Reuse the strictest artifact-suite slots to require every reviewed
    # boundary row to keep both its raw label and production MessageFilter
    # action. Duplicating each set here also exercises the unsafe-junk gate.
    run(
        [
            "swift", "run", "--package-path", str(REPO_ROOT / "apps/ios"),
            "ClassicMessageFilterArtifactTests",
            "--model", str(paths.classic_out / "SiftSMSClassifier.mlmodel"),
            "--fixed", str(FEIZHU_TEST_SET),
            "--promotion", str(FEIZHU_TEST_SET),
            "--billing", str(CRUISE_TICKETING_TEST_SET),
            "--conversation", str(CRUISE_TICKETING_TEST_SET),
            "--output", str(paths.classic_out / "boundary-message-filter-report.json"),
        ],
        cwd=REPO_ROOT,
    )
    run(
        [
            "swift", str(APPLE_TRAINER / "Scripts" / "evaluate_classic_models.swift"),
            "--require-perfect",
            "--test", f"feizhu={FEIZHU_TEST_SET}",
            "--test", f"cruise={CRUISE_TICKETING_TEST_SET}",
            str(paths.classic_out / "SiftSMSClassifier.mlmodel"),
        ],
        cwd=APPLE_TRAINER,
    )
    if arguments.install_ios:
        destination = REPO_ROOT / "apps/ios/GeneratedModels"
        destination.mkdir(parents=True, exist_ok=True)
        for name in ("SiftSMSClassifier.mlmodel", "SiftSMSClassifier.manifest.json"):
            shutil.copy2(paths.classic_out / name, destination / name)
        print(f"  installed classic model: {destination.relative_to(REPO_ROOT)}")


def stage_train_transformer(arguments: argparse.Namespace, finetune: bool = False) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    training_set, holdouts = signal_training_set(arguments)
    if not training_set.exists():
        raise SystemExit(f"error: {training_set} missing; run corpus preparation first")
    require_holdout_isolation(training_set, holdouts)

    state_path = paths.transformer_out / "training-state.pt"
    resume_state: Path | None = None
    if getattr(arguments, "auto_resume", False):
        status = inspect_resumable_state(state_path)
        if status == "completed" and (paths.transformer_out / "checkpoint" / "config.json").is_file():
            print(f"  resumed state already completed ({state_path}); skipping redundant training")
            return
        if status == "incomplete":
            resume_state = state_path
            print(f"  auto-resuming from epoch state: {state_path}")

    resume_from = arguments.resume_from
    learning_rate = arguments.learning_rate
    if finetune:
        resume_from = resume_from or (paths.transformer_out / "checkpoint")
        if not resume_from.exists():
            raise SystemExit(
                f"error: no checkpoint to finetune from ({resume_from}); "
                "run train-transformer once or pass --resume-from"
            )
        learning_rate = learning_rate if learning_rate is not None else 1e-5
    learning_rate = learning_rate if learning_rate is not None else 2e-5

    command = [
        *runner, "train_mmbert.py",
        "--input", str(training_set),
        "--out", str(paths.transformer_out),
        "--version", arguments.version_transformer,
        "--model-abi", arguments.model_abi,
        "--backbone", arguments.backbone,
        "--device", arguments.device,
        "--release-sequence", str(arguments.release_sequence),
        "--minimum-app-build", str(arguments.minimum_app_build),
        "--maximum-app-build", str(arguments.maximum_app_build),
        "--quantize", "fp16",
        "--learning-rate", str(learning_rate),
        "--num-epochs", str(arguments.num_epochs),
        "--batch-size", str(arguments.batch_size),
        "--warmup-ratio", str(arguments.warmup_ratio),
        "--boundary-loss-weight", str(arguments.boundary_loss_weight),
        "--selected-label-loss-weight", str(arguments.selected_label_loss_weight),
        "--max-length", str(arguments.max_sequence_length),
        "--test-input", str(PROMOTION_TEST_SET),
    ]
    amp_mode = getattr(arguments, "amp", "off")
    if amp_mode != "off":
        command.extend(["--amp", amp_mode])
    if should_skip_export(arguments):
        command.append("--skip-export")
    if getattr(arguments, "auto_resume", False):
        command.extend(["--training-state", str(state_path)])
        if resume_state is not None:
            command.extend(["--resume-training-state", str(resume_state)])
    if arguments.truncate_layers > 0:
        command.extend(["--truncate-layers", str(arguments.truncate_layers)])
    if arguments.train_new_label_rows_only:
        command.append("--train-new-label-rows-only")
    if arguments.train_label_rows:
        command.extend(["--train-label-rows", arguments.train_label_rows])
    if resume_from is not None:
        command.extend(["--resume-from", str(resume_from.expanduser().resolve())])
    run(command, cwd=TRANSFORMER_TRAINER)
    report = paths.transformer_out / "training-report.html"
    if report.exists():
        print(f"  training report: {format_display_path(report)}")


def stage_train_signal_approved(arguments: argparse.Namespace) -> None:
    if not arguments.signal_study_profile:
        raise SystemExit('error: --signal-study-profile is required; historical default corpora contain retired rows')
    runner = ml_runner_prefix(arguments)
    command=[*runner,'run_approved_signal.py','--profile',
             str(arguments.signal_study_profile.expanduser().resolve()),'--out',
             str(arguments.signal_study_out.expanduser().resolve())]
    if arguments.signal_resume_state is not None:
        command.extend(['--resume-state',str(arguments.signal_resume_state.expanduser().resolve())])
    run(command,cwd=TRANSFORMER_TRAINER)


def stage_distill_transformer(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    training_set, holdouts = signal_training_set(arguments)
    if not training_set.exists():
        raise SystemExit(f"error: {training_set} missing; run corpus preparation first")
    require_holdout_isolation(training_set, holdouts)

    distill_state_path = paths.transformer_out / "distill-state.pt"
    resume_state: Path | None = None
    if getattr(arguments, "auto_resume", False):
        status = inspect_resumable_state(distill_state_path)
        if (
            status == "completed"
            and (paths.transformer_out / "distillation-summary.json").is_file()
            and (paths.transformer_out / "checkpoint" / "config.json").is_file()
        ):
            print(f"  distillation state already completed ({distill_state_path}); skipping redundant distillation")
            return
        if status == "incomplete":
            resume_state = distill_state_path
            print(f"  auto-resuming distillation from epoch state: {distill_state_path}")

    teacher_checkpoint = arguments.distill_teacher_checkpoint
    if teacher_checkpoint is not None:
        teacher_checkpoint = teacher_checkpoint.expanduser().resolve()
    if teacher_checkpoint is None:
        teacher_checkpoint = paths.transformer_out / "teacher-checkpoint"
        source_checkpoint = paths.transformer_out / "checkpoint"
        if resume_state is not None and teacher_checkpoint.is_dir():
            print(f"  preserving existing teacher snapshot for resume: {teacher_checkpoint}")
        else:
            if not source_checkpoint.exists():
                raise SystemExit(
                    "error: current teacher checkpoint does not exist: "
                    f"{source_checkpoint}; run train-transformer first"
                )
            # The standard pipeline trains the teacher immediately before this
            # stage. Refresh the snapshot every run so a stale prior student or
            # teacher can never silently become the release source.
            if teacher_checkpoint.exists():
                shutil.rmtree(teacher_checkpoint)
            shutil.copytree(source_checkpoint, teacher_checkpoint)
    if teacher_checkpoint is None or not teacher_checkpoint.exists():
        raise SystemExit(f"error: teacher checkpoint does not exist: {teacher_checkpoint}")
    config_path = teacher_checkpoint / "config.json"
    try:
        checkpoint_config = json.loads(config_path.read_text(encoding="utf-8"))
        teacher_layers = int(checkpoint_config["num_hidden_layers"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(f"error: teacher checkpoint has no valid layer configuration: {config_path}") from error
    if teacher_layers <= 12:
        raise SystemExit(
            "error: distillation requires a teacher deeper than the 12-layer student; "
            f"checkpoint has {teacher_layers} layers"
        )
    command = [
        *runner, "distill_mmbert.py",
        "--input", str(training_set),
        "--teacher-checkpoint", str(teacher_checkpoint),
        "--out", str(paths.transformer_out),
        "--version", arguments.version_transformer,
        "--model-abi", arguments.model_abi,
        "--backbone", arguments.backbone,
        "--device", arguments.device,
        "--release-sequence", str(arguments.release_sequence),
        "--minimum-app-build", str(arguments.minimum_app_build),
        "--maximum-app-build", str(arguments.maximum_app_build),
        "--quantize", "fp16",
        "--truncate-layers", "12",
        "--temperature", str(arguments.distill_temperature),
        "--distill-alpha", str(arguments.distill_alpha),
        "--learning-rate", str(arguments.learning_rate if arguments.learning_rate is not None else 2e-5),
        "--num-epochs", str(arguments.num_epochs),
        "--batch-size", str(arguments.batch_size),
        "--warmup-ratio", str(arguments.warmup_ratio),
        "--boundary-loss-weight", str(max(arguments.boundary_loss_weight, 2.0)),
        "--max-length", str(arguments.max_sequence_length),
        "--test-input", str(PROMOTION_TEST_SET),
        "--seed", "32",
    ]
    amp_mode = getattr(arguments, "amp", "off")
    if amp_mode != "off":
        command.extend(["--amp", amp_mode])
    if should_skip_export(arguments):
        command.append("--skip-export")
    if getattr(arguments, "auto_resume", False):
        command.extend(["--training-state", str(distill_state_path)])
        if resume_state is not None:
            command.extend(["--resume-training-state", str(resume_state)])
    run(command, cwd=TRANSFORMER_TRAINER)


def stage_export_transformer(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    checkpoint = (
        arguments.checkpoint.expanduser().resolve()
        if getattr(arguments, "checkpoint", None) is not None
        else paths.transformer_out / "checkpoint"
    )
    if not checkpoint.is_dir():
        raise SystemExit(f"error: checkpoint directory missing: {checkpoint}; run train-transformer or colab-import first")
    command = [
        *runner, "export_checkpoint.py",
        "--checkpoint", str(checkpoint),
        "--out", str(paths.transformer_out),
        "--version", arguments.version_transformer,
        "--model-abi", arguments.model_abi,
        "--backbone", arguments.backbone,
        "--quantize", "fp16",
        "--release-sequence", str(arguments.release_sequence),
        "--minimum-app-build", str(arguments.minimum_app_build),
        "--maximum-app-build", str(arguments.maximum_app_build),
        "--max-length", str(arguments.max_sequence_length),
    ]
    run(command, cwd=TRANSFORMER_TRAINER)


def stage_quantize_transformer(arguments: argparse.Namespace) -> None:
    require_macos(
        "quantize-transformer",
        "Run `colab-export-bundle` on Colab, then `colab-import`, `export-transformer`, and `quantize-transformer` on macOS.",
    )
    paths = resolve_paths(arguments)
    training_set, holdouts = signal_training_set(arguments)
    require_holdout_isolation(training_set, holdouts)
    runner = ml_runner_prefix(arguments)
    if not training_set.exists() or not (paths.transformer_out / "SiftSignalModel.mlpackage").exists():
        raise SystemExit(
            "error: run train-transformer (or colab-import + export-transformer) before quantize-transformer"
        )
    command = [
        *runner, "quantize_candidates.py",
        "--fp16-model", str(paths.transformer_out / "SiftSignalModel.mlpackage"),
        "--source-manifest", str(paths.transformer_out / "SiftSignalModel.manifest.json"),
        "--checkpoint", str(paths.transformer_out / "checkpoint"),
        "--tokenizer-artifact", str(paths.transformer_out / "SiftSignalModel.tokenizer.siftbpe"),
        "--calibration-input", str(training_set),
        "--fixed-holdout", str(CLASSIFICATION_TEST_SET),
        "--promotion-holdout", str(PROMOTION_TEST_SET),
        "--billing-holdout", str(BILLING_CARD_TEST_SET),
        "--conversation-holdout", str(CONVERSATION_TEST_SET),
        "--taxonomy", str(REPO_ROOT / "packages/taxonomy/taxonomy.json"),
        "--profiles", str(arguments.quantization_profiles),
        "--out", str(paths.transformer_out / "quantization-tournament"),
        "--version", arguments.version_transformer,
        "--model-abi", arguments.model_abi,
        "--release-sequence", str(arguments.release_sequence),
        "--minimum-app-build", str(arguments.minimum_app_build),
        "--maximum-app-build", str(arguments.maximum_app_build),
        "--calibration-limit", str(arguments.calibration_limit),
        "--max-length", str(arguments.max_sequence_length),
    ]
    for qat_model in arguments.qat_model:
        command.extend(["--qat-model", qat_model])
    run(command, cwd=TRANSFORMER_TRAINER)


def stage_select_transformer(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    require_tool("python3", "Install Python 3.10+.")
    reports = paths.transformer_out / "quantization-tournament" / "reports"
    if not reports.exists():
        raise SystemExit("error: run quantize-transformer before select-transformer")
    command = [
        "python3", str(TRANSFORMER_TRAINER / "select_quantization_candidate.py"),
        "--profiles", str(arguments.quantization_profiles),
        "--reports", str(reports),
        "--out", str(paths.transformer_out / "selected-candidate.json"),
    ]
    for gate in arguments.distillation_gate:
        command.extend(["--distillation-gate", str(gate.expanduser().resolve())])
    run(command, cwd=REPO_ROOT)


def stage_finetune(arguments: argparse.Namespace) -> None:
    stage_train_transformer(arguments, finetune=True)


def stage_train_pii(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    training_set = paths.train_set if paths.train_set.exists() else paths.public_corpus
    if not training_set.exists():
        raise SystemExit(
            f"error: no carrier corpus found ({paths.train_set} or {paths.public_corpus}); "
            "run corpus preparation or colab-unpack first"
        )
    command = [
        *runner, "train_pii.py",
        "--input", str(training_set),
        "--out", str(paths.pii_out),
        "--version", arguments.pii_version,
        "--backbone", arguments.pii_backbone,
        "--samples", str(arguments.pii_samples),
        "--epochs", str(arguments.pii_epochs),
        "--batch-size", str(arguments.pii_batch_size),
        "--learning-rate", str(arguments.pii_learning_rate),
        "--quantize", arguments.pii_quantize,
        "--device", arguments.device,
    ]
    amp_mode = getattr(arguments, "amp", "off")
    if amp_mode != "off":
        command.extend(["--amp", amp_mode])
    if should_skip_export(arguments):
        command.append("--skip-export")
    elif arguments.install_ios:
        command.append("--install-ios")
    run(command, cwd=PII_TRAINER)


def stage_export_pii(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    runner = ml_runner_prefix(arguments)
    checkpoint = (
        arguments.checkpoint.expanduser().resolve()
        if getattr(arguments, "checkpoint", None) is not None
        else paths.pii_out / "checkpoint"
    )
    if not checkpoint.is_dir():
        raise SystemExit(f"error: PII checkpoint directory missing: {checkpoint}; run train-pii or colab-import first")
    command = [
        *runner, "train_pii.py",
        "--export-from-checkpoint", str(checkpoint),
        "--out", str(paths.pii_out),
        "--version", arguments.pii_version,
        "--quantize", arguments.pii_quantize,
    ]
    if arguments.install_ios:
        command.append("--install-ios")
    run(command, cwd=PII_TRAINER)


def stage_colab_pack(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    out_path = arguments.bundle or (paths.pipeline_dir / "sift-colab-input.tar.gz")
    manifest = pack_input_bundle(
        repo_root=REPO_ROOT,
        work_dir=paths.pipeline_dir,
        out_path=out_path,
        include_private_remote=arguments.include_private_remote,
        include_checkpoint=arguments.include_checkpoint,
        include_teacher_checkpoint=arguments.include_teacher_checkpoint,
        extra_work_files=tuple(arguments.extra_input),
    )
    print(f"  packed Colab input bundle: {format_display_path(out_path)}")
    print(f"  files: {manifest['fileCount']}, total bytes: {manifest['totalBytes']:,}")
    if manifest["includesPrivateRemote"]:
        print("  WARNING: bundle includes opt-in CloudKit-derived sanitized inputs; store only in private Google Drive.")


def stage_colab_unpack(arguments: argparse.Namespace) -> None:
    if arguments.bundle is None:
        raise SystemExit("error: colab-unpack requires --bundle PATH")
    paths = resolve_paths(arguments)
    manifest = extract_verified_bundle(
        bundle_path=arguments.bundle,
        expected_kind=INPUT_BUNDLE_KIND,
        repo_root=REPO_ROOT,
        work_dir=paths.pipeline_dir,
        allow_taxonomy_mismatch=arguments.allow_taxonomy_mismatch,
        force=arguments.force,
    )
    print(f"  unpacked & verified {manifest['fileCount']} files into {format_display_path(paths.pipeline_dir)}")


def stage_colab_export_bundle(arguments: argparse.Namespace) -> None:
    paths = resolve_paths(arguments)
    out_path = arguments.bundle or (paths.pipeline_dir / "sift-colab-output.tar.gz")
    manifest = pack_output_bundle(
        repo_root=REPO_ROOT,
        work_dir=paths.pipeline_dir,
        out_path=out_path,
        include_teacher=arguments.include_teacher,
        include_training_state=arguments.include_training_state,
    )
    print(f"  packed Colab output bundle: {format_display_path(out_path)}")
    print(
        f"  files: {manifest['fileCount']}, total bytes: {manifest['totalBytes']:,}, "
        f"transformerCheckpoint={manifest['hasTransformerCheckpoint']}, "
        f"piiCheckpoint={manifest['hasPIICheckpoint']}"
    )


def stage_colab_import(arguments: argparse.Namespace) -> None:
    if arguments.bundle is None:
        raise SystemExit("error: colab-import requires --bundle PATH")
    paths = resolve_paths(arguments)
    manifest = extract_verified_bundle(
        bundle_path=arguments.bundle,
        expected_kind=OUTPUT_BUNDLE_KIND,
        repo_root=REPO_ROOT,
        work_dir=paths.pipeline_dir,
        allow_taxonomy_mismatch=arguments.allow_taxonomy_mismatch,
        force=arguments.force,
    )
    if paths.train_set.is_file():
        require_holdout_isolation(paths.train_set, reviewed_public_paths(arguments)[1])
    print(f"  imported & verified {manifest['fileCount']} files into {format_display_path(paths.pipeline_dir)}")
    print("  next steps on macOS:")
    if manifest.get("hasTransformerCheckpoint") and not manifest.get("hasTransformerCoreML"):
        print("    1. pnpm pipeline -- export-transformer --version-transformer <NEW_VERSION>")
        print("    2. pnpm pipeline -- quantize-transformer --version-transformer <NEW_VERSION>")
    elif manifest.get("hasTransformerCoreML"):
        print("    1. pnpm pipeline -- quantize-transformer --version-transformer <NEW_VERSION>")
    if manifest.get("hasPIICheckpoint") and not manifest.get("hasPIICoreML"):
        print("    - pnpm pipeline -- export-pii --pii-version <NEW_PII_VERSION> --install-ios")


def main() -> None:
    arguments = parse_arguments()
    paths = resolve_paths(arguments)
    paths.pipeline_dir.mkdir(parents=True, exist_ok=True)

    if arguments.only:
        selected = [stage.strip() for stage in arguments.only.split(",") if stage.strip()]
    elif arguments.command == "all":
        selected = list(STAGES)
    elif arguments.command == "colab-all":
        selected = list(COLAB_STAGES)
    else:
        selected = [arguments.command]

    skipped = {stage.strip() for stage in arguments.skip.split(",") if stage.strip()}
    valid_stages = set(STAGES) | set(EXTRA_COMMANDS) - {"colab-all"}
    unknown = (set(selected) | skipped) - valid_stages
    if unknown:
        raise SystemExit(f"error: unknown stages: {', '.join(sorted(unknown))}")
    selected = [stage for stage in selected if stage not in skipped]

    handlers = {
        "fetch-public": stage_fetch_public,
        "fetch-remote": stage_fetch_remote,
        "curate": stage_curate,
        "augment": stage_augment,
        "prune": stage_prune,
        "train-classic": stage_train_classic,
        "train-transformer": stage_train_transformer,
        "train-signal-approved": stage_train_signal_approved,
        "distill-transformer": stage_distill_transformer,
        "export-transformer": stage_export_transformer,
        "quantize-transformer": stage_quantize_transformer,
        "select-transformer": stage_select_transformer,
        "finetune": stage_finetune,
        "train-pii": stage_train_pii,
        "export-pii": stage_export_pii,
        "colab-pack": stage_colab_pack,
        "colab-unpack": stage_colab_unpack,
        "colab-export-bundle": stage_colab_export_bundle,
        "colab-import": stage_colab_import,
    }

    print(f"pipeline stages: {', '.join(selected)}")
    started = time.monotonic()
    for stage in selected:
        stage_started = time.monotonic()
        print(f"\n==> {stage}")
        handlers[stage](arguments)
        print(f"<== {stage} done in {time.monotonic() - stage_started:.1f}s")

    print(f"\npipeline finished in {time.monotonic() - started:.1f}s")
    print(f"artifacts: {format_display_path(paths.pipeline_dir)}/")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
