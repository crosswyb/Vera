# Native speaker-memory boundary (V1.2 / 0.3.1)

**Shipping state: default-off opt-in.** On-device speaker diarization (`SpeakerWorker` with pinned CoreML LS-EEND + Community-1 models) and AES-GCM encrypted voiceprint storage (`SpeakerVault`) are bundled into `DesktopHost` behind an explicit default-off user setting and per-meeting consent. Developer-ID signed standard builds store domain master keys in macOS `login.keychain-db`; isolated custom `VERA_WORKBENCH_STATE_DIR` workspaces and unsigned local `ad-hoc` builds automatically isolate keys to workspace-scoped `0600` files without touching `login.keychain-db`. Ordinary local/cloud transcription uses its existing controls; a recording consent, a text-model grant, and a speaker grant are not interchangeable. Signed multi-machine / second-account `login.keychain-db` upgrades and real-meeting diarization accuracy remain explicit release-verification items outside offline unit tests.

## Reproducible engineering checks

Run `/bin/zsh native/scripts/test-speaker-native.sh` from the repository root on a supported Apple Silicon Mac. This is also invoked by the standard native smoke suite. It uses synthetic non-speech samples, private temporary directories and a key provider compiled **only into the test executable**. It does not open a real microphone, use the default Keychain, or send network requests.

- **U2 capture.** The original buffers continue through recording and transcription. When a scoped fixture feed exists, at most eight immutable, bounded native windows await an independent consumer; capture never waits for IPC. The source sample clock includes any leading fill, and suspected bleed is tagged on the original, not inferred from the ASR copy. Wrong track/epoch/rate, ranges crossing the consent boundary, old windows and stopped grants cannot be claimed. Exact gap metadata is bounded; too many holes require a new *authorized* rescan, not guessed coverage.
- **U2 transport comparison.** A: capture helper starts worker with explicit stdin/stdout pipes, then forwards its synthetic result over a dedicated private local socket. B: host starts helper and worker separately; the helper sends to the worker over a private local socket and the host receives the worker's result directly. The kernel peer UID/PID must match the expected live child on both socket endpoints. Each frame is bounded and grant-scoped; a partially written frame closes the link. Neither design inherits an extra cross-generation descriptor or uses a general event/log channel.
- **U5 storage.** The host selects private directories and opaque IDs, never URLs supplied by a webpage. The master key for an approved domain is a nonsynchronizing, file-Keychain SecItem under the same service/account for first creation and subsequent explicit queries. A missing key, locked keychain or denied request cannot create a new key. An injected isolated provider is used by tests only. Encrypted blobs, including temporary writes, use CryptoKit AES-GCM with project, owner, domain, profile, source, model generation and version bound as authenticated data. A completed encrypted write is not permission to read: the host's fresh ledger/owner-session check is also required. The host retains no decrypted sample cache and can irreversibly invalidate an open handle. Cleanup operates on managed UUID names, never follows links, and is idempotent.

### Evidence and limits

On an M5 Pro (24 GB, macOS 27.3), ordinary capture with and without a stalled synthetic feed saved **exactly 6,400 frames** per run; the CAF was reopened and its tail decoded. The independent stop/recovery smoke also passed. Parallel runs are not performance benchmarks.

For illustration, one paired launch (24 × 4096 identical synthetic bytes per topology) yielded:

| Topology | First marker incl. launch | Child exit/join | Helper peak RSS | Worker peak RSS | Unexpected gaps |
|---|---:|---:|---:|---:|---:|
| A | 7.63 ms | 135.57 ms | 5,013,504 B | 4,308,992 B | 0 |
| B | 7.60 ms | 67.71 ms | 4,440,064 B | 4,456,448 B | 0 |

