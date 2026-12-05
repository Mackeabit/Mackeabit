"""Profile hub: count every Claude Code response exactly once and publish per-host daily totals.

Runs on one always-on machine. The same response is often recorded on two machines (a session
driven from a desktop over SSH is logged by both), so the hub keeps a private ledger:

- Ledger (SQLite, never published): response hash -> owning host, UTC day, four token counts.
  A response belongs to the machine that reported it first; when several report a new response
  in the same run, the first in the configured order gets it. Ownership never changes afterwards,
  so outages, late copies, added or removed machines and a different order cannot count it twice.
  A later copy only raises each count to the larger value and moves the day to the earlier one.
- Sources: Linux servers are pulled over SSH (their key is restricted to the emitter); desktops
  and laptops push a batch to this machine (--receive) whenever they are on.
- Published files (generated/claude-activity/<host-id>.json, dates and daily totals only) are
  regenerated from the ledger for completed UTC days and written as ONE commit per run.
- The branch itself is the checkpoint: a run stops before ingesting when the published running
  totals exceed the ledger's (old ledger restored, another publisher, unknown file).
- Every ledger change is also appended to a change log that is pushed to a private repository
  before anything is published; replaying it restores the ledger exactly (--restore).

Standard library only. See MAINTENANCE.md for setup, cutover and recovery.
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request


def _load_emitter():
    # Loaded by path: with `python -I` the script's directory is not on sys.path.
    spec = importlib.util.spec_from_file_location('claude_activity', Path(__file__).with_name('claude_activity.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


emitter = _load_emitter()

DIRECTORY = 'generated/claude-activity'
HOST_FILE = re.compile(r'^([0-9a-f]{8})\.json$')
MAX_RECEIVE = 64 * 1024 * 1024
MAX_PENDING = 500
STALE_PULL = timedelta(days=3)
STALE_ANY = timedelta(days=14)
COPIES = 14
COLUMNS = 'key, owner, day, input, output, cache_write, cache_read'
TABLES = '''
CREATE TABLE IF NOT EXISTS responses(key TEXT PRIMARY KEY, owner TEXT NOT NULL, day TEXT NOT NULL,
    input INTEGER NOT NULL, output INTEGER NOT NULL, cache_write INTEGER NOT NULL, cache_read INTEGER NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS responses_owner_day ON responses(owner, day);
CREATE TABLE IF NOT EXISTS log(seq INTEGER PRIMARY KEY, created TEXT NOT NULL, prev TEXT NOT NULL, digest TEXT NOT NULL,
    row_count INTEGER NOT NULL, body TEXT);
CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY, alias TEXT NOT NULL, last_ok TEXT);
'''


class Stop(Exception):
    """The run must not continue without an operator: nothing further is ingested or published."""


class ApiError(RuntimeError):
    def __init__(self, method, path, code):
        super().__init__(f'GitHub {method} {path.split("?")[0]}: HTTP {code}')
        self.code = code


class Conflict(Exception):
    """The branch moved while a commit was being built."""


def stamp(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ---------------------------------------------------------------- ledger

def open_ledger(path):
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.executescript(TABLES)
    return conn


def merge(conn, sources):
    """Apply [(host, {key: (day, counts)})] in priority order; return {key: row} for rows that changed."""
    changed = {}
    for host, found in sources:
        keys = sorted(found)
        for start in range(0, len(keys), 500):
            part = keys[start:start + 500]
            marks = ','.join('?' * len(part))
            known = {row[0]: row for row in conn.execute(f'SELECT {COLUMNS} FROM responses WHERE key IN ({marks})', part)}
            for key in part:
                day, counts = found[key]
                old = known.get(key)
                if old is None:
                    row = (key, host, day, *counts)
                else:
                    row = (key, old[1], min(old[2], day), *(max(a, b) for a, b in zip(old[3:], counts)))
                    if row == tuple(old): continue
                conn.execute('INSERT OR REPLACE INTO responses VALUES (?,?,?,?,?,?,?)', row)
                changed[key] = row
    return changed


def append_log(conn, changed, now):
    """Record this transaction's changed rows as the next chunk of the change log (same transaction)."""
    last = conn.execute('SELECT seq, digest FROM log ORDER BY seq DESC LIMIT 1').fetchone()
    seq, prev = (last[0] + 1, last[1]) if last else (1, '')
    body = ''.join(json.dumps(list(changed[key]), separators=(',', ':')) + '\n' for key in sorted(changed))
    conn.execute('INSERT INTO log VALUES (?,?,?,?,?,?)', (seq, stamp(now), prev, chunk_digest(prev, body), len(changed), body))
    return seq


