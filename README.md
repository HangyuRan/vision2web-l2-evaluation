# Vision2Web Level 2 evaluation

Run the [66 official frontend tasks](configs/tasks_66.txt) with Qwen3.8-27B and native Claude Code. Compare the baseline (`no-h`), bootstrap harness (`h0`) and round-2 harness (`h1`). Each shard uses one four-GPU Linux node, with one BF16 replica and two Actor workers per GPU. CPU preflight and judging run separately from inference.

## Site setup

### Data and Python environments

Stage the complete Qwen3.8-27B model and the official dataset. Set `paths.datasets` to the directory containing `frontend/<task>/`. Each project needs `prompt.txt`, `prototypes/*.jpg`, `workflow.json` and any supplied `resources/`. The Actor sees the upstream frontend prompt, project prompt, prototypes and resources. The workflow stays with the evaluator.

Use three Python 3.11 environments. The benchmark runs the launcher and evaluator, vLLM serves the Actor and validates harness schemas, and LiteLLM runs the functional judge proxy. On H200, install AMD64 wheels compatible with the tested CUDA 13.2 stack and host driver. The supervisor runs offline, so stage all model files and FlashInfer cubins before submitting.

```sh
portable=actor/local_qwen38/portable_l2
envs=/path/to/venvs
for name in benchmark vllm litellm; do
    python3.11 -m venv "$envs/$name" || break
    "$envs/$name/bin/python" -m pip install -r "$portable/requirements-$name.txt" || break
done
. "$envs/benchmark/bin/activate"
```

See [requirements-benchmark.txt](actor/local_qwen38/portable_l2/requirements-benchmark.txt), [requirements-vllm.txt](actor/local_qwen38/portable_l2/requirements-vllm.txt) and [requirements-litellm.txt](actor/local_qwen38/portable_l2/requirements-litellm.txt). Use the virtual environments' own `bin/python` paths for `benchmark_python`, `vllm_python` and `litellm_python`.

### Sandbox image and container engine

Build the [Dockerfile](actor/local_qwen38/portable_l2/Dockerfile) on the target CPU architecture. On an x86_64 H200 server with Docker, use the tag in the example site file and save the archive even if the image is already loaded.

```sh
docker build --platform linux/amd64 -t localhost/vision2web-sandbox:amd64 actor/local_qwen38/portable_l2
docker save -o /path/to/vision2web-sandbox-amd64.tar localhost/vision2web-sandbox:amd64
```

For Podman on AMD64, use `podman build` with the same arguments and `podman save --format docker-archive -o /path/to/vision2web-sandbox-amd64.tar localhost/vision2web-sandbox:amd64`. On ARM64 GH200 use a native ARM64 build and update the platform, tag and archive path together. Keep one image across all conditions. Preflight checks the archive tag and the loaded image architecture. Evaluation checks the image ID against inference.

| Site field | Docker on Linux | Rootless Podman |
| --- | --- | --- |
| `container.engine` | `docker` | `podman` |
| `container.binary` | Absolute path from `command -v docker` | Absolute path from `command -v podman` |
| `container.actor_host` | `host.docker.internal` through the default IPv4 bridge gateway | `10.0.2.2` through `slirp4netns` with host loopback |
| Host listeners | vLLM on `0.0.0.0`, judge proxy on the bridge gateway | Both on `127.0.0.1` |

Use a local engine with access to the bind paths. The user running collection needs read access to all generated files and directories. Collection hard-links files where possible and copies readable files when Docker ownership prevents linking. Restrict access to replica ports 31000–31003 and allow the sandbox to reach the temporary judge proxy. Podman needs subordinate UIDs and GIDs, `slirp4netns` and enough node-local space for VFS image storage. Long Podman runroot paths fall back to `/tmp`.

### Site file and scheduler

Copy [configs/site.example.json](configs/site.example.json) to `configs/site.local.json` on a fresh checkout. The local file is gitignored. Replace all placeholders, including `container.image` and `paths.image_archive` if your tag or archive differs. Set `storage_root` to a writable directory outside the checkout. Relative paths in `paths` resolve under that root, and a relative root resolves under `configs/`.

Set `paths.local_key` to a private file containing a nonempty local vLLM credential. You can create a fresh key with `(umask 077 && openssl rand -hex 32 > /path/to/private/vllm.key)` in an existing private directory. Keep the OpenAI judge credential separate and supply it only when evaluating.

- **Slurm** uses `"scheduler": "slurm"` by default. Set the partition, optional account and QoS, CPUs and memory. Make the checkout, environments, assets and storage accessible at the same paths on all nodes. Each shard requests four GPUs.
- **Local** uses `"scheduler": "local"`. Expose exactly four GPUs, for example with `export CUDA_VISIBLE_DEVICES=0,1,2,3`. Submit runs the nine shards sequentially in the foreground. Use another terminal for status and run one condition at a time on the node.

## Quickstart

From the checkout root with the benchmark environment active, run CPU preflight and submit each condition. Preflight validates all inputs, then opens a real sandbox for `en_wuzhen` to check files, mounts and dependencies without calling a model.

