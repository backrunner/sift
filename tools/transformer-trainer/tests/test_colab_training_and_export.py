import copy
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TRAINER_DIR = Path(__file__).resolve().parents[1]
PII_TRAINER_DIR = TRAINER_DIR.parent / "pii-trainer"
sys.path.insert(0, str(TRAINER_DIR))
sys.path.insert(0, str(PII_TRAINER_DIR))

import check_distillation_gate  # noqa: E402
import export_checkpoint  # noqa: E402
import train_pii  # noqa: E402


class ExportCheckpointManifestTests(unittest.TestCase):
    def test_distilled_manifest_preserves_provenance_and_passes_gate_validation(self) -> None:
        summary = {
            "schemaVersion": 1,
            "version": "signal-v5-colab-r1",
            "trainedAt": "2026-12-13T00:00:00.000Z",
            "algorithm": "teacher-student-distillation",
            "backbone": "jhu-clsp/mmBERT-small",
            "languages": ["zh", "en", "ja"],
            "teacherCheckpointSHA256": "a" * 64,
            "teacherLayers": 22,
            "studentLayers": 12,
            "validationAccuracy": 0.992,
            "testAccuracy": 1.0,
            "trainingCount": 16500,
            "validationCount": 1650,
            "hyperparameters": {"temperature": 2.0, "distillAlpha": 0.7, "maxLength": 96},
        }
        manifest = export_checkpoint.build_manifest(
            labels=["promotion", "spam"],
            summary=summary,
            version="signal-v5-colab-r1",
            backbone="jhu-clsp/mmBERT-small",
            languages=["zh", "en", "ja"],
            max_length=96,
            quantize="fp16",
            quantization_profile="fp32-baseline",
            release_sequence=9,
            model_abi="sift-signal-v1",
            minimum_app_build=35,
            maximum_app_build=2_147_483_647,
            do_lower_case=False,
            tokenizer_kind_name="bpe",
            tokenizer_artifact="SiftSignalModel.tokenizer.siftbpe",
            model_artifact="SiftSignalModel.mlpackage",
            package_sha256="b" * 64,
            taxonomy_sha256="c" * 64,
            tokenizer_sha256="d" * 64,
            downloadable_artifacts=[{"path": "SiftSignalModel.tokenizer.siftbpe", "sha256": "d" * 64, "byteCount": 1234}],
            actual_layers=12,
        )
        self.assertEqual(manifest["algorithm"], "teacher-student-distillation")
        self.assertEqual(manifest["distillation"]["teacherLayers"], 22)
        self.assertEqual(manifest["distillation"]["studentLayers"], 12)
        self.assertEqual(manifest["distillation"]["temperature"], 2.0)
        self.assertEqual(manifest["distillation"]["distillAlpha"], 0.7)
        valid, reason = check_distillation_gate.validate_distillation_provenance(manifest)
        self.assertTrue(valid, reason)

    def test_distilled_manifest_rejects_mismatched_student_layer_count(self) -> None:
        summary = {
            "algorithm": "teacher-student-distillation",
            "teacherCheckpointSHA256": "a" * 64,
            "teacherLayers": 22,
            "studentLayers": 12,
            "hyperparameters": {"temperature": 2.0, "distillAlpha": 0.7},
        }
        with self.assertRaisesRegex(ValueError, "layer count"):
            export_checkpoint.extract_distillation_provenance(summary, actual_layers=22)

    def test_supervised_manifest_omits_distillation_block(self) -> None:
        summary = {
            "algorithm": "supervised-sequence-classification",
            "trainedAt": "2026-12-13T00:00:00.000Z",
            "validationAccuracy": 0.99,
            "trainingCount": 1000,
            "validationCount": 100,
            "trainingParameters": {"boundaryLossWeight": 1.0},
        }
        manifest = export_checkpoint.build_manifest(
            labels=["promotion", "spam"],
            summary=summary,
            version="signal-teacher-v1",
            backbone="jhu-clsp/mmBERT-small",
            languages=["zh", "en", "ja"],
            max_length=96,
            quantize="fp16",
            quantization_profile="fp32-baseline",
            release_sequence=9,
            model_abi="sift-signal-v1",
            minimum_app_build=35,
            maximum_app_build=2_147_483_647,
            do_lower_case=False,
            tokenizer_kind_name="bpe",
            tokenizer_artifact="SiftSignalModel.tokenizer.siftbpe",
            model_artifact="SiftSignalModel.mlpackage",
            package_sha256="b" * 64,
            taxonomy_sha256="c" * 64,
            tokenizer_sha256="d" * 64,
            downloadable_artifacts=[],
        )
        self.assertEqual(manifest["algorithm"], "supervised-sequence-classification")
        self.assertNotIn("distillation", manifest)
        self.assertEqual(manifest["trainingParameters"], {"boundaryLossWeight": 1.0})


