# Review follow-up

This file records the follow-up changes for the nine review items. It is a
maintenance note, not a claim that a real Hugging Face network session or a
Windows GUI session has been tested.

## Implemented

1. **Vazirmatn fonts:** `fonts/Vazirmatn-Regular.ttf` and
   `fonts/Vazirmatn-Bold.ttf` are bundled with the OFL license. Both Windows
   build paths already package `fonts/`; no build-time download is needed.
2. **SHA256 visibility and large files:** the queue has a SHA256 column with
   pending/verifying/verified/failed states and byte progress. Verification
   state is persisted with the queue. Interruption-safe restart recovery
   requeues saved pending/verifying checks from byte zero, and verification-only
   queue snapshots preserve the other download and verification rows.
   `verify_sha256_max_mb` optionally skips files above a threshold; zero verifies
   all files.
3. **Connection tuning:** one tuner and one connection limiter are shared by
   all files in a `TaskRunner`, and samples use aggregate `task.done_bytes`.
   Automatic tuning is bypassed whenever `speed_limit_mbps` is positive.
   Reset and 429 responses during URL resolution and Range probing are also
   reported to that shared tuner, so an early failure can reduce the task
   connection target before chunk workers start.
   The old per-file ceiling setting is migrated to the task-wide setting.
4. **GGUF KV estimate:** `hfd/gguf.py` reads bounded GGUF header/metadata
   prefixes with Range requests. It accepts `n_layer`, `n_head_kv`,
   `head_dim` and the standard GGUF aliases (`llm.block_count`,
   `attention.head_count_kv`, `attention.key_length`, etc.). K+V cache size
   is calculated from layers, KV heads, dimensions and dtype; it no longer
   depends on active MoE expert count. Quant variants in the same model
   family/scope share one bounded read; distinct model families are read
   concurrently (up to four workers), with per-family failure isolation. A
   parameter-based compatibility fallback is used only when metadata cannot be
   obtained.
5. **MoE yellow results:** the fit row explains that llama.cpp
   `--n-cpu-moe N` or `-ot` can place expert layers in CPU RAM, with the
   speed and RAM caveats. MoE detection also uses GGUF expert metadata.
6. **Disk-write serialization:** a local benchmark compared a shared handle
   protected by `_wlock` with independent unbuffered handles (6 threads,
   48 × 256 KiB blocks each, three measured runs after warm-up). Median
   times were **0.0448 s** versus **0.0338 s** (about **1.32×**). Production
   chunk workers now use independent handles; a separate handle is retained
   for fsync before resume JSON is saved. A writer which makes no progress now
   raises an error instead of acknowledging unwritten bytes. This was a local
   filesystem microbenchmark, not a real-network or physical-disk benchmark.
7. **Language changes:** importing `hfd.i18n` no longer forces Persian.
   Queue rows, picker rows, fit/MoE text and info labels are rebuilt when the
   language changes.
8. **Log panel:** filtering and copying operate on the visible plain-text
   records, including level/path/host/reason fields. Qt text blocks receive
   severity colors for errors, warnings and debug records without changing
   copied text.
9. **Reset 10054:** see the network note below.

## Reset `10054` / network reset

`10054` (`WSAECONNRESET`) can be caused by the ISP, VPN/proxy, DNS resolver,
CDN/mirror path, or a connection being closed upstream. It is **not solely
an application-code fix**. Try, in order:

- test with VPN/proxy disabled or with a different network path;
- try a different DNS resolver and retest;
- compare the official Hugging Face endpoint with the configured mirror;
- if using a mirror, change `hf_endpoint` in Settings to the official endpoint
  or another reachable mirror. Remember that a third-party mirror can see the
  token when resolving files.

Authentication does not improve pure public-download throughput. If a token
is required for a gated/private repository, a fine-grained read-only token on
the main account is sufficient; do not create a broader token just to increase
download speed.

## Verification status

The offline suite covers the new parser, shared/parallel GGUF metadata reads,
Range credential handling, SHA state and restart recovery, large-file skipping,
early resolve/probe tuner notification and tuner/limiter interaction,
no-progress writes, MoE fit guidance, font files and log filtering. GUI behavior
and real Hugging Face network behavior remain unverified in this environment; the Qt
smoke tests (including verification-only row updates) are skipped here because
`libGL.so.1` is unavailable.