def chunk_digest(prev, body):
    return hashlib.sha256((prev + '\n' + body).encode()).hexdigest()


def chunk_text(seq, created, prev, digest, row_count, body):
    return json.dumps({'seq': seq, 'created': created, 'prev': prev, 'digest': digest, 'rows': row_count}) + '\n' + body


def chunk_path(seq):
    return f'log/{seq // 1000:05d}/{seq:08d}.jsonl'


def replay(chunks):
    """{seq: chunk text} -> ({key: row}, [(seq, created, prev, digest, row_count)]); verifies the chain."""
    rows, headers, prev = {}, [], ''
    for expected, seq in enumerate(sorted(chunks), 1):
        first, _, body = chunks[seq].partition('\n')
        header = json.loads(first)
        lines = body.splitlines()
        if (seq != expected or header.get('seq') != seq or header.get('prev') != prev or header.get('rows') != len(lines)
                or header.get('digest') != chunk_digest(prev, body)):
            raise Stop(f'Backup log is missing or damaged at chunk {expected}')
        for line in lines:
            row = tuple(json.loads(line))
            if len(row) != 7: raise Stop(f'Backup log chunk {seq} has an invalid row')
            rows[row[0]] = row
        headers.append((seq, header.get('created', ''), prev, header['digest'], len(lines)))
        prev = header['digest']
    return rows, headers


def totals(conn, before_day):
    """{host: {day: tokens}} for days before `before_day` (pass '9999-12-31' for everything)."""
    result = {}
    query = ('SELECT owner, day, SUM(input + output + cache_write + cache_read) FROM responses '
             'WHERE day < ? GROUP BY owner, day ORDER BY owner, day')
    for owner, day, tokens in conn.execute(query, (before_day,)):
        result.setdefault(owner, {})[day] = tokens
    return result


def render(host, days):
    data = {'schema': 1, 'source': emitter.SOURCE, 'host': host, 'dataThrough': max(days),
            'days': [{'date': day, 'tokens': days[day]} for day in sorted(days)]}
    return json.dumps(data, indent=2) + '\n'


def parse_published(name, text):
    match = HOST_FILE.match(name)
    data = json.loads(text)
    if not match or not isinstance(data, dict) or data.get('schema') != 1 or data.get('host') != match.group(1):
        raise Stop(f'Unexpected published file {name}')
    days = {}
    for item in data.get('days', []):
        day, tokens = item.get('date'), item.get('tokens')
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day or day in days or type(tokens) is not int or tokens < 0:
            raise Stop(f'Invalid day in published file {name}')
        days[day] = tokens
    return match.group(1), days


def first_shortfall(published, ledger):
    """First day on which the published running total exceeds the ledger's, else None.

    Running totals, not single days: a response may legitimately move to an earlier day, which
    lowers one day and raises an earlier one, but never lowers the total up to any day.
    """
    run_published = run_ledger = 0
    for day in sorted(set(published) | set(ledger)):
        run_published += published.get(day, 0)
        run_ledger += ledger.get(day, 0)
        if run_published > run_ledger: return day
    return None