The fixture also exercised a stalled receiver, forced child termination, overlapping authorization generations on a new connection, an unexpected local peer, and independent post-stop launch. Raw capture passes through helper and worker in both proposals; **B avoids sending the worker's result through the capture helper**. Prefer B for the next integrated trial on these grounds, not on millisecond differences in this tiny fixture. Host memory, total model RSS, real first speaker output, long recordings, and transcriber/recording-save P95 were **not** measured. The normal-load test uses lossless paced transport; backpressure is tested separately with bounded drop/disconnect.

Native storage tests covered withheld/pre-commit state, recovery of an interrupted encrypted temporary, owner/project/model separation, duplicate-write refusal, rejection of missing/locked keys, successful reopen with the original synthetic key, session invalidation, immediate refusal after revocation, and selective/repeated deletion. They are not evidence from a signed upgrade or a second macOS account.

**Release limitation:** no real speaker identification, acoustic accuracy, minimum macOS 26 test run, signed two-build Keychain upgrade, provider license clearance, or user authorization for a field corpus is established by these synthetic fixtures alone. A31–A34, A37, A40–A41 and G0–G4 must not be declared passed solely from offline synthetic smoke tests; shipping builds keep speaker processing default-off and require explicit user opt-in plus independent release-gate verification.

### Reconciliation and active consent fencing

`DesktopHost` coordinates on-device speaker diarization and voiceprint enrollment through `SpeakerLocalCoordinator` only after explicit user opt-in and per-meeting consent. The coordinator persists operation state before staging a version, serializes its ledger decisions with native commits, and keeps the current consent/directory identities across normal restarts. The native contract is:

1. Reserve the immutable sample version in the current host ledger; `stage` verifies reservation before and after writing. A directory-bound local receipt pins this exact source/model/version and the staged inode before encrypted bytes are written. No-replace publication and a directory sync precede acknowledgement.
2. If a complete publication was not acknowledged, `verifyPublishedStage` confirms the still-reserved exact version without promoting it. Only a separate current ledger commit can enable `read`. An interrupted pending blob is never promoted during reopen.
3. To forget/revoke, the ledger first denies use and then authorizes the exact cleanup. A cleanup-only handle is incapable of invoking the key provider. It removes only inode-matched files with persistent receipts in the original private directory, syncs even when files were already absent, and retains the minimal receipt for retries. Unregistered/replaced objects are not guessed or swept. A failure before the inode receipt was safely written can leave an empty placeholder; leave it quarantined rather than claiming deletion.
4. Persist the concrete file-Keychain path/identity at creation; missing/replaced targets never re-resolve to the current default. Normal reopen verifies the no-backup attribute; cleanup-only reopen can still remove registered encrypted files if the attribute was lost. Deleting local encrypted objects does **not** prove Keychain item deletion. The chosen mechanical file identity can change during an actual Keychain migration; signed A41 must check the supported upgrade, and blocked paths require explicit owner recovery.

Each native channel is scoped to project, meeting, epoch, track, exact purpose, consent generation and deadline. A change closes the connection; active reversal invalidates the side feed without affecting the current recorder. A result lease can reach the host's serialized apply closure only after the scope is rechecked; the result payload stays in the channel, not in a caller's receipt. A timer closes expired connections even when no one polls. These native primitives are exercised through real IPC with synthetic input, and `SpeakerLocalCoordinator` enforces the same consent boundaries in default-off opt-in shipping builds.

### Local model laboratory (separate from shipping `--production-mode`)