```sh
for mode in no-h h0 h1; do
    ./l2 preflight "$mode" --task en_wuzhen || break
    ./l2 submit "$mode" || break
done
```

Slurm queues eight 8-task shards and one 2-task shard per mode. Repeat `submit` for unfinished work once the earlier jobs have left the queue. It skips queued and completed shards. Status shows terminal outcomes and `start.sh` counts. Collection requires all 66 tasks to have reached success, failure or timeout. A timed-out workspace can still qualify for scoring if it contains the launcher and prototypes.

Set `V2W_OPENAI_API_KEY` or `OPENAI_API_KEY` in the evaluation shell. Both judges use this host credential. Run the following commands after inference.

```sh
for mode in no-h h0 h1; do
    ./l2 status "$mode"
    ./l2 collect "$mode" || continue
    ./l2 evaluate "$mode" || break
done
```

### Two-hour and ten-hour runs

The default budget is 7,200 seconds per task. The mode suffix labels the run. Pass `--timeout` to set the actual budget on the first preflight or submit. The corresponding Slurm walltimes are `02:30:00` and `10:30:00`, including 30 minutes for startup and cleanup. Check your partition's time limit before running the longer comparison.

```sh
./l2 preflight no-h-2h --timeout 7200 && ./l2 submit no-h-2h --timeout 7200
./l2 preflight h0-2h   --timeout 7200 && ./l2 submit h0-2h   --timeout 7200
./l2 preflight h1-2h   --timeout 7200 && ./l2 submit h1-2h   --timeout 7200

./l2 preflight no-h-10h --timeout 36000 && ./l2 submit no-h-10h --timeout 36000
./l2 preflight h0-10h   --timeout 36000 && ./l2 submit h0-10h   --timeout 36000
./l2 preflight h1-10h   --timeout 36000 && ./l2 submit h1-10h   --timeout 36000
```

Use the exact run name for status, collection and scoring, for example `./l2 status h1-10h` and `./l2 collect h1-10h && ./l2 evaluate h1-10h`. All outputs live under `<storage_root>/runs/<mode>/`. The first successful asset validation freezes `actor-config.json`, `mode.json` and the harness snapshot `h-used/` when applicable. Resuming without `--timeout` or `--h` reuses the saved settings and snapshot. Changing the timeout, scheduler or harness requires a fresh mode. The launcher checks the snapshot hash, including file permissions.

## Bundled harnesses and read-only mounts

- Without an explicit `--h`, **`no-h`** and `no-h-*` use the native Actor with `V2W_NO_CUSTOM_H=1` and no harness volumes.
- **[H0](harnesses/H0)** is the validated bootstrap harness (`v6`). It bundles 4 component layers: `orchestrator.md`, `capabilities/` (`delivery`, `proto-audit`, `site-verify` with executable scripts), `agents/` (`delivery-agent`, `site-auditor`), and `hooks/` + `settings.json` (`PostToolUse`, `PreCompact`, `SessionStart`, `Stop`).
- **[H1](harnesses/H1)** is the validated evolved harness (`H0 -> H1`). Grounded in OOD WebUniverse L2 trajectories and live site audits, it fixes a Playwright 1.65 `Request.failure` crash in `probe.py`, filters benign `ERR_ABORTED`/`ERR_INCOMPLETE_CHUNKED_ENCODING` noise during SPA navigation, and adds interactive auto-click sweeping plus `/favicon.ico` 404 detection in `preflight.py`.

The wrapper mounts all four layers of `H` from the frozen snapshot for each Actor container.

| Layer | Snapshot source | Read-only container target |
| --- | --- | --- |
| O · orchestration | `orchestrator.md` | `/workspace/CLAUDE.md` |
| C · capabilities | `capabilities/` | `/workspace/.claude/skills` |
| A · subagents | `agents/` | `/workspace/.claude/agents` |
| G · hook registration | `settings.json` | `/root/.claude/settings.json` |
| G · hook programs | `hooks/` | `/workspace/.claude/hooks` |

All Actors use a private 2 GiB tmpfs at `/claude-tmp` for `CLAUDE_CODE_TMPDIR`. The host enforces time limits without a task clock in the workspace. [h_dependencies.py](actor/local_qwen38/portable_l2/h_dependencies.py) installs Pillow, NumPy and declared packages in the disposable sandbox and checks required commands. H0 and H1 also require Playwright. Harness runs mount `paths.pip_cache` read-write at `/var/cache/v2w-h-pip`. For an isolated CPU probe, set `V2W_PREFLIGHT_PIP_CACHE` to a separate absolute directory.

Harness lookup is case-insensitive, so `H0` and `h0-2h` both select H0. Run names retain their case. H2 through H4 are unbundled. For a custom condition, pass `--h` on first use. Its capabilities and optional hooks must satisfy the [contract schema](configs/contract.schema.json) and [hook schema](configs/hooks.schema.json).

```sh
./l2 preflight custom-10h --h /path/to/H --task en_wuzhen --timeout 36000
./l2 submit custom-10h
```

## Exact inference and environment specification

The Actor uses [config.json](actor/local_qwen38/portable_l2/config.json), [serve.sh](actor/local_qwen38/portable_l2/serve.sh) and [the Claude Code environment](actor/vision2web/core/utils.py).

