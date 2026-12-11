"""Summarize durable scheduler records without deploying sites or packaging HTML."""
import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

TERMINAL = {'success', 'failed', 'timeout'}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as out:
        pending = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write('\n')
            out.flush()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def actor_usage(path):
    """Use the final usage if present, else merge incremental usage by message ID."""
    if not path.is_file():
        return {'source': 'no_stream', 'tokens': {}}
    messages = {}
    current = None
    final = None
    with path.open('rb') as stream:
        for line in stream:
            # Content deltas dominate the JSONL volume and carry no usage.
            if b'"usage"' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            kind = record.get('type')
            if kind == 'result' and record.get('usage'):
                final = record['usage']
            if kind == 'assistant':
                message = record.get('message', {})
                if message.get('id') and message.get('usage'):
                    messages.setdefault(message['id'], {}).update(message['usage'])
            if kind == 'stream_event':
                event = record.get('event', {})
                if event.get('type') == 'message_start':
                    message = event.get('message', {})
                    current = message.get('id')
                    if current:
                        messages.setdefault(current, {}).update(message.get('usage') or {})
                elif event.get('type') == 'message_delta' and current:
                    messages[current].update(event.get('usage') or {})
    if final is not None:
        return {'source': 'claude_result', 'tokens': final}
    totals = Counter()
    for usage in messages.values():
        totals.update({key: value for key, value in usage.items()
                       if key.endswith('_tokens') and isinstance(value, int)})
    return {'source': 'observed_stream_messages' if messages else 'no_usage', 'tokens': dict(totals)}


def collect(results, model, only=None):
    results = results.resolve(strict=True)
    state = json.loads((results / '_control/state.json').read_text())['projects']
    if only and set(only) - state.keys():
        raise ValueError(f'Unknown task IDs: {set(only) - state.keys()}')
    tasks = []
    for name in only or state:
        if Path(name).name != name or name in ('.', '..') or Path(model).name != model:
            raise ValueError('Invalid task ID or serving alias')
        record = state[name]
        workspace = results / 'frontend/claude_code' / model / name
        attempts = []
        for entry in record['attempts']:
            directory = results / '_control/attempts' / name / str(int(entry['number']))
            stream = directory / 'actor-stream.jsonl'
            attempts.append({**entry, 'directory': str(directory), 'stream': str(stream),
                             'usage': actor_usage(stream),
                             'native_trajectory': sorted(str(p) for p in (directory / 'trace').rglob('*.jsonl'))})
        tasks.append({'id': name, 'status': record['status'], 'workspace': str(workspace),
                      'start_script': (workspace / 'start.sh').is_file(), 'attempts': attempts})
    return tasks


def check_finished(tasks):
    if not tasks:
        raise ValueError('No tasks in scheduler records')
    for task in tasks:
        name = task['id']
        if task['status'] not in TERMINAL or not task['attempts']:
            raise ValueError(f'{name}: {task["status"]}; waiting for a terminal Actor outcome')
        latest = task['attempts'][-1]
        attempt = Path(latest['directory'])
        expected = [attempt / key for key in ('receipt.json', 'actor-stream.jsonl', 'actor-seconds.txt', 'dependency-preflight.log')]
        expected.append(Path(task['workspace']) / 'results' / (name + '.json'))
        if task['status'] == 'success':
            expected.append(Path(task['workspace']) / 'start.sh')
        for file in expected:
            if not file.is_file():
                raise ValueError(f'Missing durable artifact: {file}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    tasks = collect(args.results, args.model)
    check_finished(tasks)
    write_json(args.output, tasks)
    print(args.output)


if __name__ == '__main__':
    main()
