# Vision2Web Level 2 evaluation

Run all 66 frontend tasks with the native Vision2Web Claude Code Actor and the Qwen3.8-27B model. The repository holds the runner and frozen task list. The site file points to the shared data, model, Python environments, key file and ARM64 image archive. Logs, results, the writable H dependency cache and harness snapshots live under the configured storage root.

On Isambard, copy `configs/site.example.json` to `configs/site.local.json` and adjust asset paths as needed. The local configuration is gitignored. The supplied settings request one four-GH200 node per shard on `workq` for `02:30:00`. Each GPU serves one BF16 replica with two Actor slots. The Actor uses high reasoning effort (mapped to xhigh), a 200,000-token context, a 64,000-token output limit and 7,200 seconds per task.

```sh
./l2 preflight no-h --task en_wuzhen
./l2 submit no-h
./l2 status no-h
./l2 collect no-h
./l2 evaluate no-h
```

Preflight checks the manifest, assets and the contents of a real CPU Podman container. The Actor receives the upstream frontend prompt, the project's prompt.txt, prototypes and optional resources. The workflow stays in the dataset for the evaluator. The baseline sets `V2W_NO_CUSTOM_H=1`. To use a custom harness, choose a different mode name and pass `--h /path/to/H` to preflight and submit. The required entries are `orchestrator.md` and `capabilities/`. The wrapper also mounts optional `settings.json` and `hooks/` read-only. Submission snapshots the harness under the mode's run directory.

Submit queues eight 8-task jobs and one 2-task job and returns. A subsequent submit skips queued and completed shards. Each shard owns its task list, job ID, logs, scheduler state, attempts and report under `runs/<mode>/shards/shard-NN/`. Podman stores use node-local vfs. Once every task has a terminal outcome, collect publishes the unified inference directory using hard links. A timeout can still deliver a usable start.sh.

## Compare 2-hour and 10-hour baselines

Use two fresh `no-h-*` modes with the same site configuration and task list. With the supplied Actor settings, Slurm requests `02:30:00` and `10:30:00` per shard, respectively. Check that your partition allows the longer allocation.

```sh
./l2 preflight no-h-2h --timeout 7200
./l2 submit no-h-2h --timeout 7200
./l2 preflight no-h-10h --timeout 36000
./l2 submit no-h-10h --timeout 36000
```

The first override saves the Actor configuration under `runs/<mode>/actor-config.json`. Later submissions reuse it. A different timeout requires a fresh mode. Check each run with `./l2 status <mode>` and repeat its submit command if unfinished shards are off the queue.

When all 66 tasks in a mode have terminal outcomes, collect and evaluate it with the judge credential described below.

```sh
./l2 collect no-h-2h && ./l2 evaluate no-h-2h
./l2 collect no-h-10h && ./l2 evaluate no-h-10h
```

Compare the scores and completion counts in each mode's `evaluation/summary.json`.

## Evaluation

Evaluation reads one host credential from `V2W_OPENAI_API_KEY` or `OPENAI_API_KEY`. The visual scorer sends prototype JPEGs and browser PNGs to `gpt-6-luna` through OpenAI Responses. The evaluator starts a temporary loopback LiteLLM proxy using `paths.litellm_python` under `storage_root`. In the sandbox, Claude Code and Playwright reach it through the Podman gateway to call `gpt-6.1-terra`. Both judges use low reasoning effort and a 16,384-token output limit. Each Claude workflow has a 900-second timeout. `judge.workers` defaults to one project at a time. The launcher bounds CPU affinity to four available CPUs per worker. On local Podman it applies the same mask inside the sandbox to the app, Claude Code and Playwright, which otherwise see all login-node CPUs. A login node's per-user task limit also covers other sessions. If the evaluator records PID denials with one worker, run the command in a Slurm CPU allocation with enough memory for the node-local VFS image.

After `./l2 evaluate <mode>`, `scores.csv` contains the project scores. Read `runs/<mode>/evaluation/summary.json` for completion, denominators and scores. VS averages 388 prototype scores and FS averages 495 functional case scores. Both contribute equally to Level 2. API or execution errors are reported separately. Use `./l2 evaluate <mode> --retry-errors` after resolving those errors. The first evaluation after the runtime update repeats previously scored artifacts, including prior deployment failures. Subsequent runs resume from their project records. Use `./l2 evaluate no-h --project en_wuzhen` for an isolated verification under `runs/no-h/verification/en_wuzhen/`. Each project records its evaluation host and any observed cgroup task-limit denials. Functional CLI exit codes and failure categories are in `_functional_logs/`.

Run the tests with the site's benchmark Python or Python 3.11 using `python -m unittest discover -s tests -v`.
