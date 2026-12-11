"""Score the frozen Vision2Web Level 2 task set with the upstream browser and visual judges."""
import argparse
import asyncio
import csv
import fcntl
import hashlib
import json
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ACTOR = HERE.parents[2]
ROOT = ACTOR.parent
sys.path[:0] = [str(ACTOR), str(HERE.parent)]
from proxy import managed_proxy, openai_key
from scheduler import TERMINAL, atomic_json
from vision2web.core.dataset import DatasetManager

RELATIVE = Path("frontend/claude_code/Qwen3.8-27B")
EXPECTED = (66, 388, 495)
RUNTIME_VERSION = 2
RESULT_ENTRIES = {"evaluation_result.json", "test_results", "_functional_logs"}


def read_json(path):
    return json.loads(path.read_text())


def result_json(path):
    try:
        return read_json(path)
    except (OSError, ValueError):
        return None


def validate_totals(targets):
    actual = (len(targets), sum(len(p) for p, _ in targets.values()),
              sum(len(c) for _, c in targets.values()))
    if actual != EXPECTED:
        raise ValueError(f"Expected projects, prototypes and validation cases {EXPECTED}, got {actual}")


def load_dataset(datasets, task_file):
    names = task_file.read_text().splitlines()
    if names != (ROOT / "configs/tasks_66.txt").read_text().splitlines() or len(set(names)) != 66:
        raise ValueError("Task list must match the frozen 66 frontend projects")
    discovered = {p.name: p for p in DatasetManager(datasets).discover_projects("frontend")}
    projects = []
    targets = {}
    for name in names:
        if name not in discovered:
            raise ValueError(f"Missing frontend dataset project {name}")
        project = discovered[name]
        projects.append(project)
        prototypes = sorted(p.stem for p in project.prototypes_dir.glob("*.jpg") if p.is_file())
        cases = [f"workflow_{i}/test_case_{j}" for i, w in enumerate(read_json(project.workflow_path))
                 for j, case in enumerate(w.get("content", [])) if case.get("validations")]
        targets[name] = prototypes, cases
    validate_totals(targets)
    return projects, targets


def prototype_score(path):
    components = result_json(path)
    if not isinstance(components, list) or not components:
        return None
    scores = []
    for part in components:
        value = part.get("score") if isinstance(part, dict) else None
        if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
            return None
        scores.append(value)
    return sum(scores) / len(scores)


def project_row(workspace, targets, record, inference_status):
    prototypes, cases = targets
    row = dict(project=workspace.name, inference_status=inference_status, evaluation_status=record["status"],
               prototype_count=len(prototypes), functional_case_count=len(cases), visual_sum=0.0,
               functional_passes=0, visual_judge_errors=[], screenshot_errors=[], functional_result_errors=[],
               workflow_errors=record.get("workflow_errors", {}))
    if record["status"] == "success":
        results = workspace / "test_results"
        for name in prototypes:
            capture = results / "prototypes" / f"{name}_actual.png"
            if not capture.is_file() or not capture.stat().st_size:
                row["screenshot_errors"].append(name)
                continue
            score = prototype_score(capture.with_name(f"{name}_scores.json"))
            if score is None:
                row["visual_judge_errors"].append(name)
            else:
                row["visual_sum"] += score
        for case in cases:
            data = result_json(results / case / "result.json")
            verdict = data.get("result") if isinstance(data, dict) else None
            if verdict not in ("Pass", "Fail", "Blocked"):
                row["functional_result_errors"].append(case)
            elif verdict == "Pass":
                row["functional_passes"] += 1
    return row


def retry_action(row):
    if row["evaluation_status"] in ("no_artifact", "deployment_failed"):
        return None
    if (row["evaluation_status"] != "success" or row["screenshot_errors"] or
            row["functional_result_errors"] or row["workflow_errors"]):
        return "project"
    return "visual" if row["visual_judge_errors"] else None


def scores(visual_sum, prototypes, passes, cases):
    visual = 100 * visual_sum / prototypes if prototypes else 0.0
    functional = 100 * passes / cases if cases else 0.0
    return dict(visual_score=visual, functional_score=functional, level2_score=(visual + functional) / 2)


def aggregate(rows):
    prototypes = sum(r["prototype_count"] for r in rows)
    cases = sum(r["functional_case_count"] for r in rows)
    values = scores(sum(r["visual_sum"] for r in rows), prototypes, sum(r["functional_passes"] for r in rows), cases)
    errors = {r["project"]: retry_action(r) for r in rows if retry_action(r)}
    return dict(total=len(rows), complete=not errors, denominator_projects=len(rows), denominator_prototypes=prototypes,
                denominator_functional_cases=cases, inference_counts=dict(Counter(r["inference_status"] for r in rows)),
                evaluation_counts=dict(Counter(r["evaluation_status"] for r in rows)),
                scores_0_to_100=None if errors else values, provisional_scores_with_missing_as_zero=values,
                errors=errors, projects=rows)