On an Apple Silicon development Mac, pass the already independently approved and staged **exact** LS-EEND DIHARD III `.mlmodelc` to `/bin/zsh native/scripts/test-speaker-worker-lab.sh /path/to/bundle.mlmodelc`. The lab script never takes a meeting or sound file. It compiles a separate `VERA_SPEAKER_WORKER_LAB` executable in private scratch space and instantiates a real host session, separate synthetic PCM feeder, and CoreML inference process. Without `--production-mode` (used by `DesktopHost`'s opt-in `SpeakerLocalCoordinator`), an unflagged `SpeakerWorker` invocation exits immediately (`exit(78)`); app bundle scripts never bundle CoreML model weights inside the `.app` (models are downloaded/imported on demand with pinned SHA-256 verification).

- The approved [model bundle](https://huggingface.co/FluidInference/ls-eend-coreml/tree/28ce1b1f8ef186729df63b3886fbaae7bc10c4a1) is locked to five hashed compiled payload files, which the worker checks before CoreML loads. Model directories are copied to a private test root; unknown files, links, alternate graphs and incorrect hashes are not loaded. No app download or third-party runtime is used.
- The prototype consumes 800 samples at a time, mono Float32 at 8 kHz. It produces candidate log-mel/cumulative normalization/context features, follows the step graph's six recurrent tensors and nine-frame warmup, and sends grant-scoped source intervals and anonymous slot indexes only. Missing source intervals reset recurrence rather than joining across holes. Its thresholds, exact preprocessing parity, tail flush, time alignment and effectiveness are **not validated** for real use.
- The native host session opens only a private Unix result socket to its expected child PID. The worker accepts only the separately launched synthetic feeder's UID/PID. Results undergo a new host consent check immediately before consumption, no raw PCM, features, template vectors, names or traces are written to stdout, and stopping/revocation does not wait for this process on the audio queue.
- An independently authorized local replay uses a new scoped worker, not the live grant or old state. Laboratory replay uses fresh synthetic PCM, not an actual archived meeting and not a substitute for A32. We did not build an embedding pooler: preprocessed short/padded sounds and any inferred mask remain unqualified until compared against the frozen reference. No matchable short-window embeddings are produced.

### Native plus SQLite receipt rehearsal

Run `/bin/zsh native/scripts/test-speaker-vault-wire.sh <Vera Python> <isolated checkout containing the synthetic speaker profiles API>`. The runner opens a numeric loopback Werkzeug listener over an ephemeral test database. The Swift host authenticates with the dedicated **vault** capability, claims a single opaque sample/version, writes the AES-GCM vault on disk, and then sends the preparation/activation receipts. The host accepts only the bounded, typed HTTP replies and rejects redirects. Neither PCM nor template bytes travel to Python or WebKit. Fixture process arguments and logs do not contain the capability or sample material.

The rehearsal changes the backend boot epoch after preparation to prove rejection of an old activation. A new host process checks the existing published inode, then reactivates only after a fresh lease; it does not rewrite the ciphertext. Another sample is withdrawn just before the server's receipt transaction; the host cannot activate it. A third native process can remove the exact registered encrypted sample after the relevant logical scope is frozen, without needing a key. Backend `removed` follows successful durable removal, not a job enqueue or an absent key. The fixture declares the exact physical generation independently of the cleanup lease's new logical version.

This laboratory bridge (`SpeakerVaultLabBridge`) is compiled only with `VERA_SPEAKER_VAULT_LAB`. The Python fixture assigns synthetic project/owner/domain identifiers and a native-only test key. In shipping builds, `SpeakerLocalCoordinator` binds these identities and private physical generations to durable owner-authorized records behind default-off opt-in controls; no handwritten profile, direct browser vault access, plaintext fallback or raw-source access is permitted.

### Same-source capture acceptance

Only a QA bundle with both `VERA_SPEAKER_QA` and `VERA_SPEAKER_WORKER_LAB` offers the native “运行合成采集验收（不使用麦克风）” menu. This is not a WebKit bridge action. Run it with an independently verified SwiftPM `SpeakerWorker` under QA resources and the pinned CoreML bundle copied explicitly to the isolated QA workspace. No weight is downloaded. The menu runs the same `AudioCore.start/stop` state machine, with the only replacement being a local tone source; it does not start a physical audio helper, an ASR service or a transcription provider. `test-speaker-qa-capture.sh` invokes the same menu implementation without fronting an App window.

The capture, ordinary recording, and each of the two synthetic speaker trials saved and decoded 19,200 frames. The final original 800 samples matched across baseline, normal, withdrawn and unavailable-model trials; each emitted one normal saved-recording event and zero speaker data on the ordinary event path. The authorized trial reported 15 online anonymous intervals plus 9 after an explicit normal-close control emitted only after recorder stop; its last interval ended exactly at the last authorized frame. A parallel withdrawal trial had 9 results before withdrawal and 0 after it; recording continued until ordinary stop. When the model was unavailable the same recording completed with no results. This is a paced engineering fixture, not release latency, real-microphone, real ASR or production performance evidence.

Model contract: the pinned conversion uses a 1024-point FFT; Audio-WestlakeU FS-EEND’s streaming reference at `adcdde1327bc731cc4e718aa009b8d78317388e5` derives 256 for the same nominal 200-sample window. We did not silently substitute one contract for the other. On six seconds of independent synthetic chirps the 60 × 345 feature comparison had absolute P95 0.446305 and worst frame cosine 0.84223; applying both representations to the same converted graph yielded absolute logit P95 0.00029838, max 0.01290344, and 0/60 changes at the laboratory threshold. This is not parity with the training checkpoint, independent real-speech qualification, or grounds for an identity threshold. Normal close has nine steps of right-context flush using zeros; these samples never enter recording or extend authorization.

### Selected audio sample rehearsal

The optional third argument to `test-speaker-vault-wire.sh` is the local Community-1 graph folder at [fixed model ref 7eab74f3](https://huggingface.co/FluidInference/speaker-diarization-coreml/tree/7eab74f3463c736418d0eb10296261ae581146c9). The additional rehearsal creates and confirms a local synthetic utterance on a sealed source archive, obtains the dedicated vault claim, and independently matches its project, meeting, segment, text revision, consent generation, source identity and exact time range. It reads only those samples in Swift, verifies the approved FBank and Embedding payloads before CoreML opens disposable copies, then seals the finite 256-float template in the native vault. Only the prepared/activated/removed receipts cross to the Python authority; it sees no template bytes. Test logs contain counts/status only.

The separately versioned short-window experiment implements the maintenance recipe documented in [FluidAudio at 7e73ea3](https://github.com/FluidInference/FluidAudio/blob/7e73ea3099706a21cf06e478c4440d1e9cdd0830/Sources/FluidAudio/Diarizer/Offline/Extraction/OfflineEmbeddingExtractor.swift#L237-L252): repeat **only** the authorized 3–8 second segment to ten seconds and use all 589 mask weights. A separate generation uses the exact full ten-second source; it cannot silently accept a shorter clip. The laboratory corpus deliberately puts different audio outside the selected 4 seconds. The selected-and-repeated pipeline matched the independent real 10-second repeated fixture (maximum element delta ≤ 1e−5) and differed from zero-fill (> 0.001). It is a preprocessing engineering check, **not** original independent PyTorch parity or evidence that one 4-second sample represents multiple independent utterances. Shipping builds keep enrollment, archive analysis, and live matching disabled by default until explicitly turned on by the user.

### A32: sealed archive track, not the merged playback file

Run `/bin/zsh native/scripts/test-speaker-a32-archive.sh <Vera Python> <isolated checkout with verified archive receipt> [<pinned Community-1 graphs>]`. The source environment must contain the ordinary backend archive receipt change that preserves the exact verified AAC single-track identity. The script does not synthesize or supply a forged receipt: it creates two synthetic CAF tracks through Vera's recording registration, closes the epoch, runs the normal archive/merge workers, and reads the **host-only scoped claim**. The older frozen candidate that discarded archive identities intentionally fails at this check. Its original raw CAF receipt is not accepted for an AAC file.

The native decoder binds the receipt to the same recording ID, source, capture epoch, fixed single-track filename, device, inode, size and modification time. It opens the descriptor under the trusted private directory (no symlink), uses that same descriptor for AudioToolbox, checks the native AAC container, mono source clock and packet table's **valid** frames, and rechecks the file and consent after decoding. Codec priming is not included in the time base. Only the selected native frames go into the Apple resampler; no adjacent real PCM is used to prime interpolation, no long/short window is silently lengthened, and off-sample cuts at fractional rates fail closed rather than rounding. The archive-qualified model generations are distinct from the original/loop-only ones.

Test fixture: genuine 8-second, 48 kHz synthetic single-track CAF and genuine archived AAC from Vera normal capture/worker. Both declared and returned 384,000 valid source frames. The authorized 1.25–5.25 s cut mapped exactly to `60000..<252000`, returning 64,000 normalized 16 kHz samples. CAF-to-AAC comparison and independent analytic-clock comparison both peaked at **0 samples** of offset; interior PCM cosine between encodings was approximately **0.99999978**. The model-free run proves codec/range behavior without loading weights. With the independently pinned graphs, a real typed loopback host claim went through archived AAC selection, native encrypted template staging, backend active acknowledgement, revocation and durable removal. Python and WebKit saw no template or sample bytes carried by that API.

Missing archive, corrupt replacement, old source-only evidence, the genuine merged playback file, old template generation, old authorization and revocation during decode are denied. The fixture does not qualify real microphones, real speakers, mixed-room acoustics, original-versus-archive identity accuracy, signed Keychain interoperability or any G0/G2 production gate. This harness is an offline QA command, not a menu activation of A32.

### Revocation after the processor has been turned off

The owner-only removal service is independent of feature grants and model
availability. Existing local consent and current checkpoint are required, not a
new grant. An owner can revoke one meeting or selected stored material. Meeting
deletion freezes its registered assets in the original transaction before
touching the filesystem. A missing authority checkpoint blocks removal of
affected assets and leaves a retryable pending status. With a valid checkpoint
but a missing vault, the anonymous meeting can be removed while the exact
encrypted erasure stays pending and the managed reading can be removed
independently. New processing and reading routes are not started by cleanup.

The former QA installation can boot the same private workspace in an isolated
maintenance mode with the normal Workbench serve entry point and
`--desktop --existing-speaker-cleanup`. This mode requires the verified existing
QA root and state; it starts no model, search, audio or delivery workers. The
trusted native parent receives a distinct temporary removal capability; WebKit
and the old vault/audio tokens cannot use it. To reopen an isolated QA App in
this mode, first quit its active instance, then launch the **same** bundle with
`--speaker-cleanup-only` (macOS `open -n /path/to/QA.app --args --speaker-cleanup-only`).
The window is titled “处理已关闭，只清理”; the normal installation does not accept
this option. The same workspace runtime lock rejects overlap with another
instance. No input supplies a filesystem path
for deletion. Only the two known QA vault generations are addressed, from an
opaque project, owner, sample and exact physical generation in the still-current
authorization ledger. The eraser does not initialize storage, invoke any key
provider or read template contents. It opens the native vault in erase-only mode
and requires the exact inode registration, or existing reservation proof for a
genuinely unallocated address. A missing directory, replaced asset or interrupted
receipt is reported as pending rather than nonexistent or removed.

The managed HTML eraser uses the existing private-directory/inode check and
streams its digest solely to decline unlinking an externally changed file. It
does not render, parse or return the document. Copied/exported files and external
backups are not affected. Never-issued samples are marked separately from
physically removed samples. To rerun the real isolated native/backend transition:

```sh
/bin/zsh native/scripts/test-speaker-cleanup-only.sh /path/to/vera-python "$PWD"
```

This test stages temporary synthetic ciphertext and managed readings with the
isolated old approved flow, restarts the ordinary backend with processing closed,
revokes and deletes two meetings, checks the unavailable-vault status, restores
the same original synthetic directory, and verifies actual inode removals and an
unaffected meeting. It is also wired into the offline native verifier. It does
not demonstrate a signed two-build, real-voice, second-account, or production
Keychain workflow.