### Actor model & vLLM serving

| Setting | Value |
| --- | --- |
| Model | `Qwen3.8-27B` |
| Precision (`--dtype`) | `bfloat16` |
| Serving engine | `vllm serve` (tested on `vllm 0.33.0`, `torch 2.14.0+cu132`, `transformers 5.20.2`, Python `3.11.16`) |
| Context / model length (`--max-model-len`) | `262144` |
| Reasoning parser (`--reasoning-parser`) | `qwen3` |
| Tool calling | `--enable-auto-tool-choice --tool-call-parser qwen3_coder` |
| Reasoning effort mapping (`--reasoning-effort-map`) | `{"high": "xhigh", "max": "xhigh"}` |
| Multimodal limit | `--limit-mm-per-prompt '{"video": 0}' --skip-mm-profiling` |
| Parallelism / memory / batching | `--tensor-parallel-size 1`, `--gpu-memory-utilization 0.88`, `--max-num-seqs 4`, `--max-num-batched-tokens 4096` |
| Seed | `20261117` |

The supervisor starts four replicas. This example shows the first Docker replica with the local key supplied through `VLLM_API_KEY`.

```sh
vllm serve /path/to/Qwen3.8-27B \
  --served-model-name Qwen3.8-27B \
  --host 0.0.0.0 --port 31000 --seed 20261117 \
  --tensor-parallel-size 1 \
  --dtype bfloat16 \
  --max-model-len 262144 \
  --gpu-memory-utilization 0.88 \
  --max-num-seqs 4 \
  --max-num-batched-tokens 4096 \
  --limit-mm-per-prompt '{"video": 0}' --skip-mm-profiling \
  --reasoning-parser qwen3 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder \
  --reasoning-effort-map '{"high": "xhigh", "max": "xhigh"}'
```

### Actor harness (Claude Code)

| Setting | Value |
| --- | --- |
| Framework | Native Vision2Web `claude_code` (`claude` CLI `2.1.221` inside the `vision2web-sandbox` container) |
| CLI invocation | `claude --print --verbose --output-format stream-json --include-partial-messages --dangerously-skip-permissions < <prompt_file>` |
| Model routing env | `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL` all set to `Qwen3.8-27B` |
| Reasoning effort env | `CLAUDE_CODE_EFFORT_LEVEL=high` (mapped to `xhigh` by vLLM) |
| Context window (auto-compact) | `CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000`, `CLAUDE_CODE_MAX_CONTEXT_TOKENS=200000` |
| Max output tokens | `CLAUDE_CODE_MAX_OUTPUT_TOKENS=64000` |
| Stream idle timeout | `CLAUDE_STREAM_IDLE_TIMEOUT_MS=3600000` |
| Sandbox / traffic flags | `IS_SANDBOX=1`, `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` |
| Baseline harness mode | `V2W_NO_CUSTOM_H=1` (native frontend prompt, no custom H or task clock) |
| Task timeout | `7200` seconds (2h) or `36000` seconds (10h) via `--timeout` |

### Judge & evaluation environment

| Setting | Value |
| --- | --- |
| Visual Scorer (VS, 388 prototypes) | `gpt-6-luna`, OpenAI Responses API, `reasoning_effort=low`, `max_output_tokens=16384`, `image_detail=auto`, `store=false` |
| GUI Functional Agent (FS, 495 cases) | `gpt-6.1-terra`, Claude Code + Playwright in `vision2web-sandbox` via `paths.litellm_python` running LiteLLM `1.110.0` (`litellm_responses`), `reasoning_effort=low`, `max_output_tokens=16384`, `workflow_timeout_seconds=900` |
| Overall Level 2 score | `(VS + FS) / 2` across all 66 frozen tasks in `configs/tasks_66.txt` |

## Evaluation outputs and retries

The evaluator starts each delivered site in a clean sandbox on port 3000. The visual judge compares prototype JPEGs and browser PNGs through OpenAI Responses. The functional judge drives the site with Claude Code and Playwright through a temporary authenticated LiteLLM proxy. The sandbox receives a temporary proxy token. Both judges use `https://api.openai.com/v1` by default. `judge.workers` defaults to one project at a time, with up to four available CPUs per worker. Use a CPU allocation with enough memory and process capacity for Chromium if the host reports PID denials.

Read `runs/<mode>/evaluation/summary.json` for completion, denominators and `scores_0_to_100`, and `scores.csv` there for project results. VS averages the 388 prototype scores. FS is the pass rate across 495 cases. Missing deliveries and confirmed deployment failures contribute zero. Unresolved execution or judge errors produce provisional scores and exit code 2. Check `_functional_logs/` for workflow failures and retry after resolving the cause.

```sh
./l2 evaluate h1 --retry-errors
./l2 evaluate h1 --project en_wuzhen
```

The single-project check writes to `runs/h1/verification/en_wuzhen/` separately from the full evaluation. Run the test suite with the benchmark environment active using `python -m unittest discover -s tests -v`.

[Third-party sources and terms](THIRD_PARTY.md)