def judge_settings(site, required):
    settings = {}
    for role in ("visual", "functional"):
        src = site["judge"][role]
        endpoint = urlsplit(src["base_url"])
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username is not None
                or endpoint.password is not None or endpoint.query or endpoint.fragment or not src["model"].strip()):
            raise ValueError(f"Set judge.{role}.model and a credential-free HTTP(S) base_url")
        if role == "visual":
            if src.get("api_style") != "responses" or src.get("image_detail") not in ("auto", "low", "high"):
                raise ValueError("Invalid visual Responses settings")
            fields = ("api_style", "image_detail")
        else:
            if src.get("transport") != "litellm_responses":
                raise ValueError("Invalid functional transport")
            if type(src.get("workflow_timeout_seconds")) is not int or src["workflow_timeout_seconds"] < 1:
                raise ValueError("Invalid workflow timeout")
            fields = ("transport", "workflow_timeout_seconds")
        if type(src.get("max_output_tokens")) is not int or src["max_output_tokens"] < 1:
            raise ValueError(f"Invalid {role} token budget")
        if src.get("reasoning_effort") not in ("low", "medium", "high"):
            raise ValueError(f"Invalid {role} reasoning effort")
        settings[role] = {k: src[k] for k in ("model", "base_url", "reasoning_effort", "max_output_tokens", *fields)}
    if type(site["judge"].get("workers")) is not int or site["judge"]["workers"] < 1:
        raise ValueError("judge.workers must be a positive integer")
    if required:
        openai_key()
    return settings


def eligible(source, name):
    workspace = source / RELATIVE / name
    return (workspace / "start.sh").is_file() and (workspace / "prototypes").is_dir()


def inference_state(source, names):
    experiment = read_json(source / "_control/experiment.json")
    state = read_json(source / "_control/state.json")["projects"]
    if (experiment.get("projects") != names or set(state) != set(names)
            or experiment.get("model") != RELATIVE.name or experiment.get("task") != "frontend"):
        raise ValueError("Inference experiment and state must match the frozen frontend task set and actor")
    return experiment, state


@contextmanager
def lock(path, existing=False):
    if not existing:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("r" if existing else "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another process holds {path.name}") from None
        yield


def prepare_image(site, site_path):
    image = site["container"]["image"]
    def inspect():
        return subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True, timeout=60)
    result = inspect()
    if result.returncode:
        root = site_path.parent / site["storage_root"]
        archive = Path(os.environ.get("V2W_IMAGE_ARCHIVE") or root / site["paths"]["image_archive"])
        if not archive.is_file():
            raise ValueError("Sandbox image and configured archive are unavailable")
        subprocess.run(["docker", "load", "-i", str(archive)], capture_output=True, check=True, timeout=1200)
        result = inspect()
    if result.returncode:
        raise ValueError("Configured sandbox image could not be inspected")
    info = json.loads(result.stdout)[0]
    host = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
    if info["Architecture"] != host:
        raise ValueError("Sandbox image architecture differs from the host")
    return info["Id"]


def copy_workspace(original, workspace):
    def ignore_results(path, entries):
        return RESULT_ENTRIES.intersection(entries) if Path(path) == original else set()

    shutil.copytree(original, workspace, symlinks=True, ignore=ignore_results)


@contextmanager
def project_input(original, scratch):
    # The sandbox copies its input into a private container. Most collected
    # artifacts can be read directly without duplicating node_modules per retry.
    if RESULT_ENTRIES.isdisjoint(p.name for p in original.iterdir()):
        yield original
        return
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        staged = Path(tmp) / original.name
        copy_workspace(original, staged)
        yield staged


async def run_projects(source, output, projects, targets, state, judges, site, datasets, retry, proxy):
    # Each worker owns its sandbox, HTTP client and current workflow error state.
    count = min(site["judge"]["workers"], len(projects))
    queue = iter(projects)
    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(run_worker(source, output, queue, targets, state, judges,
                                                site, datasets, retry, proxy)) for _ in range(count)]
    by_name = {row["project"]: row for worker in workers for row in worker.result()}
    return [by_name[project.name] for project in projects]


