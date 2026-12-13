#!/usr/bin/env python3
"""Bootstrap and verify a Google Colab (or Linux CUDA) environment for Sift training.

Preserves Colab's preinstalled CUDA PyTorch wheel instead of reinstalling torch,
installs the lightweight training dependencies from `requirements-colab.txt`,
and optionally installs `coremltools` when `--with-coreml` is requested.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

COLAB_DIR = Path(__file__).resolve().parent
REQUIREMENTS_BASE = COLAB_DIR / "requirements-colab.txt"
REQUIREMENTS_EXPORT = COLAB_DIR / "requirements-colab-export.txt"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--with-coreml",
        action="store_true",
        help="also install coremltools for optional Core ML export inside Colab",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="inspect GPU/packages without running pip install",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the pip command that would run without executing it",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the final environment summary as JSON",
    )
    return parser.parse_args(argv)


def build_pip_command(*, python_executable: str = sys.executable, with_coreml: bool = False) -> list[str]:
    command = [
        python_executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--upgrade-strategy",
        "only-if-needed",
        "-r",
        str(REQUIREMENTS_BASE),
    ]
    if with_coreml:
        command.extend(["-r", str(REQUIREMENTS_EXPORT)])
    return command


def recommend_training_config(gpu_vram_gb: float | None, bf16_supported: bool) -> dict[str, Any]:
    if gpu_vram_gb is None:
        return {"device": "cpu", "amp": "off", "batchSize": 8}
    amp = "bf16" if bf16_supported else "fp16"
    if gpu_vram_gb >= 36.0:
        batch_size = 32
    elif gpu_vram_gb >= 12.0:
        batch_size = 16
    else:
        batch_size = 8
    return {"device": "cuda", "amp": amp, "batchSize": batch_size}


def probe_environment(*, check_coreml: bool = False) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "python": platform.python_version(),
        "platform": sys.platform,
        "inColab": bool(os.environ.get("COLAB_RELEASE_TAG") or os.environ.get("COLAB_GPU")),
        "packages": {},
        "missing": [],
        "cuda": {
            "available": False,
            "deviceName": None,
            "vramGB": None,
            "bf16Supported": False,
            "cudaVersion": None,
        },
        "modernBertReady": False,
    }

    disk = shutil.disk_usage(Path.cwd())
    summary["diskFreeGB"] = round(disk.free / (1024**3), 2)

    required = ["torch", "transformers", "sentence_transformers", "datasets", "accelerate", "sklearn", "safetensors"]
    if check_coreml:
        required.append("coremltools")

    for module_name in required:
        try:
            module = importlib.import_module(module_name)
            summary["packages"][module_name] = str(getattr(module, "__version__", "unknown"))
        except Exception:
            summary["missing"].append(module_name)

    if "torch" in summary["packages"]:
        import torch

        cuda_available = bool(torch.cuda.is_available())
        summary["cuda"]["available"] = cuda_available
        summary["cuda"]["cudaVersion"] = getattr(torch.version, "cuda", None)
        if cuda_available and torch.cuda.device_count() > 0:
            props = torch.cuda.get_device_properties(0)
            vram_gb = round(props.total_memory / (1024**3), 2)
            bf16 = bool(getattr(torch.cuda, "is_bf16_supported", lambda: False)())
            summary["cuda"].update(
                deviceName=torch.cuda.get_device_name(0),
                vramGB=vram_gb,
                bf16Supported=bf16,
            )

    if "transformers" in summary["packages"]:
        try:
            from transformers import ModernBertConfig  # noqa: F401

            summary["modernBertReady"] = True
        except Exception:
            summary["modernBertReady"] = False

    summary["recommended"] = recommend_training_config(
        summary["cuda"]["vramGB"] if summary["cuda"]["available"] else None,
        bool(summary["cuda"]["bf16Supported"]),
    )
    return summary


def main(argv: list[str] | None = None) -> None:
    arguments = parse_arguments(argv)
    if not arguments.check_only:
        before = probe_environment(check_coreml=False)
        if "torch" not in before["packages"]:
            raise SystemExit(
                "error: PyTorch is not installed in this Python environment. "
                "On Google Colab, select a GPU runtime (Runtime -> Change runtime type -> T4/L4/A100) "
                "which includes CUDA PyTorch preinstalled."
            )
        torch_before = before["packages"]["torch"]
        command = build_pip_command(with_coreml=arguments.with_coreml)
        if arguments.dry_run:
            print("DRY RUN:", " ".join(command))
            return
        print("Installing Colab dependencies (preserving preinstalled PyTorch)...")
        print("  $", " ".join(command))
        result = subprocess.run(command)
        if result.returncode != 0:
            raise SystemExit(f"error: pip install failed with exit code {result.returncode}")
        after_torch = probe_environment(check_coreml=False)["packages"].get("torch")
        if after_torch != torch_before:
            print(f"WARNING: torch version changed during install ({torch_before} -> {after_torch})")

    report = probe_environment(check_coreml=arguments.with_coreml)
    if arguments.json:
        print(json.dumps(report, indent=2))
    else:
        print("\n=== Sift Colab Environment Summary ===")
        print(f"Python:      {report['python']} ({report['platform']}, inColab={report['inColab']})")
        print(f"Disk free:   {report['diskFreeGB']} GB")
        cuda = report["cuda"]
        if cuda["available"]:
            print(f"GPU:         {cuda['deviceName']} ({cuda['vramGB']} GB VRAM, CUDA {cuda['cudaVersion']}, bf16={cuda['bf16Supported']})")
        else:
            print("GPU:         NONE (CPU only — switch Colab runtime to T4 / L4 / A100!)")
        print(f"ModernBERT:  {'ready' if report['modernBertReady'] else 'MISSING (need transformers>=4.48)'}")
        print(f"Packages:    {', '.join(f'{k}=={v}' for k, v in report['packages'].items())}")
        if report["missing"]:
            print(f"Missing:     {', '.join(report['missing'])}")
        rec = report["recommended"]
        print(f"Recommended: --device {rec['device']} --amp {rec['amp']} --batch-size {rec['batchSize']}")

    if not arguments.check_only:
        if report["missing"]:
            raise SystemExit(f"error: missing required packages after setup: {', '.join(report['missing'])}")
        if not report["modernBertReady"]:
            raise SystemExit("error: ModernBertConfig unavailable; ensure transformers>=4.48,<4.50 is installed")


if __name__ == "__main__":
    main()
