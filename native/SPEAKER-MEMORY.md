# Native speaker-memory boundary (V1.2)

**Shipping state: unavailable.** There is no production acoustic grant factory, downloadable model, enabled worker, or voice-profile database in this change. Ordinary local/cloud transcription uses its existing controls. A recording consent, a text-model grant, and a speaker grant are not interchangeable. The trusted workbench can read the constant `speakerMemory` status (protocol version 1; diarization and voice profiles unavailable); no script message opens a vault or enables matching.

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

**Release limitation:** no real speaker identification, acoustic accuracy, minimum macOS 26 test run, signed two-build Keychain upgrade, provider license clearance, or user authorization for a field corpus was established here. A31–A34, A37, A40–A41 and G0–G4 must not be declared passed from these fixtures. Do not enable recording-time processing, profile persistence, matching, or named output on the basis of this report.
