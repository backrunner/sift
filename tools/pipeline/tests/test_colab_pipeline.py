import ast
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PIPELINE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PIPELINE_DIR.parents[1]
sys.path.insert(0, str(PIPELINE_DIR))
sys.path.insert(0, str(PIPELINE_DIR / "colab"))

import colab_sync  # noqa: E402
import setup_colab  # noqa: E402
import sift_pipeline as pipeline  # noqa: E402


class ColabSyncTests(unittest.TestCase):
    def _make_fake_repo(self, root: Path) -> Path:
        repo = root / "repo"
        taxonomy = repo / "packages/taxonomy/taxonomy.json"
        taxonomy.parent.mkdir(parents=True, exist_ok=True)
        taxonomy.write_text(json.dumps({"groups": [{"leaves": [{"id": "spam"}]}]}) + "\n", encoding="utf-8")
        return repo

    def test_input_bundle_roundtrip_and_privacy_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self._make_fake_repo(root)
            work_src = root / "mac-work"
            work_src.mkdir()
            (work_src / "public-corpus.ndjson").write_text('{"text":"Parcel arrived","label":"spam"}\n', encoding="utf-8")
            (work_src / "remote-training.ndjson").write_text('{"text":"Private remote","label":"spam"}\n', encoding="utf-8")

            local_boundary = repo / "tools/apple-trainer/Training/cloudkit-v58-reviewed-classic.json"
            local_boundary.parent.mkdir(parents=True, exist_ok=True)
            local_boundary.write_text('{"rows":[]}\n', encoding="utf-8")

            seed_ckpt = root / "seed-checkpoint"
            seed_ckpt.mkdir()
            (seed_ckpt / "config.json").write_text('{"num_hidden_layers":22}\n', encoding="utf-8")

            # Default pack must exclude remote-training.ndjson and cloudkit-* files.
            public_bundle = root / "public.tar.gz"
            manifest = colab_sync.pack_input_bundle(
                repo_root=repo,
                work_dir=work_src,
                out_path=public_bundle,
                include_checkpoint=seed_ckpt,
            )
            self.assertFalse(manifest["includesPrivateRemote"])
            packed_paths = {item["relativePath"] for item in manifest["files"]}
            self.assertIn("public-corpus.ndjson", packed_paths)
            self.assertIn("transformer-model/checkpoint/config.json", packed_paths)
            self.assertNotIn("remote-training.ndjson", packed_paths)
            self.assertNotIn("tools/apple-trainer/Training/cloudkit-v58-reviewed-classic.json", packed_paths)

            colab_repo = self._make_fake_repo(root / "colab")
            colab_work = root / "colab-work"
            unpacked = colab_sync.extract_verified_bundle(
                bundle_path=public_bundle,
                expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                repo_root=colab_repo,
                work_dir=colab_work,
            )
            self.assertEqual(unpacked["fileCount"], manifest["fileCount"])
            self.assertEqual(
                (colab_work / "public-corpus.ndjson").read_text(encoding="utf-8"),
                '{"text":"Parcel arrived","label":"spam"}\n',
            )
            self.assertTrue((colab_work / "transformer-model/checkpoint/config.json").is_file())
            self.assertFalse((colab_work / "remote-training.ndjson").exists())

            # Refuses overwriting existing checkpoint without force=True.
            with self.assertRaisesRegex(SystemExit, "already contains checkpoint"):
                colab_sync.extract_verified_bundle(
                    bundle_path=public_bundle,
                    expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                    repo_root=colab_repo,
                    work_dir=colab_work,
                    force=False,
                )

            # Opt-in private pack includes remote-training.ndjson and allowlisted cloudkit-* local config.
            private_bundle = root / "private.tar.gz"
            private_manifest = colab_sync.pack_input_bundle(
                repo_root=repo,
                work_dir=work_src,
                out_path=private_bundle,
                include_private_remote=True,
            )
            self.assertTrue(private_manifest["includesPrivateRemote"])
            colab_sync.extract_verified_bundle(
                bundle_path=private_bundle,
                expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                repo_root=colab_repo,
                work_dir=colab_work,
                force=True,
            )
            self.assertTrue((colab_work / "remote-training.ndjson").is_file())
            self.assertTrue((colab_repo / "tools/apple-trainer/Training/cloudkit-v58-reviewed-classic.json").is_file())

    def test_output_bundle_roundtrip_and_tamper_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self._make_fake_repo(root)
            colab_work = root / "colab-work"
            (colab_work / "transformer-model/checkpoint").mkdir(parents=True)
            (colab_work / "transformer-model/checkpoint/config.json").write_text('{"num_hidden_layers":12}\n', encoding="utf-8")
            (colab_work / "transformer-model/distillation-summary.json").write_text('{"version":"v1"}\n', encoding="utf-8")
            (colab_work / "pii-model/checkpoint").mkdir(parents=True)
            (colab_work / "pii-model/checkpoint/pii-checkpoint-metadata.json").write_text('{"tokens":["[PAD]"]}\n', encoding="utf-8")
            (colab_work / "train.ndjson").write_text('{"text":"Locker ready at gate 4","label":"spam"}\n', encoding="utf-8")

            bundle = root / "output.tar.gz"
            manifest = colab_sync.pack_output_bundle(repo_root=repo, work_dir=colab_work, out_path=bundle)
            self.assertTrue(manifest["hasTransformerCheckpoint"])
            self.assertTrue(manifest["hasPIICheckpoint"])
            self.assertTrue(manifest["hasTrainingCorpus"])
            self.assertFalse(manifest["hasTransformerCoreML"])

            # Wrong expected kind fails closed.
            with self.assertRaisesRegex(SystemExit, "unexpected bundle kind"):
                colab_sync.extract_verified_bundle(
                    bundle_path=bundle,
                    expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                    repo_root=repo,
                    work_dir=root / "wrong",
                )

            # Valid Mac import succeeds.
            mac_work = root / "mac-work"
            imported = colab_sync.extract_verified_bundle(
                bundle_path=bundle,
                expected_kind=colab_sync.OUTPUT_BUNDLE_KIND,
                repo_root=repo,
                work_dir=mac_work,
            )
            self.assertEqual(imported["fileCount"], manifest["fileCount"])
            self.assertTrue((mac_work / "transformer-model/checkpoint/config.json").is_file())
            self.assertTrue((mac_work / "pii-model/checkpoint/pii-checkpoint-metadata.json").is_file())

            # Tampered checksum fails closed.
            tampered = root / "tampered.tar.gz"
            with tarfile.open(bundle, "r:gz") as src, tarfile.open(tampered, "w:gz") as dst:
                for member in src.getmembers():
                    data = src.extractfile(member).read()
                    if member.name.endswith("train.ndjson"):
                        data = b'{"text":"CORRUPTED","label":"spam"}\n'
                    info = tarfile.TarInfo(name=member.name)
                    info.size = len(data)
                    dst.addfile(info, io.BytesIO(data))

            with self.assertRaisesRegex(SystemExit, "checksum mismatch"):
                colab_sync.extract_verified_bundle(
                    bundle_path=tampered,
                    expected_kind=colab_sync.OUTPUT_BUNDLE_KIND,
                    repo_root=repo,
                    work_dir=root / "mac-tampered",
                )

    def test_extract_rejects_path_traversal_and_taxonomy_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self._make_fake_repo(root)
            bad_tar = root / "traversal.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as archive:
                payload = b"evil"
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            with self.assertRaises(ValueError):
                colab_sync.extract_verified_bundle(
                    bundle_path=bad_tar,
                    expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                    repo_root=repo,
                    work_dir=root / "out",
                )

            # Taxonomy mismatch rejection.
            work_src = root / "src"
            work_src.mkdir()
            (work_src / "train.ndjson").write_text('{"text":"ok","label":"spam"}\n', encoding="utf-8")
            bundle = root / "input.tar.gz"
            colab_sync.pack_input_bundle(repo_root=repo, work_dir=work_src, out_path=bundle)

            other_repo = root / "other"
            tax = other_repo / "packages/taxonomy/taxonomy.json"
            tax.parent.mkdir(parents=True)
            tax.write_text('{"groups":[{"leaves":[{"id":"different"}]}]}\n', encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "taxonomySHA256"):
                colab_sync.extract_verified_bundle(
                    bundle_path=bundle,
                    expected_kind=colab_sync.INPUT_BUNDLE_KIND,
                    repo_root=other_repo,
                    work_dir=root / "out2",
                )


