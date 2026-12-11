"""Bounded queue orchestration, independent of model serving and benchmark code."""
import json
import math
import os
import subprocess
import time
from collections import Counter
from pathlib import Path

TERMINAL = {'success', 'failed', 'timeout'}


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name+'.tmp')
    with tmp.open('w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read_receipt(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def seconds(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def preflight_duration(path):
    try:
        lines = path.read_text(errors='replace').splitlines()
    except OSError:
        return None
    if lines and lines[-1].startswith('Elapsed: ') and lines[-1].endswith('s'):
        return seconds(lines[-1][len('Elapsed: '):-1])
    return None


def account_actor_time(attempt, directory, receipt, limit, recovery_end=None):
    try:
        measured = seconds((directory / 'actor-seconds.txt').read_text())
    except OSError:
        measured = None
    if measured is not None:
        return measured, 'actor-seconds.txt'
    for record in (receipt, attempt):
        reported = seconds(record.get('actor_seconds'))
        if reported:
            return reported, 'reported'

    # The stream opens just before invocation. Worker time after dependency
    # preparation is an upper bound when interruption prevented a duration write.
    if (directory / 'actor-stream.jsonl').exists():
        elapsed = seconds(attempt.get('elapsed_seconds'))
        preflight_log = directory / 'dependency-preflight.log'
        preflight = seconds(receipt.get('dependency_seconds'))
        if preflight is None:
            preflight = preflight_duration(preflight_log)
        if elapsed is not None:
            # Legacy records rounded worker duration to 0.01s and preflight to 0.001s.
            bound = elapsed + 0.005
            if preflight is not None and preflight <= bound:
                bound -= max(0, preflight - 0.0005)
            return min(limit, bound), 'worker_elapsed_upper_bound'
        if preflight is not None and preflight_log.is_file() and recovery_end:
            end, _ = recovery_end(attempt, directory, receipt)
            if end is not None and end >= preflight_log.stat().st_mtime:
                return min(limit, end - preflight_log.stat().st_mtime), 'time_since_preflight_upper_bound'
        return None, 'unverified_actor_interval'
    return 0, 'actor_not_started'


def worker_outcome(name, directory, workspace, receipt):
    status = receipt.get('status', 'infra_error')
    reason = receipt.get('error')
    if status in TERMINAL:
        evidence = [directory / 'actor-stream.jsonl', directory / 'actor-seconds.txt',
                    directory / 'dependency-preflight.log', workspace / 'results' / f'{name}.json']
        if status == 'success':
            evidence.append(workspace / 'start.sh')
        missing = [str(path) for path in evidence if not path.is_file()]
        if missing:
            return 'infra_error', 'Incomplete saved Actor artifacts: ' + ', '.join(missing)
    elif status not in {'dependency_error', 'interrupted'}:
        status = 'infra_error'
    return status, reason


class Scheduler:
    def __init__(self, backend, output, projects, experiment, config, deadline,
                 clock=time.monotonic, sleep=time.sleep):
        self.backend, self.output, self.config = backend, Path(output), config
        self.clock, self.sleep, self.deadline = clock, sleep, deadline
        self.job_ends = {}
        self.control = self.output/'_control'
        self.control.mkdir(parents=True, exist_ok=True)
        manifest = self.control/'experiment.json'
        if manifest.exists() and json.loads(manifest.read_text()) != experiment:
            raise ValueError('Experiment configuration changed; use a new output directory')
        atomic_json(manifest, experiment)
        path = self.control/'state.json'
        self.state = json.loads(path.read_text()) if path.exists() else {
            'projects': {p: {'status': 'pending', 'attempts': []} for p in projects}}
        if set(self.state['projects']) != set(projects):
            raise ValueError('Stored task set differs from the current dataset')
        self.workspaces = self.output / 'frontend' / 'claude_code' / config['model']
        for name, record in self.state['projects'].items():
            if record['status'] in TERMINAL:
                continue
            if record['status'] == 'running':
                attempt = record['attempts'][-1]
                directory = self.control / 'attempts' / name / str(attempt['number'])
                receipt = read_receipt(directory / 'receipt.json')
                status, reason = worker_outcome(name, directory, self.workspaces / name, receipt)
                if not receipt:
                    status, reason = 'interrupted', 'Previous supervisor disappeared before worker receipt'
                record['status'] = status
                attempt.update(status=status, reason=reason, upstream_status=receipt.get('status'))
            available = config['task_timeout_seconds']
            for attempt in record['attempts']:
                if 'actor_seconds_source' not in attempt or attempt.get('actor_seconds') is None:
                    directory = self.control/'attempts'/name/str(attempt['number'])
                    used, source = account_actor_time(attempt, directory, read_receipt(directory/'receipt.json'),
                                                      attempt.get('timeout_seconds', max(0, available)),
                                                      recovery_end=self.recovery_end)
                    attempt.update(actor_seconds=used, actor_seconds_source=source)
                available -= attempt['actor_seconds'] or 0
            self.check_budget(record)
        self.order = list(projects)
        self.assignment = {name: i // config["workers_per_gpu"] % config["gpu_count"]
                           for i, name in enumerate(self.order)}
        self.launched = 0
        self.released = any(r['attempts'] for r in self.state['projects'].values())
        self.active = {}
        self.stop_reason = None
        self.last_report = -1e10
        self.persist()

    def recovery_end(self, attempt, directory, receipt):
        if receipt:
            end = seconds(receipt.get('worker_finished_timestamp'))
            if end is None:
                # Some shared filesystems publish only whole-second mtimes.
                end = math.floor((directory / 'receipt.json').stat().st_mtime) + 1
            return end, 'worker_receipt_upper_bound'
        job = attempt.get('slurm_job_id')
        if not job or not job.isdecimal():
            return None, None
        exit_marker = self.control / 'submissions' / f'{job}.exit'
        if exit_marker.is_file():
            return math.floor(exit_marker.stat().st_mtime) + 1, 'batch_exit_upper_bound'
        if job not in self.job_ends:
            # sacct may lag after node failure. An absent record will be
            # checked again by a later allocation; it never spends queue time.
            self.job_ends[job] = None
            try:
                rows = subprocess.check_output(
                    ['sacct', '-X', '-n', '-P', '-j', job, '--format=JobIDRaw,State,End'],
                    env=dict(os.environ, SLURM_TIME_FORMAT='%s'), text=True, timeout=15,
                    stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                rows = ''
            ended = {'BOOT_FAIL', 'CANCELLED', 'COMPLETED', 'DEADLINE', 'FAILED',
                     'NODE_FAIL', 'OUT_OF_MEMORY', 'PREEMPTED', 'REVOKED', 'TIMEOUT'}
            for row in rows.splitlines():
                fields = row.strip().split('|')
                if len(fields) == 3 and fields[0] == job and fields[1].split(' ')[0] in ended:
                    end = seconds(fields[2])
                    if end is not None and end > 0:
                        # Slurm reports whole seconds. Round up for an upper bound.
                        self.job_ends[job] = end + 1
                        break
        return self.job_ends[job], 'slurm_end_upper_bound'

    def persist(self):
        self.state['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        counts = Counter(r['status'] for r in self.state['projects'].values())
        summary = {'total': len(self.order), 'counts': dict(counts),
                   'attempted': sum(bool(r['attempts']) for r in self.state['projects'].values()),
                   'all_attempted': all(r['attempts'] for r in self.state['projects'].values()),
                   'all_finished': all(r['status'] in TERMINAL for r in self.state['projects'].values()),
                   'stop_reason': self.stop_reason, 'slurm_job_id': os.environ.get('SLURM_JOB_ID'),
                   'updated_at': self.state['updated_at'], 'evaluation_started': False}
        atomic_json(self.control/'state.json', self.state)
        atomic_json(self.output/'progress.json', summary)
        return summary

    def request_stop(self, reason):
        if self.stop_reason is None:
            if reason == 'allocation_deadline' and self.launched == 0:
                reason = 'allocation_too_short'
            self.stop_reason = reason
            # Signal handlers must not reenter atomic state-file writes.

    def check_budget(self, record):
        if any(a.get('actor_seconds_source') == 'unverified_actor_interval' for a in record['attempts']):
            record['retry_blocked_reason'] = 'Cannot verify prior Actor interval from worker or Slurm end records'
            return 0
        record.pop('retry_blocked_reason', None)
        spent = math.fsum(attempt.get('actor_seconds', 0) for attempt in record['attempts'])
        remaining = max(0, math.floor(self.config['task_timeout_seconds'] - spent))
        if remaining == 0 and record['status'] not in TERMINAL:
            record['retry_blocked_reason'] = 'Actor budget exhausted (less than one second remains)'
        return remaining

    def pending(self):
        for name in self.order:
            r = self.state['projects'][name]
            if r.get('retry_blocked_reason'):
                continue
            if r['status'] in {'pending', 'interrupted'}:
                yield name
            elif r['status'] in {'infra_error', 'dependency_error'}:
                failures = sum(a.get('status') in {'infra_error', 'dependency_error'} for a in r['attempts'])
                if (failures <= self.config['max_infrastructure_retries']
                        or (self.control / f'retry-{name}').exists()):
                    yield name

    def fits_allocation(self, name):
        remaining = self.check_budget(self.state['projects'][name])
        return self.clock() + remaining + self.config['worker_setup_allowance_seconds'] <= self.deadline

    def begin(self, name, gpu):
        r = self.state['projects'][name]
        timeout = self.check_budget(r)
        if not timeout:
            return
        attempt = max((a['number'] for a in r['attempts']), default=0)+1
        directory = self.control/'attempts'/name/str(attempt)
        # A crash between mkdir and state persistence can leave an orphan directory.
        while directory.exists():
            attempt += 1
            directory = self.control/'attempts'/name/str(attempt)
        directory.mkdir(parents=True, exist_ok=False)
        workspace = self.workspaces/name
        if workspace.exists():
            # Preserve any partial code, but never let upstream's start.sh-only
            # skip rule turn an interrupted attempt into a completed result.
            workspace.rename(directory/'previous-workspace')
        workspace.mkdir(parents=True)
        trace = directory/'trace'
        trace.mkdir()
        receipt = directory/'receipt.json'
        r['status'] = 'running'
        a = {'number': attempt, 'status': 'running', 'gpu': gpu, 'slurm_job_id': os.environ.get('SLURM_JOB_ID'),
             'started_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
             'directory': str(directory), 'timeout_seconds': timeout}
        r['attempts'].append(a)
        self.launched += 1
        self.persist()  # Durable before spawning, including on supervisor failure.
        retry = self.control / f'retry-{name}'
        retry.unlink(missing_ok=True)
        try:
            handle = self.backend.start_worker(name, gpu, workspace, trace, receipt, directory, timeout)
        except Exception as exc:
            r['status'] = a['status'] = 'infra_error'
            a['reason'] = str(exc)
            a.update(actor_seconds=0, actor_seconds_source='worker_not_started')
            self.persist()
            return
        self.active[name] = {'handle': handle, 'gpu': gpu, 'receipt': receipt,
                             'started': self.clock(), 'stopping': None, 'reason': None,
                             'timeout': timeout}

    def stop_worker(self, name, reason):
        a = self.active[name]
        if a['stopping'] is None:
            a['reason'] = reason
            a['stopping'] = self.clock()
            self.backend.terminate_worker(a['handle'])

    def finish(self, name, forced=False):
        a = self.active.pop(name)
        r = self.state['projects'][name]
        try:
            self.backend.cleanup_worker(a['handle'], forced=forced)
        except (OSError, TimeoutError, subprocess.SubprocessError) as exc:
            r['attempts'][-1]['cleanup_error'] = str(exc)
        directory = a['receipt'].parent
        result = read_receipt(a['receipt'])
        status, reason = worker_outcome(name, directory, self.workspaces / name, result)
        # A complete receipt was written before the worker exited. Preserve it if
        # a signal arrived during teardown, just as on recovery after a crash.
        if status not in TERMINAL and a['reason'] in {'allocation_deadline', 'signal', 'supervisor_failure'}:
            status = 'interrupted'
        elif status not in TERMINAL and a['reason'] in {'server_failure', 'worker_watchdog'}:
            status = 'infra_error'
        r['status'] = status
        end = self.clock()
        attempt = r['attempts'][-1]
        attempt['elapsed_seconds'] = end - a['started']
        used, source = account_actor_time(attempt, directory, result, a['timeout'], recovery_end=self.recovery_end)
        attempt.update(status=status, actor_seconds=used, actor_seconds_source=source,
                       reason=reason or a['reason'],
                       upstream_status=result.get('status'),
                       worker_exit_code=a['handle']['proc'].poll())
        self.check_budget(r)
        self.persist()

    def idle_stop_reason(self):
        """Release the allocation if no further worker can start here."""
        pending = set(self.pending())
        if not pending:
            return 'infrastructure_failure'
        unavailable = self.backend.unavailable_replicas()
        if unavailable and (not self.released or all(self.assignment[name] in unavailable for name in pending)):
            return 'infrastructure_failure'
        if any(self.fits_allocation(name) for name in pending):
            return None
        blocked = any(r['status'] not in TERMINAL and name not in pending
                      for name, r in self.state['projects'].items())
        if blocked:
            return 'infrastructure_failure'
        return 'allocation_deadline' if self.launched else 'allocation_too_short'

    def run(self):
        try:
            while True:
                now = self.clock()
                if now >= self.deadline:
                    self.request_stop('allocation_deadline')
                ready, dead = self.backend.poll_servers(now, restart=not self.stop_reason,
                                                       active_gpus={a['gpu'] for a in self.active.values()})
                now = self.clock()
                if now >= self.deadline:
                    self.request_stop('allocation_deadline')
                for name, a in list(self.active.items()):
                    if a['handle']['proc'].poll() is not None:
                        self.finish(name)
                        continue
                    if a['gpu'] in dead:
                        self.stop_worker(name, 'server_failure')
                    if self.stop_reason:
                        self.stop_worker(name, self.stop_reason)
                    limit = a['timeout'] + self.config['worker_setup_allowance_seconds']
                    if now-a['started'] >= limit:
                        self.stop_worker(name, 'worker_watchdog')
                    expired = a['stopping'] is not None and now-a['stopping'] >= self.config['worker_cleanup_seconds']
                    if a['handle']['proc'].poll() is not None or expired:
                        self.finish(name, forced=expired)
                if not self.released and len(ready) == self.config['gpu_count']:
                    self.released = True
                    print(f"All {len(ready)} replicas ready. Launching assigned Actors.", flush=True)
                if self.released and not self.stop_reason:
                    pending = set(self.pending())
                    width = self.config['workers_per_gpu']
                    occupied = Counter(entry['gpu'] for entry in self.active.values())
                    for name, gpu in self.assignment.items():
                        if self.stop_reason:
                            break
                        if (name in pending and gpu in ready and occupied[gpu] < width
                                and self.fits_allocation(name)):
                            self.begin(name, gpu)
                            if name in self.active:
                                occupied[gpu] += 1
                if now-self.last_report >= 60:
                    summary = self.persist()
                    print(json.dumps(summary, ensure_ascii=False), flush=True)
                    self.last_report = now
                if not self.active:
                    if self.stop_reason or all(r['status'] in TERMINAL for r in self.state['projects'].values()):
                        break
                    reason = self.idle_stop_reason()
                    if reason:
                        self.request_stop(reason)
                        break
                self.sleep(1)
        except BaseException:
            self.request_stop('supervisor_failure')
            for name in list(self.active):
                self.stop_worker(name, 'supervisor_failure')
            end = self.clock()+self.config['worker_cleanup_seconds']
            while self.active and self.clock() < end:
                for name, a in list(self.active.items()):
                    if a['handle']['proc'].poll() is not None:
                        self.finish(name)
                if self.active:
                    self.sleep(1)
            for name in list(self.active):
                self.finish(name, forced=True)
            raise
        finally:
            summary = self.persist()
        # 0 means all selected tasks reached a terminal status, NOT all succeeded.
        if summary['all_finished']:
            return 0
        return 75 if self.stop_reason == 'allocation_deadline' else 2