class PIIColabCLITests(unittest.TestCase):
    def test_pii_argument_validation_for_skip_export_and_checkpoint_export(self) -> None:
        args = train_pii.parse_arguments(["--export-from-checkpoint", "/tmp/pii-ckpt", "--install-ios"])
        self.assertEqual(args.export_from_checkpoint, Path("/tmp/pii-ckpt"))
        self.assertIsNone(args.input)
        self.assertTrue(args.install_ios)

        with self.assertRaises(SystemExit):
            train_pii.parse_arguments(["--input", "/tmp/train.ndjson", "--skip-export", "--install-ios"])

        with self.assertRaises(SystemExit):
            train_pii.parse_arguments([])

    def test_pii_export_from_checkpoint_enforces_quality_gate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "checkpoint"
            ckpt.mkdir()
            (ckpt / "pii-checkpoint-metadata.json").write_text(
                json.dumps({
                    "version": "pii-bad",
                    "tokens": ["[PAD]", "hello"],
                    "evaluation": {
                        "piiMicroF1": 0.72,
                        "cleanSentenceFalsePositiveRate": 0.05,
                        "cleanRegressionFalsePositiveRate": 0.0,
                        "redactionRegression": {"piiMicroF1": 0.95, "cleanSentenceFalsePositiveRate": 0.0},
                    },
                }),
                encoding="utf-8",
            )
            args = train_pii.parse_arguments(["--export-from-checkpoint", str(ckpt), "--install-ios"])
            with self.assertRaisesRegex(SystemExit, "PII quality gate failed"):
                train_pii.export_from_saved_checkpoint(args, Path(directory), Path(directory) / "out")