async def run_worker(source, output, projects, targets, state, judges, site, datasets, retry, proxy):
    from runtime import make_engine

    engine = None
    rows = []
    try:
        for project in projects:
            name = project.name
            workspace = output / RELATIVE / name
            marker = output / "_control/projects" / f"{name}.json"
            record = result_json(marker)
            if record and (record.get("runtime_version") == RUNTIME_VERSION or record["status"] == "no_artifact"):
                row = project_row(workspace, targets[name], record, state[name]["status"])
                action = retry_action(row) if retry else None
            else:
                action = "project"
            if action and not eligible(source, name):
                record = {"status": "no_artifact"}
            elif action:
                if engine is None:
                    engine = make_engine(datasets, output, site["container"]["image"], judges, proxy)
                if action == "visual":
                    images = workspace / "test_results/prototypes"
                    for proto in row["visual_judge_errors"]:
                        await engine.visual_scorer.score_all_prototypes(
                            workflow_item={"prototype": {proto: {}}}, workflow_idx=0, dataset_path=str(project.path),
                            output_dir=workspace, actual_pages={proto: (images / f"{proto}_actual.png").read_bytes()})
                else:
                    # A terminal record is the commit point. An interrupted attempt is run again on a fresh copy.
                    marker.unlink(missing_ok=True)
                    if workspace.exists():
                        archived = output / "_control/prior-attempts" / f"{name}-{time.time_ns()}"
                        archived.parent.mkdir(parents=True, exist_ok=True)
                        workspace.rename(archived)
                    workspace.mkdir(parents=True)
                    engine.functional_tester.errors.clear()
                    with project_input(source / RELATIVE / name, output / "_control") as input_dir:
                        result = await engine.evaluate_single_project(
                            dict(name=name, task_type="frontend", framework="claude_code", model=RELATIVE.name,
                                 workspace=input_dir, output_workspace=workspace, path=input_dir), project)
                    status = result["status"]
                    if status != "success":
                        status = ("deployment_failed" if result.get("error") == "Service failed to start: port 3000 not available"
                                  else "execution_error")
                    record = {"status": status, "workflow_errors": dict(engine.functional_tester.errors)}
            if action:
                record["runtime_version"] = RUNTIME_VERSION
                atomic_json(marker, record)
            row = project_row(workspace, targets[name], record, state[name]["status"])
            rows.append(row)
            print(f"{name}: {row['evaluation_status']}" + (" (judge or execution gap)" if retry_action(row) else ""), flush=True)
    finally:
        if engine is not None:
            await engine.visual_scorer.client.close()
    return rows


def save_report(output, rows, judges):
    report = aggregate(rows)
    report["judge"] = judges
    report["protocol"] = ("All 66 frontend tasks. VS averages component means over 388 prototype images. "
                          "FS averages Pass indicators over 495 validation-bearing cases. L2 averages VS and FS.")
    for row in rows:
        row.update(scores(row["visual_sum"], row["prototype_count"], row["functional_passes"], row["functional_case_count"]))
    if len(rows) == 1:
        report["protocol"] = "Single-project verification using the frozen project prototypes and validation cases."
    temp = output / "scores.csv.tmp"
    with temp.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(output / "scores.csv")
    atomic_json(output / "summary.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("site", "input", "output", "datasets", "tasks"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--retry-errors", action="store_true", help="Retry tasks with execution or judge gaps")
    parser.add_argument("--project", help="Score a single frozen project in a separate directory")
    args = parser.parse_args(argv)
    source, output = args.input.resolve(), args.output.resolve()
    site = read_json(args.site)
    projects, targets = load_dataset(args.datasets, args.tasks)
    names = list(targets)
    if output == source or output in source.parents or source in output.parents:
        raise ValueError("Inference and evaluation directories must be separate")
    with lock(source / "_control/run.lock", existing=True), lock(output / "_control/evaluation.lock"):
        experiment, state = inference_state(source, names)
        if not all(s["status"] in TERMINAL for s in state.values()):
            raise ValueError("Inference has unfinished tasks")
        if args.project:
            projects = [project for project in projects if project.name == args.project]
            if not projects or not eligible(source, args.project):
                raise ValueError("Verification requires a frozen project with an artifact")
            names = [args.project]
        has_artifacts = any(eligible(source, n) for n in names)
        judges = judge_settings(site, required=has_artifacts)
        image_id = prepare_image(site, args.site) if has_artifacts else None
        if image_id and experiment.get("sandbox_image_id") and (
                image_id.removeprefix("sha256:") != experiment["sandbox_image_id"].removeprefix("sha256:")):
            raise ValueError("Sandbox image differs from inference")
        manifest = dict(source=str(source), datasets=str(args.datasets.resolve()), judge=judges, image_id=image_id,
                        inference_hash=hashlib.sha256((source / "_control/experiment.json").read_bytes()).hexdigest(),
                        state_hash=hashlib.sha256((source / "_control/state.json").read_bytes()).hexdigest(),
                        projects=names)
        path = output / "_control/experiment.json"
        if path.exists() and read_json(path) != manifest:
            raise ValueError("Evaluation inputs or judges changed; use a new output directory")
        atomic_json(path, manifest)
        # Upstream logs can include provider response bodies or arbitrary Claude output.
        logging.disable(logging.CRITICAL)
        storage = args.site.parent / site["storage_root"]
        proxy = managed_proxy(storage / site["paths"]["litellm_python"], judges["functional"],
                              site["container"]["actor_host"]) if has_artifacts else nullcontext()
        with proxy as connection:
            rows = asyncio.run(run_projects(source, output, projects, targets, state, judges, site,
                                            args.datasets, args.retry_errors, connection))
        report = save_report(output, rows, judges)
        print(json.dumps({k: v for k, v in report.items() if k != "projects"}, indent=2))
        return 0 if report["complete"] else 2


if __name__ == "__main__":
    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    try:
        raise SystemExit(main())
    except (FileNotFoundError, ValueError) as exc:
        print(f"Evaluation stopped: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except Exception as exc:
        print(f"Evaluation stopped ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(2)