class ColabOrchestratorTests(unittest.TestCase):
    def test_work_dir_and_colab_runner_and_skip_export_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory) / "drive-run"
            work_dir.mkdir()
            train_path = work_dir / "train.ndjson"
            train_path.write_text('{"text":"Unique leak-free parcel alert 7781","label":"spam"}\n', encoding="utf-8")

            with (
                patch.dict(os.environ, {"COLAB_RELEASE_TAG": "release-colab-test"}, clear=False),
                patch.object(pipeline, "run") as run_mock,
            ):
                args = pipeline.parse_arguments([
                    "train-transformer",
                    "--work-dir", str(work_dir),
                    "--amp", "auto",
                    "--auto-resume",
                    "--version-transformer", "signal-colab-v1",
                ])
                self.assertEqual(pipeline.ml_runner_prefix(args), [sys.executable])
                self.assertTrue(pipeline.should_skip_export(args))
                pipeline.stage_train_transformer(args)

            command = run_mock.call_args.args[0]
            self.assertEqual(command[0], sys.executable)
            self.assertEqual(command[1], "train_mmbert.py")
            self.assertIn("--skip-export", command)
            self.assertIn("--amp", command)
            self.assertEqual(command[command.index("--amp") + 1], "auto")
            self.assertIn("--training-state", command)
            self.assertEqual(
                command[command.index("--training-state") + 1],
                str((work_dir / "transformer-model/training-state.pt").resolve()),
            )
            self.assertEqual(
                command[command.index("--out") + 1],
                str((work_dir / "transformer-model").resolve()),
            )

            # Explicit --export-coreml overrides Colab's default --skip-export.
            with patch.dict(os.environ, {"COLAB_RELEASE_TAG": "release-colab-test"}, clear=False):
                args_export = pipeline.parse_arguments(["train-transformer", "--export-coreml"])
                self.assertFalse(pipeline.should_skip_export(args_export))

    def test_macos_only_stages_fail_fast_on_linux(self) -> None:
        for stage in ("fetch-public", "train-classic", "quantize-transformer"):
            args = pipeline.parse_arguments([stage])
            with patch.object(pipeline.sys, "platform", "linux"):
                with self.assertRaisesRegex(SystemExit, "requires macOS"):
                    getattr(pipeline, f"stage_{stage.replace('-', '_')}")(args)

    def test_auto_resume_distillation_preserves_teacher_and_skips_completed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            (work_dir / "train.ndjson").write_text('{"text":"Unique leak-free parcel alert 9912","label":"spam"}\n', encoding="utf-8")
            transformer_out = work_dir / "transformer-model"
            teacher_dir = transformer_out / "teacher-checkpoint"
            student_dir = transformer_out / "checkpoint"
            teacher_dir.mkdir(parents=True)
            student_dir.mkdir(parents=True)
            (teacher_dir / "config.json").write_text(json.dumps({"num_hidden_layers": 22}), encoding="utf-8")
            (teacher_dir / "marker.txt").write_text("original-teacher", encoding="utf-8")
            (student_dir / "config.json").write_text(json.dumps({"num_hidden_layers": 12}), encoding="utf-8")
            state_file = transformer_out / "distill-state.pt"
            state_file.write_bytes(b"incomplete-state")

            # Incomplete resume preserves teacher-checkpoint instead of overwriting it with student checkpoint.
            args = pipeline.parse_arguments([
                "distill-transformer",
                "--work-dir", str(work_dir),
                "--runner", "python",
                "--skip-export",
                "--amp", "bf16",
                "--auto-resume",
            ])
            with (
                patch.object(pipeline, "inspect_resumable_state", return_value="incomplete"),
                patch.object(pipeline, "run") as run_mock,
            ):
                pipeline.stage_distill_transformer(args)

            self.assertEqual((teacher_dir / "marker.txt").read_text(encoding="utf-8"), "original-teacher")
            command = run_mock.call_args.args[0]
            self.assertIn("--resume-training-state", command)
            self.assertIn("--skip-export", command)
            self.assertIn("--amp", command)

            # Completed state + summary + checkpoint skips redundant distillation.
            (transformer_out / "distillation-summary.json").write_text("{}\n", encoding="utf-8")
            with (
                patch.object(pipeline, "inspect_resumable_state", return_value="completed"),
                patch.object(pipeline, "run") as run_mock,
            ):
                pipeline.stage_distill_transformer(args)
            run_mock.assert_not_called()

    def test_export_transformer_and_pii_stages_build_expected_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            (work_dir / "train.ndjson").write_text('{"text":"Unique leak-free parcel alert 5511","label":"spam"}\n', encoding="utf-8")
            (work_dir / "transformer-model/checkpoint").mkdir(parents=True)
            (work_dir / "pii-model/checkpoint").mkdir(parents=True)

            with patch.object(pipeline, "run") as run_mock:
                args = pipeline.parse_arguments([
                    "export-transformer",
                    "--work-dir", str(work_dir),
                    "--runner", "python",
                    "--version-transformer", "signal-colab-v2",
                    "--release-sequence", "9",
                    "--minimum-app-build", "35",
                ])
                pipeline.stage_export_transformer(args)
                cmd = run_mock.call_args.args[0]
                self.assertEqual(cmd[:2], [sys.executable, "export_checkpoint.py"])
                self.assertEqual(cmd[cmd.index("--version") + 1], "signal-colab-v2")
                self.assertEqual(cmd[cmd.index("--release-sequence") + 1], "9")

            with patch.object(pipeline, "run") as run_mock:
                args = pipeline.parse_arguments([
                    "train-pii",
                    "--work-dir", str(work_dir),
                    "--runner", "python",
                    "--skip-export",
                    "--amp", "auto",
                    "--pii-version", "pii-colab-v9",
                ])
                pipeline.stage_train_pii(args)
                cmd = run_mock.call_args.args[0]
                self.assertEqual(cmd[:2], [sys.executable, "train_pii.py"])
                self.assertIn("--skip-export", cmd)
                self.assertIn("--amp", cmd)
                self.assertEqual(cmd[cmd.index("--version") + 1], "pii-colab-v9")

            with patch.object(pipeline, "run") as run_mock:
                args = pipeline.parse_arguments([
                    "export-pii",
                    "--work-dir", str(work_dir),
                    "--runner", "python",
                    "--pii-version", "pii-colab-v9",
                    "--install-ios",
                ])
                pipeline.stage_export_pii(args)
                cmd = run_mock.call_args.args[0]
                self.assertIn("--export-from-checkpoint", cmd)
                self.assertIn("--install-ios", cmd)

    def test_colab_setup_script_and_notebook_contracts(self) -> None:
        base_reqs = setup_colab.REQUIREMENTS_BASE.read_text(encoding="utf-8")
        # Must never overwrite Colab's preinstalled CUDA torch.
        req_packages = [
            line.split(">=")[0].split("==")[0].split("<")[0].strip().lower()
            for line in base_reqs.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertNotIn("torch", req_packages)
        self.assertIn("transformers", req_packages)
        self.assertIn("sentence-transformers", req_packages)

        cmd_no_coreml = setup_colab.build_pip_command(with_coreml=False)
        self.assertIn("--upgrade-strategy", cmd_no_coreml)
        self.assertIn("only-if-needed", cmd_no_coreml)
        self.assertNotIn(str(setup_colab.REQUIREMENTS_EXPORT), cmd_no_coreml)

        cmd_coreml = setup_colab.build_pip_command(with_coreml=True)
        self.assertIn(str(setup_colab.REQUIREMENTS_EXPORT), cmd_coreml)

        self.assertEqual(setup_colab.recommend_training_config(40.0, True), {"device": "cuda", "amp": "bf16", "batchSize": 32})
        self.assertEqual(setup_colab.recommend_training_config(15.0, False), {"device": "cuda", "amp": "fp16", "batchSize": 16})
        self.assertEqual(setup_colab.recommend_training_config(None, False), {"device": "cpu", "amp": "off", "batchSize": 8})

        notebook_path = REPO_ROOT / "tools/pipeline/colab/sift_training_colab.ipynb"
        notebook = json.loads(notebook_path.read_text(encoding="utf-8"))
        self.assertEqual(notebook["nbformat"], 4)
        self.assertEqual(notebook["metadata"]["accelerator"], "GPU")
        code_cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
        self.assertGreaterEqual(len(code_cells), 5)
        for index, cell in enumerate(code_cells):
            source = "".join(line for line in cell["source"] if not line.lstrip().startswith("!"))
            ast.parse(source, filename=f"colab_cell_{index}")


if __name__ == "__main__":
    unittest.main()
