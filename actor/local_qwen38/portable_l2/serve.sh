#!/usr/bin/env bash
# Invoked once per replica by inference.py, after allocation and preflight.
set -euo pipefail
: "${V2W_MODEL_DIR:?Set V2W_MODEL_DIR}"
: "${V2W_API_KEY_FILE:?Set V2W_API_KEY_FILE}"
python_bin="${V2W_VLLM_PYTHON:-${V2W_MODEL_PYTHON:-}}"
[[ -n "$python_bin" && -x "$python_bin" ]] || { echo 'Set V2W_VLLM_PYTHON to the installed serving Python' >&2; exit 2; }
[[ -s "$V2W_API_KEY_FILE" ]] || { echo 'Missing local vLLM authentication file; run setup first' >&2; exit 2; }
export VLLM_API_KEY="$(< "$V2W_API_KEY_FILE")"
[[ -n "$VLLM_API_KEY" ]] || { echo 'Empty local vLLM authentication key' >&2; exit 2; }
# Discover the pip toolkit without assuming Python 3.11 or an old machine path.
if [[ -z "${CUDA_HOME:-}" ]]; then
  CUDA_HOME="$("$python_bin" -c 'import pathlib,sysconfig; p=pathlib.Path(sysconfig.get_path("purelib"))/"nvidia/cu13"; print(p if p.is_dir() else "")')"
  export CUDA_HOME
fi
export PATH="$(dirname "$python_bin"):${CUDA_HOME:+$CUDA_HOME/bin:}$PATH"
export LD_LIBRARY_PATH="${CUDA_HOME:+$CUDA_HOME/lib:}${CUDA_HOME:+$CUDA_HOME/lib64:}${LD_LIBRARY_PATH:-}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}"
if [[ "${V2W_CONTAINER_ENGINE:-docker}" == podman ]]; then default_host=127.0.0.1; else default_host=0.0.0.0; fi
exec "$python_bin" "$(dirname "$python_bin")/vllm" serve "$V2W_MODEL_DIR" \
  --served-model-name "$V2W_ACTOR_MODEL" \
  --host "${V2W_VLLM_HOST:-${V2W_MODEL_HOST:-$default_host}}" --port "${V2W_MODEL_PORT:-31000}" \
  --seed "${V2W_SEED:-20261117}" \
  --tensor-parallel-size "${V2W_TENSOR_PARALLEL_SIZE:-1}" \
  --dtype "$V2W_DTYPE" --max-model-len "${V2W_MAX_MODEL_LEN:-262144}" \
  --gpu-memory-utilization "${V2W_GPU_MEMORY_UTILIZATION:-0.88}" \
  --max-num-seqs "${V2W_MAX_NUM_SEQS:-4}" --max-num-batched-tokens "$V2W_MAX_NUM_BATCHED_TOKENS" \
  --limit-mm-per-prompt "$V2W_LIMIT_MM_PER_PROMPT" --skip-mm-profiling \
  --reasoning-parser "$V2W_REASONING_PARSER" --enable-auto-tool-choice --tool-call-parser "$V2W_TOOL_CALL_PARSER" \
  --reasoning-effort-map "$V2W_REASONING_EFFORT_MAP" "$@"