def published_days(files, known_hosts):
    """{host: {day: tokens}} of the published files; stop on a file of a host the hub does not know."""
    result = {}
    for name, text in sorted(files.items()):
        host, days = parse_published(name, text)
        if host not in known_hosts: raise Stop(f'Published file {name} belongs to no configured host')
        result[host] = days
    return result


def require_not_behind(published, ledger):
    """Stop if the branch shows more than the ledger can explain."""
    for host, days in sorted(published.items()):
        day = first_shortfall(days, ledger.get(host, {}))
        if day: raise Stop(f'Ledger is behind the published totals of {host} on {day}; restore the ledger before running')


def union(inputs):
    """Independent of merge(): fold response copies by per-count maximum and earliest day."""
    result = {}
    for found in inputs:
        for key, (day, counts) in found.items():
            if key in result:
                old_day, old = result[key]
                result[key] = (min(old_day, day), tuple(max(a, b) for a, b in zip(old, counts)))
            else:
                result[key] = (day, tuple(counts))
    return result


# ---------------------------------------------------------------- GitHub

class GitHub:
    api = 'https://api.github.com'

    def __init__(self, token=None):
        self.token = token

    def call(self, method, path, body=None, missing_ok=False, raw=False, public=False):
        headers = {'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'profile-activity'}
        if self.token: headers['Authorization'] = f'Bearer {self.token}'
        request = urllib.request.Request(self.api + path, data=None if body is None else json.dumps(body).encode(),
                                         method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read() if raw else json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404 and missing_ok: return None
            if error.code == 401 and public and self.token:  # Expired token: the public branch is still readable,
                return GitHub().call(method, path, body, missing_ok, raw)  # so collecting into the ledger goes on.
            raise ApiError(method, path, error.code) from None

    def read_published(self, repo, branch, ref=None):
        """(head sha, tree sha, {file name: text}) of the Claude host files at the branch head or at `ref`."""
        head = ref or self.call('GET', f'/repos/{repo}/git/ref/heads/{branch}', public=True)['object']['sha']
        tree = self.call('GET', f'/repos/{repo}/git/commits/{head}', public=True)['tree']['sha']
        files = {}
        for entry in self.call('GET', f'/repos/{repo}/contents/{DIRECTORY}?ref={head}', missing_ok=True, public=True) or []:
            if entry.get('type') == 'file' and entry['name'].endswith('.json'):
                blob = self.call('GET', f'/repos/{repo}/git/blobs/{entry["sha"]}', public=True)
                files[entry['name']] = base64.b64decode(blob['content']).decode('utf-8')
        return head, tree, files

    def commit_files(self, repo, branch, head, tree, files, message, author=None):
        """Write all `files` as one commit on top of `head`; Conflict if the branch moved meanwhile."""
        entries = [{'path': f'{DIRECTORY}/{name}', 'mode': '100644', 'type': 'blob', 'content': text}
                   for name, text in sorted(files.items())]
        new_tree = self.call('POST', f'/repos/{repo}/git/trees', {'base_tree': tree, 'tree': entries})['sha']
        body = {'message': message, 'tree': new_tree, 'parents': [head]}
        if author: body['author'] = body['committer'] = author
        commit = self.call('POST', f'/repos/{repo}/git/commits', body)['sha']
        try:
            self.call('PATCH', f'/repos/{repo}/git/refs/heads/{branch}', {'sha': commit, 'force': False})
        except ApiError as error:
            if error.code in (409, 422): raise Conflict() from None
            raise
        return commit

    def put_chunk(self, repo, path, text, message, author=None):
        """Add one change-log chunk. Sending the same chunk again is a success; a different one is not."""
        body = {'message': message, 'content': base64.b64encode(text.encode()).decode()}
        if author: body['author'] = body['committer'] = author
        try:
            self.call('PUT', f'/repos/{repo}/contents/{path}', body)
        except ApiError as error:
            if error.code not in (409, 422): raise
            existing = self.call('GET', f'/repos/{repo}/contents/{path}', missing_ok=True, raw=True)
            if existing is None or existing.decode('utf-8') != text:
                raise Stop(f'Backup chunk {path} already exists with different content') from None

    def fetch_chunks(self, repo):
        """{seq: chunk text} for the whole change log (one archive download)."""
        archive = self.call('GET', f'/repos/{repo}/tarball', missing_ok=True, raw=True)
        chunks = {}
        if archive is None: return chunks
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
            for member in tar:
                parts = member.name.split('/')
                if member.isfile() and len(parts) == 4 and parts[1] == 'log' and parts[3].endswith('.jsonl'):
                    chunks[int(parts[3][:-6])] = tar.extractfile(member).read().decode('utf-8')
        return chunks


def push_log(conn, gh, repo, author):
    """Push every chunk not yet stored remotely, oldest first. Returns how many were pushed."""
    pending = conn.execute('SELECT seq, created, prev, digest, row_count, body FROM log WHERE body IS NOT NULL ORDER BY seq').fetchall()
    for seq, created, prev, digest, row_count, body in pending:
        gh.put_chunk(repo, chunk_path(seq), chunk_text(seq, created, prev, digest, row_count, body), f'Ledger change {seq}', author)
        conn.execute('UPDATE log SET body = NULL WHERE seq = ?', (seq,))
    return len(pending)


# ---------------------------------------------------------------- sources

def pull(alias):
    """Ask a server for its emit. Its authorized_keys entry forces the emitter, so no command is sent."""
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', alias], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=900)
    if result.returncode != 0:
        raise RuntimeError(f'exit {result.returncode}: {result.stderr.decode(errors="replace").strip()[-300:]}')
    return json.loads(result.stdout)


def read_framed(stream):
    """One pushed batch: its byte count on the first line, then exactly that many bytes.

    Not read to end-of-file: an SSH client on Windows may never pass end-of-file on, which would
    leave both sides waiting.
    """
    header = stream.readline(32)
    if not header.endswith(b'\n') or not header.strip().isdigit(): raise ValueError('Batch does not start with its length')
    size = int(header)
    if not 0 < size <= MAX_RECEIVE: raise ValueError('Batch is empty or too large')
    raw = stream.read(size)
    if len(raw) != size: raise ValueError('Batch is incomplete')
    return raw


def accepts_push(config, host):
    """Whether `host` is a machine that pushes and is still in use (a retired one can add nothing)."""
    return any(source['host'] == host and not source.get('pull') and not source.get('retired') for source in config['sources'])


def receive(state, host, raw, now):
    """Store one pushed batch for `host` atomically. This is the forced command of a client's key."""
    if len(raw) > MAX_RECEIVE: raise ValueError('Batch is too large')
    data = json.loads(raw)
    _, found = emitter.parse_emit(data, host, now)
    folder = state / 'spool' / host
    folder.mkdir(parents=True, exist_ok=True)
    if len(list(folder.glob('*.json'))) >= MAX_PENDING: raise RuntimeError('Too many pending batches; is the hub running?')
    name = f'{now:%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}.json'
    part = folder / (name + '.part')
    with part.open('wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, folder / name)
    return {'status': 'received', 'host': host, 'responses': len(found), 'generatedAt': data['generatedAt']}


def collect(sources, state, now, puller, dry_run=False):
    """-> ({host: (collected-at, found, [batch files])}, [report rows]). A failed source is only reported."""
    collected, report = {}, []
    for source in sources:
        alias, host = source['alias'], source['host']
        retired = {'source': alias, 'host': host, 'status': 'retired'} if source.get('retired') else None
        try:
            if source.get('pull'):
                if retired:  # The machine is gone: its history stays, nothing is asked of it.
                    report.append(retired)
                    continue
                _, found = emitter.parse_emit(puller(source['pull']), host, now)
                collected[host] = (now, found, [])
                report.append({'source': alias, 'host': host, 'status': 'collected', 'responses': len(found)})
                continue
            newest, parts, batches = None, [], []
            for batch in sorted((state / 'spool' / host).glob('*.json')):
                try:
                    generated, found = emitter.parse_emit(json.loads(batch.read_bytes()), host, now)
                except ValueError as error:  # Set a bad batch aside so it cannot block the good ones.
                    report.append({'source': alias, 'host': host, 'status': 'failed', 'error': f'{batch.name}: {str(error)[:200]}'})
                    if not dry_run:
                        (state / 'spool' / 'rejected').mkdir(exist_ok=True)
                        os.replace(batch, state / 'spool' / 'rejected' / f'{host}-{batch.name}')
                    continue
                newest = generated if newest is None else max(newest, generated)
                parts.append(found)
                batches.append(batch)
            if not batches:  # A retired machine's batches that were already waiting are still taken.
                report.append(retired or {'source': alias, 'host': host, 'status': 'no-new-batch'})
                continue
            merged = union(parts)
            collected[host] = (newest, merged, batches)
            report.append({'source': alias, 'host': host, 'status': 'collected', 'responses': len(merged), 'batches': len(batches)})
        except Exception as error:  # One bad source must not block the others.
            report.append({'source': alias, 'host': host, 'status': 'failed', 'error': str(error)[:300]})
    return collected, report


# ---------------------------------------------------------------- run

def run(config, state, gh, now, puller=pull, dry_run=False, bootstrap=None):
    """One hub run. Returns (exit status, [report rows]). `bootstrap` = {'through', 'order', 'unchanged', 'base'}."""
    sources = config['sources']
    by_alias = {source['alias']: source for source in sources}
    known = {source['host'] for source in sources}
    if len(by_alias) != len(sources) or len(known) != len(sources): raise Stop('Config repeats an alias or a host id')
    repo, branch, author = config['repo'], config.get('branch', 'main'), config.get('author')
    today = now.date().isoformat()
    ledger_file = state / 'ledger.sqlite3'
    if dry_run:  # Work on an in-memory copy; touch nothing on disk or on GitHub.
        conn = sqlite3.connect(':memory:', isolation_level=None)
        if ledger_file.exists():
            disk = sqlite3.connect(str(ledger_file))
            disk.backup(conn)
            disk.close()
        conn.executescript(TABLES)
    else:
        state.mkdir(parents=True, exist_ok=True)
        conn = open_ledger(ledger_file)
    report, status = [], 0
    try:
        empty = conn.execute('SELECT 1 FROM responses LIMIT 1').fetchone() is None
        if bootstrap and not empty: raise Stop('--bootstrap needs an empty ledger')
        if bootstrap and any(source.get('retired') for source in sources): raise Stop('--bootstrap cannot rebuild a retired source; use --restore')
        if empty and not bootstrap: raise Stop('The ledger is empty: run --bootstrap once, or --restore after a loss')

        head, tree, files = gh.read_published(repo, branch)
        published = published_days(files, known)
        if bootstrap:
            if bootstrap.get('base') and gh.read_published(repo, branch, ref=bootstrap['base'])[2] != files:
                raise Stop('The published host files changed since the base commit')
        else:  # Before ingesting anything: is this ledger at least as far as what is published?
            require_not_behind(published, totals(conn, today))

        collected, report = collect(sources, state, now, puller, dry_run)
        order = sources
        publish_before = today
        if bootstrap:
            if sorted(bootstrap['order']) != sorted(by_alias): raise Stop('--order must name every configured source exactly once')
            order = [by_alias[alias] for alias in bootstrap['order']]
            missing = [source['alias'] for source in sources if source['host'] not in collected]
            if missing: raise Stop('Bootstrap needs every source in one run; missing: ' + ', '.join(missing))
            through = bootstrap['through']
            if through >= today: raise Stop('--through must be a completed UTC day')
            collected = {host: (when, {key: value for key, value in found.items() if value[0] <= through}, batches)
                         for host, (when, found, batches) in collected.items()}
            publish_before = (date.fromisoformat(through) + timedelta(days=1)).isoformat()

        conn.execute('BEGIN IMMEDIATE')
        try:
            before = {host: sum(days.values()) for host, days in totals(conn, '9999-12-31').items()}
            changed = merge(conn, [(source['host'], collected[source['host']][1]) for source in order if source['host'] in collected])
            after = {host: sum(days.values()) for host, days in totals(conn, '9999-12-31').items()}
            if any(after.get(host, 0) < total for host, total in before.items()): raise Stop('A host total went down; refusing to commit')
            if changed: append_log(conn, changed, now)
            for source in sources:
                if source['host'] in collected:  # last_ok never moves back: an older batch may arrive late.
                    conn.execute('INSERT INTO hosts VALUES (?,?,?) ON CONFLICT(host) DO UPDATE SET alias = excluded.alias, '
                                 "last_ok = MAX(COALESCE(last_ok, ''), excluded.last_ok)",
                                 (source['host'], source['alias'], stamp(collected[source['host']][0])))
            regenerated = {f'{host}.json': render(host, days) for host, days in totals(conn, publish_before).items()}
            if bootstrap: report.append(check_bootstrap(conn, bootstrap, by_alias, collected, files, regenerated))
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        report.append({'ledger': 'committed', 'changedRows': len(changed), 'dryRun': dry_run})

        if not dry_run:
            if not bootstrap:  # Bootstrap took only the days up to --through: the first normal run takes the rest.
                for _, _, batches in collected.values():
                    for batch in batches: batch.unlink()
            keep_copy(conn, state, today)
            try:
                pushed = push_log(conn, gh, config['backup_repo'], author)
                report.append({'backup': 'stored', 'chunks': pushed})
            except (ApiError, OSError, http.client.HTTPException) as error:
                report.append({'backup': 'failed', 'error': str(error)[:300], 'publish': 'held until the change log is stored'})
                return 1, report

        for _ in range(3):
            require_not_behind(published_days(files, known), totals(conn, publish_before))
            changes = {name: text for name, text in regenerated.items() if files.get(name) != text}
            if not changes:
                report.append({'publish': 'unchanged', 'files': len(regenerated)})
                break
            if dry_run:
                report.append({'publish': 'dry-run', 'wouldChange': sorted(changes), 'files': len(regenerated)})
                break
            through = max(json.loads(text)['dataThrough'] for text in regenerated.values())
            try:
                commit = gh.commit_files(repo, branch, head, tree, changes, f'Refresh Claude token activity through {through}', author)
                report.append({'publish': 'published', 'changed': sorted(changes), 'commit': commit})
                break
            except Conflict:
                head, tree, files = gh.read_published(repo, branch)
        else:
            report.append({'publish': 'failed', 'error': 'the branch kept moving; will retry next run'})
            status = 1

        status = max(status, health(conn, sources, report, now))
        return status, report
    finally:
        conn.close()


def check_bootstrap(conn, bootstrap, by_alias, collected, files, regenerated):
    """Inside the bootstrap transaction: the existing files must come out unchanged and every key must match."""
    unchanged = [f'{by_alias[alias]["host"]}.json' for alias in bootstrap['unchanged']]
    for name in unchanged:
        if name not in files or regenerated.get(name) != files[name]:
            raise Stop(f'Bootstrap would change the existing file {name}; nothing was committed')
    if set(files) != set(unchanged): raise Stop('Bootstrap: the published files are not exactly the ones declared unchanged')
    expected = union([found for _, found, _ in collected.values()])
    actual = {row[0]: (row[2], tuple(row[3:])) for row in conn.execute(f'SELECT {COLUMNS} FROM responses')}
    if expected != actual: raise Stop('Bootstrap: the ledger does not equal the union of the collected responses')
    tokens = sum(sum(counts) for _, counts in expected.values())
    published = sum(sum(parse_published(name, text)[1].values()) for name, text in files.items())
    return {'bootstrap': 'verified', 'keys': len(expected), 'tokens': tokens, 'publishedBefore': published,
            'added': tokens - published, 'unchangedFiles': len(unchanged), 'newFiles': sorted(set(regenerated) - set(files))}


def keep_copy(conn, state, today):
    """One consistent local copy per day, COPIES kept. Convenience only: the change log is the backup."""
    folder = state / 'copies'
    folder.mkdir(exist_ok=True)
    target = folder / f'ledger-{today}.sqlite3'
    if not target.exists():
        copy = sqlite3.connect(str(target))
        conn.backup(copy)
        copy.close()
    for old in sorted(folder.glob('ledger-*.sqlite3'))[:-COPIES]: old.unlink()


def health(conn, sources, report, now):
    """Add a warning row for a pulled server failing for days or any host not collected for weeks."""
    last = dict(conn.execute('SELECT host, last_ok FROM hosts'))
    failed = {row['host'] for row in report if row.get('status') == 'failed'}
    status = 1 if failed else 0
    for source in sources:
        if source.get('retired'): continue
        seen = last.get(source['host'])
        age = now - datetime.strptime(seen, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc) if seen else None
        limit = STALE_PULL if source.get('pull') and source['host'] in failed else STALE_ANY
        if age is None or age > limit:
            report.append({'warning': 'stale', 'source': source['alias'], 'host': source['host'], 'lastCollected': seen})
            status = 1
    return status


def restore(config, state, gh):
    """Rebuild an empty ledger exactly from the change log."""
    state.mkdir(parents=True, exist_ok=True)
    conn = open_ledger(state / 'ledger.sqlite3')
    try:
        if conn.execute('SELECT 1 FROM responses LIMIT 1').fetchone() or conn.execute('SELECT 1 FROM log LIMIT 1').fetchone():
            raise Stop('--restore needs an empty ledger')
        rows, headers = replay(gh.fetch_chunks(config['backup_repo']))
        if not rows: raise Stop('The change log is empty; nothing to restore')
        conn.execute('BEGIN IMMEDIATE')
        conn.executemany('INSERT INTO responses VALUES (?,?,?,?,?,?,?)', rows.values())
        conn.executemany('INSERT INTO log VALUES (?,?,?,?,?,NULL)', headers)
        conn.execute('COMMIT')
        return {'restore': 'done', 'chunks': len(headers), 'keys': len(rows)}
    finally:
        conn.close()


def verify_backup(config, state, gh):
    """Restore drill: replaying the change log must give exactly the live ledger, row for row."""
    conn = open_ledger(state / 'ledger.sqlite3')
    try:
        if conn.execute('SELECT 1 FROM log WHERE body IS NOT NULL LIMIT 1').fetchone(): raise Stop('Unpushed change-log chunks; run the hub first')
        rows, headers = replay(gh.fetch_chunks(config['backup_repo']))
        live = {row[0]: tuple(row) for row in conn.execute(f'SELECT {COLUMNS} FROM responses')}
        chain = conn.execute('SELECT seq, digest FROM log ORDER BY seq DESC LIMIT 1').fetchone()
        same_chain = bool(headers) and chain == (headers[-1][0], headers[-1][3])
        result = {'verifyBackup': 'identical' if rows == live and same_chain else 'DIFFERENT', 'chunks': len(headers),
                  'backupKeys': len(rows), 'ledgerKeys': len(live)}
        return (0 if result['verifyBackup'] == 'identical' else 1), result
    finally:
        conn.close()


def describe(state):
    conn = open_ledger(state / 'ledger.sqlite3')
    try:
        keys, = conn.execute('SELECT COUNT(*) FROM responses').fetchone()
        chunks, backlog = conn.execute('SELECT COUNT(*), COUNT(body) FROM log').fetchone()
        owners = {host: sum(days.values()) for host, days in totals(conn, '9999-12-31').items()}
        return {'keys': keys, 'tokens': sum(owners.values()), 'byHost': owners, 'logChunks': chunks, 'unpushedChunks': backlog,
                'hosts': [{'host': host, 'alias': alias, 'lastCollected': seen} for host, alias, seen in conn.execute('SELECT * FROM hosts ORDER BY alias')]}
    finally:
        conn.close()


def load_token(config):
    """GH_TOKEN, else the token file named in the config. Never printed or stored elsewhere."""
    if os.environ.get('GH_TOKEN'): return os.environ['GH_TOKEN']
    path = Path(config.get('token_file', '')).expanduser() if config.get('token_file') else None
    if path and path.exists(): return path.read_text(encoding='utf-8').strip()
    raise Stop('No GitHub token: set GH_TOKEN or token_file in the config')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--run', action='store_true', help='Collect, update the ledger, back up and publish')
    action.add_argument('--receive', metavar='HOST_ID', help='Store one pushed batch from stdin (forced command of a client key)')
    action.add_argument('--status', action='store_true', help='Print the ledger summary')
    action.add_argument('--verify-backup', action='store_true', help='Restore drill: change log must equal the ledger')
    action.add_argument('--restore', action='store_true', help='Rebuild an empty ledger from the change log')
    home = Path.home() / '.mackeabit-profile' / 'hub'
    parser.add_argument('--config', type=Path, default=home / 'config.json')
    parser.add_argument('--state', type=Path, default=home)
    parser.add_argument('--dry-run', action='store_true', help='With --run: change nothing on disk or on GitHub')
    parser.add_argument('--bootstrap', action='store_true', help='With --run: first run on an empty ledger (cutover)')
    parser.add_argument('--through', metavar='DAY', help='Bootstrap: last UTC day to take from every source')
    parser.add_argument('--order', metavar='ALIASES', help='Bootstrap: comma-separated source order that reproduces the published files')
    parser.add_argument('--expect-unchanged', metavar='ALIASES', help='Bootstrap: sources whose published files must come out byte-identical')
    parser.add_argument('--base-commit', metavar='SHA', help='Bootstrap: commit the published files must still equal')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        config = json.loads(args.config.read_text(encoding='utf-8'))
        if args.receive:
            if not accepts_push(config, args.receive): raise Stop('This host id is not an active push source')
            print(json.dumps(receive(args.state, args.receive, read_framed(sys.stdin.buffer), now)))
            return 0
        if args.status:
            print(json.dumps(describe(args.state), indent=2))
            return 0
        try:
            gh = GitHub(load_token(config))
        except Stop:
            if not (args.run and args.dry_run): raise
            gh = GitHub()  # A dry run only reads the public repository.
        if args.restore:
            print(json.dumps(restore(config, args.state, gh)))
            return 0
        if args.verify_backup:
            status, result = verify_backup(config, args.state, gh)
            print(json.dumps(result))
            return status
        bootstrap = None
        if args.bootstrap:
            if not (args.through and args.order and args.expect_unchanged is not None): raise Stop('--bootstrap needs --through, --order and --expect-unchanged')
            if args.base_commit and not re.fullmatch(r'[0-9a-f]{40}', args.base_commit): raise Stop('--base-commit must be a full 40-hex commit id')
            bootstrap = {'through': date.fromisoformat(args.through).isoformat(), 'order': args.order.split(','),
                         'unchanged': [alias for alias in args.expect_unchanged.split(',') if alias], 'base': args.base_commit}
        status, report = run(config, args.state, gh, now, dry_run=args.dry_run, bootstrap=bootstrap)
        for row in report: print(json.dumps(row))
        return status
    except Stop as error:
        print(json.dumps({'status': 'stopped', 'error': str(error)}))
        return 3
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, urllib.error.URLError) as error:
        print(json.dumps({'status': 'failed', 'error': f'{type(error).__name__}: {str(error)[:300]}'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
