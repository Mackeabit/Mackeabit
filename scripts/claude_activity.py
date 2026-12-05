"""Report this machine's Claude Code token activity to the profile hub.

Claude Pro/Max has no account-wide usage API, so usage is read from each machine's Claude Code
transcripts. This file runs on every machine that uses Claude Code; scripts/claude_hub.py runs
on the hub only and decides which machine a response is counted for.

  --register    create this machine's random host id once and print it
  --emit        print this machine's responses as JSON (the hub pulls this over SSH)
  --push ALIAS  run --emit and send the result to the hub over SSH (for machines the hub
                does not log in to, such as desktops and laptops)

Only a 16-hex hash of each response's ids, its UTC day and its four token counts leave the
machine: no hostname, user, path, project, model or text. Standard library only, Python 3.10+.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

SCHEMA = 2
SOURCE = 'Claude Code local transcripts'
FIELDS = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
HOST_ID = re.compile(r'^[0-9a-f]{8}$')
RESPONSE_ID = re.compile(r'^[0-9a-f]{16}$')
CLOCK_SKEW = timedelta(minutes=5)
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def default_claude_dirs():
    configured = os.environ.get('CLAUDE_CONFIG_DIR')
    return [Path(configured)] if configured else [Path.home() / '.claude']


def default_host_id_file():
    return Path.home() / '.mackeabit-profile' / 'claude-host-id'


def read_host_id(path: Path):
    """The id made by --register. A missing file is an error: an id is never created implicitly."""
    if not path.exists(): raise FileNotFoundError(f'No host id at {path}; run --register on this machine once')
    value = path.read_text(encoding='utf-8').strip()
    if not HOST_ID.match(value): raise ValueError(f'Invalid host id in {path}')
    return value


def register(path: Path):
    if path.exists(): return read_host_id(path)
    value = secrets.token_hex(4)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + '\n', encoding='utf-8')
    return value


def responses(claude_dirs):
    """Return {response-hash: (utc-day, [input, output, cache-write, cache-read])}.

    Streaming and resumed sessions repeat a response (same message id and request id): the copies
    are merged by taking each count's maximum and the earliest time. The current UTC day is
    included; the hub publishes only completed days. Only a 16-hex hash of the ids is returned.
    """
    found, seen_projects = {}, False
    for claude_dir in claude_dirs:
        projects = Path(claude_dir) / 'projects'
        if not projects.is_dir(): continue
        seen_projects = True
        for transcript in projects.rglob('*.jsonl'):
            with transcript.open(encoding='utf-8', errors='replace') as handle:
                for line in handle:
                    if '"usage"' not in line: continue
                    try: record = json.loads(line)
                    except ValueError: continue
                    if not isinstance(record, dict) or record.get('type') != 'assistant': continue
                    message = record.get('message')
                    usage = message.get('usage') if isinstance(message, dict) else None
                    stamp = record.get('timestamp')
                    if not isinstance(usage, dict) or not isinstance(stamp, str): continue
                    ids = (message.get('id'), record.get('requestId'))
                    raw = f'{ids[0]}|{ids[1]}' if None not in ids else 'uuid|' + str(record.get('uuid') or line)
                    key = hashlib.sha1(raw.encode()).hexdigest()[:16]
                    counts = [usage.get(field) or 0 for field in FIELDS]
                    if any(type(value) is not int or value < 0 for value in counts): continue
                    try: moment = datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone(timezone.utc)
                    except ValueError: continue
                    previous = found.get(key)
                    if previous:
                        counts = [max(a, b) for a, b in zip(previous[1], counts)]
                        moment = min(moment, previous[0])
                    found[key] = (moment, counts)
    if not seen_projects:
        raise FileNotFoundError('No Claude Code projects directory in ' + ', '.join(str(d) for d in claude_dirs))
    return {key: (moment.date().isoformat(), counts) for key, (moment, counts) in found.items() if sum(counts)}


def emit(host, found, now):
    """What leaves this machine: host id, when it was made, and hashed responses with day and counts."""
    return {'schema': SCHEMA, 'source': SOURCE, 'host': host,
            'generatedAt': now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'responses': [[key, day, counts] for key, (day, counts) in sorted(found.items())]}


def parse_emit(data, host, now):
    """Validate an emit from `host`; return (generated-at, {key: (day, (input, output, cache-write, cache-read))})."""
    if not isinstance(data, dict) or data.get('schema') != SCHEMA or data.get('source') != SOURCE:
        raise ValueError('Unexpected emit schema or source')
    if data.get('host') != host: raise ValueError(f'Emit is from {data.get("host")!r}, expected {host!r}')
    stamp = data.get('generatedAt')
    if not isinstance(stamp, str): raise ValueError('Emit has no generatedAt')
    generated = datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    if generated > now + CLOCK_SKEW: raise ValueError('Emit was generated in the future')
    last_day = (now + CLOCK_SKEW).date().isoformat()
    rows = data.get('responses')
    if not isinstance(rows, list): raise ValueError('Emit has no response list')
    found = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3: raise ValueError('Invalid response record')
        key, day, counts = row
        if not isinstance(key, str) or not RESPONSE_ID.match(key) or key in found: raise ValueError('Invalid or repeated response id')
        if not isinstance(day, str) or datetime.strptime(day, '%Y-%m-%d').strftime('%Y-%m-%d') != day or day > last_day:
            raise ValueError('Invalid or future response day')
        if not isinstance(counts, list) or len(counts) != len(FIELDS) or any(type(v) is not int or v < 0 for v in counts) or not sum(counts):
            raise ValueError('Invalid response token counts')
        found[key] = (day, tuple(counts))
    return generated, found


def push(alias, payload: bytes):
    """Send an emit to the hub. The hub's forced command for this machine's key stores it.

    The payload is preceded by its byte count, so the hub does not wait for end-of-file, which the
    Windows SSH client does not always pass on.
    """
    # On Windows use the system OpenSSH (it reads Windows-style IdentityFile paths; Git's ssh may not).
    system_ssh = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'OpenSSH' / 'ssh.exe'
    ssh = str(system_ssh) if os.name == 'nt' and system_ssh.exists() else 'ssh'
    result = subprocess.run([ssh, '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', alias],
                            input=b'%d\n' % len(payload) + payload, capture_output=True, timeout=300, creationflags=NO_WINDOW)
    if result.returncode != 0:
        raise RuntimeError(f'exit {result.returncode}: {result.stderr.decode(errors="replace").strip()[-300:]}')
    return result.stdout.decode(errors='replace').strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--register', action='store_true', help='Create this machine\'s host id once and print it')
    action.add_argument('--emit', action='store_true', help='Print this machine\'s responses as JSON')
    action.add_argument('--push', metavar='ALIAS', help='Send this machine\'s responses to the hub over SSH')
    parser.add_argument('--claude-dir', type=Path, action='append', help='Claude config dir (default: CLAUDE_CONFIG_DIR or ~/.claude); repeatable')
    parser.add_argument('--host-id-file', type=Path, default=default_host_id_file())
    args = parser.parse_args()
    if args.register:
        print(register(args.host_id_file))
        return
    host = read_host_id(args.host_id_file)
    data = emit(host, responses(args.claude_dir or default_claude_dirs()), datetime.now(timezone.utc))
    if args.emit:
        print(json.dumps(data))
        return
    reply = push(args.push, json.dumps(data).encode())
    print(json.dumps({'status': 'pushed', 'host': host, 'responses': len(data['responses']), 'hub': reply[:200]}))


if __name__ == '__main__':
    try: main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps({'status': 'failed', 'error': str(error)[:300]}), file=sys.stderr)
        raise SystemExit(1)
