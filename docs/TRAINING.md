# Training Pipeline Guide

This is the authoritative operating guide for training the classic model and
publishing the Premium transformer model. For architecture background, see
`agents/architecture.md`; for taxonomy rules, see `docs/TAXONOMY.md`.

## 0. Prerequisites

- macOS with full Xcode 16. Create ML requires the full Xcode installation;
  `xcode-select --install` is not enough.
- `pnpm install` at the repository root.
- [uv](https://docs.astral.sh/uv) for transformer training, PII training, and
  model-level curation filters.
- Optional CloudKit server key for fetching user-submitted samples.

```bash
export CLOUDKIT_KEY_ID=<key id created in the CloudKit console>
export CLOUDKIT_PRIVATE_KEY=~/.keys/sift-ck.pem
```

## 1. One-Command Pipeline

```bash
pnpm pipeline -- all --install-ios
```

This runs `fetch-public -> fetch-remote -> curate -> train-classic ->
train-transformer`. Artifacts are written under `build/pipeline/`.
`--install-ios` installs the classic and a local bundled Premium transformer
into `apps/ios/GeneratedModels/` for device validation. Production transformer
distribution still uses the upload flow in section 2.5.
Without CloudKit credentials, `fetch-remote` skips politely; use
`--require-remote` to make missing credentials a hard failure.

For a production CloudKit refresh, make the remote input mandatory and keep
the resulting candidate versions distinct from the installed release:

```bash
pnpm pipeline -- all \
  --cloudkit-env production \
  --require-remote \
  --version-classic maxent-cloud-v21 \
  --version-transformer signal-cloud-v17
```

The pipeline prints the exported row count and label distribution before
curation. Do not promote the generated transformer until it passes the gate for
its publishing track, described in section 2.5.

Common variants:

```bash
pnpm pipeline -- all --skip fetch-remote            # Fully offline
pnpm pipeline -- all --strict-audit                 # Fail if zh/en/ja coverage is insufficient
pnpm pipeline -- curate --model-filter off          # Lightweight curation rerun without uv
pnpm pipeline -- train-transformer --device mps     # Force a training device
```

## 2. Step-By-Step

### 2.1 Fetch Data

```bash
pnpm pipeline -- fetch-public \
  --per-label 80 --core-per-label 60 --intl-per-label 16 --public-per-label 500 \
  --public-source-policy curated
pnpm pipeline -- fetch-remote --cloudkit-env production
```

`fetch-public` builds synthetic seed data for all zh labels, all en/ja labels,
and core categories in es/pt/fr/de/ru/ko/id/vi/th, then downloads public
datasets.
The default source policy keeps only datasets with explicit reuse terms and
preserves `source`/`sourceLabel`/`language` provenance in every generated row.

### 2.2 Curate And Audit

```bash
pnpm pipeline -- curate --model-filter auto --strict-audit
```

Two filters run:

1. **Rule-level filter** using only the standard library: taxonomy validation,
   normalization, length limits (8-500), low-information and repetition
   heuristics, placeholder rehydration such as `{{PHONE}}` into deterministic
   synthetic values, exact and near-duplicate removal, cross-label conflict
   removal, and language allowlisting. Rehydration never attempts to recover
   the submitted original; that would be both impossible and a privacy breach.
2. **Model-level filter** with `--model-filter auto|on` and uv: a centroid
   embedding margin filter. Rows with margin < `--hard-floor` (-0.15) are
   rejected; gray-zone rows in `[hard-floor, 0)` keep the top
   `--gray-keep` share per label (70% by default); rows with margin >= 0 are
   kept. This reduces noise while retaining likely correction samples.

Before model filtering, `--max-rows-per-source-label-language 500` applies a
deterministic concentration cap. The report includes source/label/language
buckets and template-cluster concentration so row count cannot hide repeated
expressions from one corpus. Use 160 only for an explicit aggressive-pruning
experiment and re-run every external holdout before promotion.

Outputs are `train.ndjson`, `rejected.ndjson` with rejection reasons and
margins, and `curation-report.json` with source counts, rejection counts, and
label-by-language matrices.

After reviewed augmentation, the pipeline runs a conservative semantic prune
on the complete candidate corpus. Rows are compared only within the same label
and language; cosine similarity >= 0.96 removes the lower-priority repetition.
Reviewed boundary rows are protected, observed/public examples outrank generic
synthetic wrappers, and each label/language bucket retains at least 20 rows.
The same embedding pass fails when a same-language pair in different labels is
at least 0.96 similar. This prevents semantic duplicates from quietly training
two categories while leaving genuinely multilingual translations independent.

Audit rule: every label must have at least `--min-core-rows` rows (default 10)
in each of zh/en/ja. With `--strict-audit`, failures exit with code 2. To audit
any dataset directly:

```bash
python3 tools/transformer-trainer/curate_dataset.py \
  --inputs some.ndjson --audit-only --strict-audit
```

### 2.3 Train The Classic Model (Create ML)

```bash
pnpm pipeline -- train-classic --version-classic corpus-0.2 \
  --algorithm-classic maxent --install-ios \
  --classic-baseline-model /path/to/published/SiftSMSClassifier.mlmodel
```

`--language auto` trains as a single language when at least 90% of the corpus is
one language; mixed corpora train language-independently. The validated default
classic architecture is Create ML MaxEnt. `bert` and `auto` are available for
comparison, but they underperformed MaxEnt on the current 53-label small SMS
dataset. Change `--split-seed-classic` when rechecking generalization; do not
trust only the default seed 42.

The automated curation stage always isolates the classification, promotion,
billing/card, conversation, Feizhu transaction, and cruise ticketing external
holdouts before training. It also isolates the general blind set and every
versioned `generalization-acceptance-v*.ndjson` set (currently v1-v20). These
sets are cumulative: a new boundary version does not replace an older one.
For a custom candidate assembled outside
`pnpm pipeline`, use the same mandatory isolation helper. `--supplement` is
repeatable so independently reviewed boundary sets do not need to be merged by
hand:

```bash
python3 tools/apple-trainer/Scripts/prepare_classic_candidate.py \
  --base build/pipeline/mmbert-fixed-train-dense60-boundary-v3.ndjson \
  --supplement build/pipeline/synthetic-tri-180-promotion-v8.ndjson \
  --supplement tools/apple-trainer/Training/feizhu-boundary-supplement.ndjson \
  --holdout tools/apple-trainer/Evaluation/classification-regressions.ndjson \
  --holdout tools/apple-trainer/Evaluation/promotion-regressions.ndjson \
  --holdout tools/apple-trainer/Evaluation/billing-card-regressions.ndjson \
  --holdout tools/transformer-trainer/Evaluation/conversation-regressions.ndjson \
  --holdout tools/apple-trainer/Evaluation/feizhu-boundary.ndjson \
  --holdout tools/apple-trainer/Evaluation/cruise-ticketing-boundary.ndjson \
  --labels promotion,carrier.promotion,carrier.billing,carrier.data_reminder,transaction.message,transaction.order,transaction.points,finance.bank,finance.consumption,finance.credit_card,finance.refund,finance.insurance,travel.ticketing,spam \
  --out build/pipeline/classic-transformer-promotion-v8.ndjson \
  --report build/pipeline/classic-transformer-promotion-v8.report.json
```

The script rejects exact and digit-normalized near duplicates before either
classic or transformer training. The current Classic
`maxent-generalization-v52-full-r35` has 53 labels and scores 98.97% raw fixed,
98.67% raw promotion (100% action), 100% billing/card raw and action, and 100%
conversation. All 27 external suites are non-regressing against the previous
published r32 and local r34. The reviewed Feizhu/cruise boundary suite is 100%
with zero benign or transactional messages routed to junk.
`BuiltinModels.lock.json` pins the archive together with `pii-boundary-v8`.
See [the r35 release record](engineering/classic-r35-release.md) for corpus
identity, detailed results and reproduction instructions.

Classic candidates must keep billing/card raw accuracy at or above 90% and
billing/card action accuracy at or above 95%.
Generalization selection prioritizes production action behavior over the
trainer's internal validation split. Fixed, Promotion, Billing/Card and
Conversation must not regress against the published Classic in either raw
labels or final actions. On the additional generalization suites, a candidate
may lose at most three absolute percentage points against the release, but any
benign or transactional message routed to junk is a hard failure regardless of
aggregate accuracy. New shadow failures
must be addressed with independently worded training variants while the shadow
rows themselves remain isolated.

`pnpm pipeline -- train-classic --install-ios` runs the real compiled model
through `NLModelTextClassifier`, `CascadingClassifier`, and
`MessageFilterEngine` before copying it into `GeneratedModels`. The artifact
suite blocks installation unless Fixed, Promotion, Billing/Card, Conversation,
and unsafe junk-action gates pass. A second production action-suite pass then
requires perfect raw-label and final-action accuracy, plus zero unsafe junk
routes, on the reviewed Feizhu and cruise ticketing boundary sets before
installation.

Installation also requires `--classic-baseline-model` pointing to the source
model from the published built-in ZIP. Its SHA-256 must match
`BuiltinModels.lock.json`; the local `GeneratedModels` candidate is not an
acceptable substitute. The pipeline evaluates both artifacts with the same
runtime and holdouts and writes `baseline-comparison.json`. Reports bind the
model hash, dataset hashes and confidence threshold so unrelated or stale
scores cannot qualify a replacement. A new version is required for installation.

Use `--classic-training-input PATH` for a separately reviewed Classic corpus;
it still passes all holdout isolation checks. `--validation-fraction-classic 0`
can train on all isolated training rows once external evaluation is available.
This never adds external holdout rows to training. Trainer manifests record
the input SHA-256, actual split seed and validation fraction instead of relying
on a manually named version such as `seed29`.

Training prints the weakest 12 labels and the top confusion pairs. Use those
reports as the main improvement loop: add targeted templates or samples, then
retrain.

### 2.4 Train The Transformer (mmBERT -> Core ML)

```bash
pnpm pipeline -- train-transformer \
  --version-transformer signal-v4-generalization-v50-r32-distilled-12l \
  --release-sequence 4 --minimum-app-build 19
```

- `--device auto` selects cuda (NVIDIA or AMD ROCm), then mps (Apple Silicon),
  then cpu. For ROCm, first install the matching PyTorch wheel, for example:
  `uv pip install torch --index-url https://download.pytorch.org/whl/rocm6.2`.
- Default backbone: `jhu-clsp/mmBERT-small`, a ModernBERT architecture with a
  metaspace BPE tokenizer. Override with `--backbone`.
- Every run writes `transformer-model/checkpoint/` and `training-report.html`
  with loss curves, per-label accuracy, and confusion pairs.
- Size controls include `--quantize int8` and experimental
  `--truncate-layers N`. Do not reduce layers when the full model meets the
  device memory and latency gates, because that trades away quality without a
  release benefit. The BPE tokenizer
  is exported as the memory-mapped
  `SiftSignalModel.tokenizer.siftbpe` artifact.
- The current mmBERT backbone has a 256,000-token vocabulary and a 384-wide
  embedding. At W8, that embedding alone is about 98.3 MB. Before removing
  encoder layers, evaluate 96k and 64k zh/en/ja vocabulary-pruned checkpoints:
  preserve special and byte-fallback tokens, derive vocabulary frequency only
  from the leak-free training corpus, remap retained embedding rows, then
  fine-tune and rerun every external holdout and device gate. Never use the
  fixed, promotion, billing/card, or conversation holdouts to choose tokens.
- The explicit-only `w8a32-channel-embedding-w4-block16-ptq` experiment keeps
  attention and MLP weights at W8 and quantizes only the token embedding to W4.
  It must remain release-ineligible until production Swift holdouts and fresh,
  post-prime physical-iPhone process measurements pass every existing gate.
  The device runner records the final-path installation prediction in
  `installation-prime.json`, exits that XCTest process, and records the next
  process's load in `runtime-benchmark.json`. Do not infer cross-process
  priming from two loads in one XCTest process.
- The exported `SiftSignalModel.manifest.json` includes
  `remoteArtifacts` and `downloadBytes`. `.mlpackage` is a directory package,
  so remote distribution downloads the listed files individually.
- Core ML export targets iOS 18.0. This is required for W4 per-block PTQ;
  exporting at an older deployment target makes Core ML reject block
  quantization before quality evaluation.
- The released `signal-v4-generalization-v50-r32-distilled-12l` student uses
  the current 53-label contract, a 22-layer teacher, and a 12-layer distilled
  Core ML graph (temperature 2, distill alpha 0.7). The selected W4A32 block16
  PTQ artifact (W4 weight-only with FP32 compute) is 108,748,513 bytes and scores 99.18% fixed, 100% promotion,
  100% billing/card, and 100% conversation. Its production MessageFilter
  action suite has zero benign/transaction-to-junk routes.
- The student passed the independent two-point distillation gate for fixed,
  promotion, billing/card, conversation, action, and zh/en/ja metrics. The
  release manifest is sequence 4/minimum build 19 and is published through the
  signed compatibility catalog as
  `signal-v4-generalization-v50-r32-distilled-12l-metadata-v2`; the model remains
  a dynamic Premium download.
- Premium candidates must score at least 98% on the isolated promotion set,
  at least 90% raw billing/card accuracy, and at least 95% billing action
  accuracy. Selection, download validation, and upload enforce the same floors.
  Among otherwise comparable candidates, selection now prioritizes the actual
  IdentityLookup cold-start P95 before steady-state inference latency.

#### 12-layer distillation experiment (2026-08-18)

The historical `signal-v15-cloudkit-distilled-12l` experiment used the released
22-layer v15 checkpoint as its frozen teacher. Its quantization tournament
produced the following download sizes and absolute two-point teacher gate
results:

| Candidate | Download bytes | Teacher gate |
| --- | ---: | --- |
| FP16 | 260,548,289 | Baseline only |
| W8A16 | 139,696,330 | Failed one readable MessageFilter action case |
| W4 block 16 | 93,540,690 | Failed: billing raw accuracy lost 3.33 points |
| W4 block 32 | 85,948,562 | Passed |

W4 block 32 matched the v15 teacher on fixed (99.37%), promotion (99.33%),
billing/card (93.33%), and conversation (100%) raw accuracy. Its fixed action
accuracy was 99.79%, an absolute loss of 0.21 points, with zero benign or
transactional messages routed to junk and all 17 readable cases passing.

That result is historical and not a release candidate. The student preserves
the old v15 output contract (51 taxonomy leaves plus abstention) and therefore
omits `government.reminder`; build 18 expects 52 leaves plus abstention. In
addition, Core ML Tools 9.0 on macOS 27 produced non-finite output for FP16,
W8A16, and both W4 candidates with `CPU_ONLY`, while `ALL` remained finite.
Every report in that historical run is explicitly `releaseEligible: false`.
The current 53-output retraining, device evidence, selection, and publication
are recorded above; do not reuse the legacy v15 artifacts.

### 2.5 Upload The Premium Sift Signal Model

The current app line reads the manifest first when a Premium user switches to the transformer:

```text
https://sift.alkinum.com/models/channels/v3/SiftSignalModel.channel.json
```

The legacy Sift 1.3 build continues to use the frozen `channels/v2` pointer,
which contains only releases compatible with build 18. Keep immutable model
artifacts under separate release directories and never add a newer release to
the legacy channel.

After accepting a training run, publish the selected candidate and its signed
compatibility catalog to the public directory behind that URL. The channel's
top-level release stays compatible with legacy single-release parsers. Build
16 and newer verify the separately signed `compatibleReleases` list and select
the highest release sequence compatible with their app build, OS, and model
ABI. Every list entry remains individually signed, and the catalog signature
prevents a valid newer entry from being removed or reordered.
Models are stored in the Cloudflare R2 bucket `sift-models` and served by the
`apps/site` route `/models/...`.

#### Publishing tracks and gates

The gate depends on who can receive the model. Beta and Dev are opt-in through
Developer Options, which App Store installs do not have, so they only need enough
evidence to test safely. Stable reaches customers, so it always needs a real device run.
A rebuilt model does not need a teacher.

| Track | Pointer | Who receives it | Required before publishing |
| --- | --- | --- | --- |
| Dev | `channels/v3/dev/` | Testers who choose it | Local qualification: exact decision parity with the evaluated checkpoint, and memory compared with the shipped model |
| Beta | `channels/v3/beta/` | Testers who choose it | Dev gate, plus a passed sealed comparison on leak-free rows |
| Stable, distilled | `channels/v3/` | All customers | Distillation contract, selected candidate, quality and action gates, physical-device evidence |
| Stable, rebuilt | `channels/v3/` | Customers on build 35 or later | Beta gate, plus physical-device evidence recorded as `deviceQualified` |

- Judge candidates first on serious errors: harmful missed, normal to junk, and
  normal to promotion. Overall action accuracy is a secondary check, because filing
  mix-ups between transaction and none dominate it.
- Use margins rather than one-row bars on small sets, and report paired differences.
- `validationMetrics` must clear the app's download floors: fixed 0.99, promotion 0.98,
  agreement 0.985. The publisher enforces the same floors. Routed releases report policy action,
  where commercial messages sent to junk count as correct.
- For Beta and Dev, `--selection` takes a `qualification.json` bound to the artifact
  hash. A device run is recommended and recorded as `deviceQualified`, but not required.
- A routed rebuild on Stable needs `minimumAppBuild` 35 or later. Builds up to 34 keep
  the distilled model, because their app code rejects a rebuilt model on Stable.
- Keep `minimumAppBuild` at the first build that can run the model. Old builds read
  only their own pointer. Check the app-build ranges in the registry before publishing.

- Recommended R2 object key prefix: `models/`.
- Public base URL used by the app: `https://sift.alkinum.com/models`.
- These must map one-to-one so
  `models/channels/v3/SiftSignalModel.channel.json` is publicly reachable.

Credentials must not be committed. Copy the dotenv sample and provide real
values locally:

```bash
cp .env.signal-model.example .env.signal-model
```

The upload script loads `.env.signal-model` from the repository root when
present. Use `--env-file /path/to/file` to choose another file or
`--no-env-file` to skip dotenv loading. The real `.env.signal-model` file
is git-ignored and must not be committed.

Uploads use Wrangler from `apps/site`. Sign in with
`pnpm -C apps/site exec wrangler login`, or set `CLOUDFLARE_API_TOKEN`. No S3 access
keys are needed. First run a dry-run to validate the manifest, hashes, and total byte size:

```bash
pnpm upload:transformer-model -- \
  --model-dir build/pipeline/transformer-model/quantization-tournament/candidates/w4a32-block16-ptq \
  --selection build/pipeline/transformer-model/quantization-tournament/selected-candidate.json \
  --dry-run
```

Upload to R2:

```bash
pnpm upload:transformer-model -- \
  --model-dir build/pipeline/transformer-model/quantization-tournament/candidates/w4a32-block16-ptq \
  --selection build/pipeline/transformer-model/quantization-tournament/selected-candidate.json \
  --r2-bucket "$SIFT_MODEL_R2_BUCKET" \
  --verify-http
```

To publish to Dev or Beta, add `--track dev` or `--track beta` and pass the
qualification file as `--selection`.

The publisher preserves and verifies the currently published channel history
by default. When bootstrapping the catalog from an older single-release
channel, add each older immutable manifest once:

```bash
pnpm upload:transformer-model -- \
  --model-dir build/pipeline/transformer-model/quantization-tournament/candidates/w4a32-block16-ptq \
  --selection build/pipeline/transformer-model/quantization-tournament/selected-candidate.json \
  --compatible-release-manifest-url https://sift.alkinum.com/models/releases/signal-v2-boundary-v15/SiftSignalModel.manifest.json \
  --r2-bucket "$SIFT_MODEL_R2_BUCKET" \
  --verify-http
```

Never use `--no-preserve-channel-history` for a production publication. It is
only for isolated fixtures and local static-directory tests.

To repair signed metadata while preserving previously accepted model bytes,
use a new `--release-id` with `--reuse-artifacts-base-url` pointing at the old
immutable release directory. The publisher verifies every public artifact by
SHA-256 and byte count, and refuses to change the release sequence, app-build
range, OS floor, ABI, or download size. This metadata-only path avoids
overwriting or duplicating model weights. The current sequence-4 repair is
`signal-v4-generalization-v50-r32-distilled-12l-metadata-v2`, which reuses
`signal-v4-generalization-v50-r32-distilled-12l` and advertises the W4A32/FP32
runtime contract.

You can also copy to a local publish directory:

```bash
pnpm upload:transformer-model -- \
  --model-dir build/pipeline/transformer-model/quantization-tournament/candidates/w4a32-block16-ptq \
  --selection build/pipeline/transformer-model/quantization-tournament/selected-candidate.json \
  --dest-dir /path/to/public/models
```

Other object stores or CDNs can still use an upload command template. The script
runs the template once for the manifest and once for every `remoteArtifacts`
file, supporting `{src}`, `{path}`, `{content_type}`, and `{cache_control}`:

```bash
pnpm upload:transformer-model -- \
  --model-dir build/pipeline/transformer-model/quantization-tournament/candidates/w4a32-block16-ptq \
  --selection build/pipeline/transformer-model/quantization-tournament/selected-candidate.json \
  --base-url https://sift.alkinum.com/models \
  --upload-command 'rclone copyto {src} r2:sift-models/models/{path}' \
  --verify-http
```

Release acceptance:

1. `--dry-run` must pass, and `upload bytes` should match the current Core ML
   export size.
2. Existing immutable release URLs are downloaded and compared byte-for-byte;
   publication resumes only when their SHA-256 and byte count match. A
   different object at the same release URL aborts the release.
3. With `--verify-http`, every immutable release object is downloaded through
   the public route and fully verified before the mutable channel pointer is
   uploaded. The channel is then downloaded and verified separately.
4. The channel top level must remain usable by the oldest retained app build.
   A current app must select the highest compatible signed catalog entry, while
   a newer incompatible entry must produce an App Store update prompt instead
   of replacing or deleting the installed model.
5. On device, selecting Sift Signal while not purchased should open the Premium
   purchase flow only. After purchase, selecting Sift Signal should start the
   download. Expensive or Low Data Mode networks should show the traffic prompt.
6. Until download and checksum validation complete, the extension must keep
   using the classic model. It switches only after validation.
7. On the available physical release device, the production message-filter
   engine must pass the cold/warm latency, fallback, watchdog, jetsam, and
   positive-memory-drift gates using the manifest's compute-unit policy.

### 2.6 Incremental Fine-Tuning

```bash
pnpm pipeline -- finetune          # Resume the latest checkpoint, LR 1e-5
pnpm pipeline -- finetune --resume-from build/pipeline/transformer-model/checkpoint \
  --learning-rate 5e-6
```

Flow: new data -> `curate` -> `finetune`. This classification task has no
separate reward signal; the practical equivalent is confidence-tiered curation
plus low-learning-rate supervised fine-tuning. Do not introduce true RL here.

### 2.7 Optional PII Redaction Model

```bash
cd tools/pii-trainer && uv sync
uv run train_pii.py --input ../../build/pipeline/train.ndjson --install-ios
```

The app unions model detections with context-aware deterministic rules. A union
can increase false positives, so `--install-ios` refuses models below 0.90 PII
micro F1 or above 2% clean-sentence FPR on either synthetic clean rows or the
fixed `Evaluation/clean-negatives.ndjson` set. Runtime uses whole-word average
probabilities with a 0.85 threshold. If the PII model is absent, pure rules run;
see `tools/pii-trainer/README.md`.

CloudKit-derived text has a second, dependency-free redaction pass before it
reaches curation. It covers contextual account/resource IDs, nicknames, and QQ,
WeChat, Weibo, Xiaohongshu, Douyin, Kuaishou, Zhihu, LINE, Telegram, Discord,
WhatsApp, Facebook, Instagram, TikTok, and Twitter/X handles while leaving ordinary
product/build/order identifiers visible. Curation records only a hash and length
for rejected remote rows. Any `{{...}}` token is then reverse-redacted with a
deterministic synthetic value; a fail-closed assertion prevents a token from
entering a classifier or PII model corpus. The fixed synthetic
`tools/pii-trainer/Evaluation/redaction-regressions.ndjson` set is split into
train/eval rows and is an additional install gate (contextual F1 >= 0.90,
clean-sentence FPR <= 0.02).

Vehicle plates are deliberately excluded from the PII model. They are redacted
only after complete regional-format and nearby-context checks pass, with shared
positive and hard-negative fixtures covering China, Japan, Europe, the US, and
Hong Kong. This keeps generic order numbers, flight numbers, product models,
company registrations, and student enrollment identifiers visible.

The accepted and published `pii-boundary-v8` Core ML INT8 result is 99.57% precision,
98.25% recall, 98.91% F1, 0/480 synthetic clean false positives, and 0/69
fixed zh/en/ja hard-negative false positives. Its contextual account/social
regression score is 91.67% F1 with 0/3 clean false positives. Compared with
v7, v8 adds explicit `@handle` spans and matched product/version negatives for
`wxid_*`, `demo_user_*`, and similar account-looking identifiers, while keeping
the install gate unchanged (PII F1 >= 0.90, both clean FPR gates <= 0.02).
Training covers comma-grouped amounts and currency placement in all three
languages while grouped points, scores, participants, views, and step counts
remain clean negatives. CODE positives are synthesized only with
authentication context, while ordinary error codes, product codes, SKUs, build
identifiers, and campaign references are clean negatives. Runtime also rejects
model CODE detections without explicit verification/OTP context.
`BuiltinModels.lock.json` pins v8 in the verified built-in archive.

### 2.8 Google Colab GPU Training Workflow

To offload GPU-intensive Transformer (`curate` / `augment` / `prune` /
`train-transformer` / `distill-transformer` / `finetune`) or PII (`train-pii`)
training to Google Colab (T4 / L4 / A100) while keeping macOS-only steps
(`fetch-public`, `train-classic`, Core ML quantization/runtime evaluation,
Swift artifact tests, and offline Ed25519 signing) local:

1. **Pack on Mac** into a SHA-256 verified archive:

   ```bash
   pnpm pipeline -- fetch-public
   pnpm pipeline -- colab-pack --bundle build/pipeline/sift-colab-input.tar.gz
   # Add --include-private-remote only when explicitly training on sanitized
   # CloudKit exports stored in private Google Drive.
   ```

2. **Run on Colab** using `tools/pipeline/colab/sift_training_colab.ipynb` (or
   `tools/pipeline/colab/setup_colab.py` + `sift_pipeline.py colab-all`).
   - `setup_colab.py` installs `tools/pipeline/colab/requirements-colab.txt` with
     `--upgrade-strategy only-if-needed` so Colab's preinstalled CUDA PyTorch
     is preserved.
   - Inside Colab, `sift_pipeline.py` automatically uses `--runner python` and
     defaults to `--skip-export` (PyTorch checkpoints only; pass
     `--export-coreml` + `setup_colab.py --with-coreml` to opt into Core ML
     export on Colab).
   - Pass `--work-dir /content/drive/MyDrive/SiftTraining/<run> --amp auto
     --auto-resume` to enable mixed precision (`bf16` on L4/A100, `fp16` on T4)
     and atomic epoch-boundary resume (`training-state.pt` / `distill-state.pt`)
     across Colab disconnects.

3. **Import and finish on Mac**:

   ```bash
   pnpm pipeline -- colab-import --bundle ~/Downloads/sift-colab-output.tar.gz --force
   pnpm pipeline -- export-transformer \
     --version-transformer <NEW_VERSION> --release-sequence 9 --minimum-app-build 35
   pnpm pipeline -- quantize-transformer \
     --version-transformer <NEW_VERSION> --release-sequence 9 --minimum-app-build 35
   # Or for a Colab-trained PII checkpoint:
   pnpm pipeline -- export-pii --pii-version <NEW_PII_VERSION> --install-ios
   ```

## 3. Multilingual Strategy Decision

**Decision: use one multilingual model, not per-language models.**

- Both model stacks are naturally multilingual: Apple contextual embeddings
  cover writing systems, and the transformer uses an mmBERT multilingual
  encoder. With 50 classes and tens to hundreds of samples per class, sharing
  category semantics across languages gives better per-language accuracy than
  splitting the data into thinner per-language models.
- Mixed-language SMS messages are handled naturally by one model. Three models
  would also triple size, extension memory pressure, switching logic, and
  maintenance cost.
- If one language lags, use the training report to locate weak labels, add
  templates or samples for that language, and run `finetune`. Do not split the
  model first.

**Sample language tagging is required and implemented in two places.** Device
locale is not text language, so the client uses `NLLanguageRecognizer` when
submitting samples and writes `textLanguage`. Curation-side language detection
is a fallback and cross-check. The field powers language quotas, audit matrices,
and per-language evaluation.

## 4. Artifact Inventory

| File | Destination |
| --- | --- |
| `build/pipeline/train.ndjson` | Input for both trainers |
| `build/pipeline/train.curated.ndjson` | CloudKit/public corpus after quality and diversity filtering, before augmentation |
| `build/pipeline/train.augmented.ndjson` | Full candidate after reviewed augmentation, before semantic pruning |
| `build/pipeline/augmentation-report.json` | Added/rejected generalization rows by label and family |
| `build/pipeline/pruning-report.json` | Semantic pruning counts, thresholds, protected rows, and cross-label audit result |
| `build/pipeline/pruning-rejected.ndjson` | Removed same-label semantic repetitions with retained representative |
| `build/pipeline/apple-model/SiftSMSClassifier.{mlmodel,manifest.json}` | App and extension classic model |
| `build/pipeline/transformer-model/SiftSignalModel.{mlpackage,tokenizer.siftbpe,manifest.json}` | Upload to `https://sift.alkinum.com/models/` for Premium on-demand download |
| `build/pipeline/transformer-model/checkpoint/` | Fine-tuning starting point |
| `build/pipeline/transformer-model/training-report.html` | Training report |
| `build/pii-model/SiftPIIDetector.*` | Optional app PII model |

After installing app artifacts, run `cd apps/ios && xcodegen generate` so the
Xcode project sees them. Transformer artifacts must not be committed to
`apps/ios/GeneratedModels/`; for local bundled debugging, edit `project.yml`
temporarily and remove that change before committing.