@unittest.skipUnless(
    importlib.util.find_spec("torch") and importlib.util.find_spec("transformers"),
    "requires trainer venv",
)
class AmpAndDistillationResumeTests(unittest.TestCase):
    def test_resolve_amp_config_handles_cpu_t4_and_ampere(self) -> None:
        import torch
        import train_mmbert

        self.assertEqual(train_mmbert.resolve_amp_config("off", "cpu"), ("off", None, False))
        self.assertEqual(train_mmbert.resolve_amp_config("auto", "cpu"), ("off", None, False))
        with self.assertRaisesRegex(SystemExit, "requires a CUDA device"):
            train_mmbert.resolve_amp_config("fp16", "cpu")

        with patch.object(torch.cuda, "is_bf16_supported", return_value=True):
            self.assertEqual(train_mmbert.resolve_amp_config("auto", "cuda"), ("bf16", torch.bfloat16, False))
            self.assertEqual(train_mmbert.resolve_amp_config("bf16", "cuda"), ("bf16", torch.bfloat16, False))

        with patch.object(torch.cuda, "is_bf16_supported", return_value=False):
            self.assertEqual(train_mmbert.resolve_amp_config("auto", "cuda"), ("fp16", torch.float16, True))
            self.assertEqual(train_mmbert.resolve_amp_config("fp16", "cuda"), ("fp16", torch.float16, True))
            with self.assertRaisesRegex(SystemExit, "without bfloat16 support"):
                train_mmbert.resolve_amp_config("bf16", "cuda")

    def test_distillation_interrupt_and_resume_matches_uninterrupted_weights(self) -> None:
        import distill_mmbert
        import torch
        import training_progress

        class TinyClassifier(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.classifier = torch.nn.Linear(2, 2)

            def forward(self, input_ids, attention_mask=None, **kwargs):
                return SimpleNamespace(logits=self.classifier(input_ids.float()))

        def fake_tokenizer(texts, **kwargs):
            return {
                "input_ids": torch.tensor([[int(t), 1] for t in texts], dtype=torch.long),
                "attention_mask": torch.ones((len(texts), 2), dtype=torch.long),
            }

        rows = [{"text": str(i), "label": "a" if i % 2 else "b", "source": "synthetic"} for i in range(1, 7)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpus = root / "train.ndjson"
            corpus.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            teacher_dir = root / "teacher"
            teacher_dir.mkdir()
            (teacher_dir / "config.json").write_text('{"num_hidden_layers":22}\n', encoding="utf-8")

            torch.manual_seed(5)
            teacher = TinyClassifier()
            torch.manual_seed(9)
            student_init = TinyClassifier()

            def make_args(state_path: Path, resume_path: Path | None = None):
                return SimpleNamespace(
                    input=corpus,
                    teacher_checkpoint=teacher_dir,
                    num_epochs=2,
                    batch_size=2,
                    learning_rate=1e-2,
                    weight_decay=0.01,
                    warmup_ratio=0.1,
                    label_smoothing=0.0,
                    boundary_loss_weight=1.0,
                    temperature=2.0,
                    distill_alpha=0.7,
                    truncate_layers=12,
                    max_length=2,
                    seed=19,
                    amp="off",
                    training_state=state_path,
                    resume_training_state=resume_path,
                )

            full_student = copy.deepcopy(student_init)
            torch.manual_seed(31)
            distill_mmbert.train_student(
                full_student,
                copy.deepcopy(teacher),
                fake_tokenizer,
                rows,
                {"a": 0, "b": 1},
                make_args(root / "full.pt"),
                "cpu",
            )

            interrupted_student = copy.deepcopy(student_init)
            interrupted_state = root / "interrupted.pt"
            real_save = training_progress.save_state

            class SimulatedDisconnect(Exception):
                pass

            def save_then_disconnect(*pos, **kw):
                real_save(*pos, **kw)
                if pos[6]["nextEpoch"] == 1:
                    raise SimulatedDisconnect()

            torch.manual_seed(31)
            with patch.object(training_progress, "save_state", side_effect=save_then_disconnect):
                with self.assertRaises(SimulatedDisconnect):
                    distill_mmbert.train_student(
                        interrupted_student,
                        copy.deepcopy(teacher),
                        fake_tokenizer,
                        rows,
                        {"a": 0, "b": 1},
                        make_args(interrupted_state),
                        "cpu",
                    )

            resumed_student = copy.deepcopy(student_init)
            distill_mmbert.train_student(
                resumed_student,
                copy.deepcopy(teacher),
                fake_tokenizer,
                rows,
                {"a": 0, "b": 1},
                make_args(interrupted_state, interrupted_state),
                "cpu",
            )

            for expected, actual in zip(full_student.parameters(), resumed_student.parameters()):
                torch.testing.assert_close(expected, actual, rtol=0, atol=0)

            with self.assertRaisesRegex(ValueError, "already completed"):
                distill_mmbert.train_student(
                    copy.deepcopy(student_init),
                    copy.deepcopy(teacher),
                    fake_tokenizer,
                    rows,
                    {"a": 0, "b": 1},
                    make_args(interrupted_state, interrupted_state),
                    "cpu",
                )


if __name__ == "__main__":
    unittest.main()
