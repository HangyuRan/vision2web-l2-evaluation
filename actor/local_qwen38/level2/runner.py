"""Process-group cleanup and per-replica health management for Level 2 inference."""
import json
import os
import signal
import subprocess
import time
import urllib.request


def run_checked(cmd, **kwargs):
    return subprocess.check_output(cmd, text=True, timeout=kwargs.pop('timeout', 60), **kwargs)


def terminate(proc, force=False):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass


def request(port, key, path, payload=None, timeout=5):
    headers = {'Authorization': f'Bearer {key}', 'x-api-key': key,
               'Content-Type': 'application/json', 'anthropic-version': '2023-06-01'}
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}',
                                 data=json.dumps(payload).encode() if payload else None,
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        data = response.read()
        return json.loads(data) if data else {}


class Backend:
    def poll_servers(self, now, restart, active_gpus):
        ready, dead = [], []
        for gpu, s in list(self.servers.items()):
            if s['proc'].poll() is not None:
                s['dead'] = True
            if not s['dead'] and not s['ready'] and now-s['started'] > self.config['startup_timeout_seconds']:
                terminate(s['proc'], force=True)
                s['dead'] = True
            if not s['dead'] and now-s['last_check'] > (30 if s['ready'] else 5):
                s['last_check'] = now
                try:
                    request(self.config['base_port']+gpu, self.key, '/health', timeout=2)
                    s['failures'] = 0
                    if s['future'] is None:
                        s['future'] = self.pool.submit(self.probe, gpu)
                except Exception:
                    s['failures'] += 1
                    if s['ready'] and s['failures'] >= 3:
                        terminate(s['proc'], force=True)
                        s['dead'] = True
            if not s['dead'] and not s['ready'] and s['future'] is not None and s['future'].done():
                try:
                    s['future'].result()
                    if not self.smoke_passed:
                        self.container_smoke(self.config['base_port']+gpu)
                    s['ready'] = True
                    print(f'Replica {gpu}: model API ready', flush=True)
                except Exception as exc:
                    print(f'Replica {gpu} failed startup probe: {exc}', flush=True)
                    terminate(s['proc'], force=True)
                    s['dead'] = True
            if s['dead']:
                dead.append(gpu)
                if (restart and gpu not in active_gpus and s['proc'].poll() is not None
                        and s['restarts'] < self.config['max_server_restarts']):
                    self.start_server(gpu, s['restarts']+1)
            elif s['ready']:
                ready.append(gpu)
        return ready, dead

    def unavailable_replicas(self):
        return {gpu for gpu, server in self.servers.items() if server['dead']
                and server['restarts'] >= self.config['max_server_restarts']}

    def terminate_worker(self, handle):
        terminate(handle['proc'])

    def cleanup_worker(self, handle, forced=False):
        if forced:
            terminate(handle['proc'], force=True)
        subprocess.run([self.docker, 'rm', '-f', handle['container']], env=self.env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if forced:
            try:
                handle['proc'].wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def close(self):
        for s in self.servers.values():
            terminate(s['proc'])
        end = time.monotonic()+30
        while time.monotonic() < end and any(s['proc'].poll() is None for s in self.servers.values()):
            time.sleep(1)
        for s in self.servers.values():
            terminate(s['proc'], force=True)
        self.pool.shutdown(wait=False, cancel_futures=True)
