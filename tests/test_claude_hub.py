import base64
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest
from unittest import mock
import urllib.error

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub = load('claude_hub')
emitter = hub.emitter
NOW = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)
SERVER, CLIENT, OTHER = 'aaaaaaaa', 'bbbbbbbb', 'cccccccc'
K1, K2, K3 = 'a' * 16, 'b' * 16, 'c' * 16
CONFIG = {'repo': 'o/profile', 'backup_repo': 'o/ledger',
          'sources': [{'alias': 'server', 'host': SERVER, 'pull': 'server'}, {'alias': 'client', 'host': CLIENT}]}


def emit(host, rows, now=NOW):
    """rows: {key: (day, output tokens)} or {key: (day, [four counts])}."""
    found = {key: (day, counts if isinstance(counts, list) else [0, counts, 0, 0]) for key, (day, counts) in rows.items()}
    return emitter.emit(host, found, now)


class FakeGitHub:
    """Stands in for the branch and the private change-log repository."""

    def __init__(self, files=None):
        self.files, self.head, self.commits, self.chunks = dict(files or {}), 'c0', [], {}
        self.history = {'c0': dict(self.files)}
        self.conflicts = 0
        self.fail_backup = self.crash_before_ref = self.crash_after_ref = False

    def read_published(self, repo, branch, ref=None):
        return (ref or self.head), 'tree', dict(self.history[ref] if ref else self.files)

    def commit_files(self, repo, branch, head, tree, files, message, author=None):
        if self.crash_before_ref:
            self.crash_before_ref = False
            raise KeyboardInterrupt
        if self.conflicts:  # Someone else (the renderer) committed first.
            self.conflicts -= 1
            self.head = f'other{self.conflicts}'
            raise hub.Conflict()
        assert head == self.head
        self.files.update(files)
        self.head = f'c{len(self.commits) + 1}'
        self.history[self.head] = dict(self.files)
        self.commits.append((message, sorted(files)))
        if self.crash_after_ref:
            self.crash_after_ref = False
            raise KeyboardInterrupt
        return self.head

    def put_chunk(self, repo, path, text, message, author=None):
        if self.fail_backup: raise hub.ApiError('PUT', path, 503)
        if self.chunks.get(path, text) != text: raise hub.Stop('different chunk')
        self.chunks[path] = text

    def fetch_chunks(self, repo):
        return {int(path.rsplit('/', 1)[1][:-6]): text for path, text in self.chunks.items()}


class HubCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'hub'
        self.gh = FakeGitHub()
        self.server = None  # What the pulled server answers; None = unreachable.

    def puller(self, alias):
        if self.server is None: raise RuntimeError('exit 255: connection timed out')
        return self.server

    def client(self, rows, now=NOW, host=CLIENT):
        return hub.receive(self.state, host, json.dumps(emit(host, rows, now)).encode(), now)

    def run_hub(self, now=NOW, config=CONFIG, **options):
        return hub.run(config, self.state, self.gh, now, puller=self.puller, **options)

    def first_run(self, order='server,client', unchanged=''):
        return self.run_hub(bootstrap={'through': '2026-12-05', 'order': order.split(','),
                                       'unchanged': [a for a in unchanged.split(',') if a], 'base': None})

    def days(self, host):
        return {d['date']: d['tokens'] for d in json.loads(self.gh.files[f'{host}.json'])['days']}

    def published_total(self):
        return sum(sum(self.days(name[:8]).values()) for name in self.gh.files)

    def ledger(self):
        conn = sqlite3.connect(str(self.state / 'ledger.sqlite3'))
        try: return {row[0]: row[1:] for row in conn.execute('SELECT * FROM responses')}
        finally: conn.close()


class OwnershipTests(HubCase):
    def test_response_reported_by_two_machines_in_one_run_goes_to_the_first_in_order(self):
        self.server = emit(SERVER, {K1: ('2026-12-04', 100), K2: ('2026-12-04', 50)})
        self.client({K2: ('2026-12-04', 50), K3: ('2026-12-03', 7)})
        status, _ = self.first_run()
        self.assertEqual(status, 0)
        self.assertEqual((self.days(SERVER), self.days(CLIENT)), ({'2026-12-04': 150}, {'2026-12-03': 7}))

    def test_owner_stays_when_a_higher_priority_machine_shows_the_response_later(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)})
        self.first_run()
        self.server = emit(SERVER, {K1: ('2026-12-03', 5), K2: ('2026-12-04', 100)})  # Late copy on the server.
        status, report = self.run_hub()
        self.assertEqual((status, self.ledger()[K2][0]), (0, CLIENT))
        self.assertEqual((self.days(SERVER), self.days(CLIENT), self.published_total()), ({'2026-12-03': 5}, {'2026-12-04': 100}, 105))
        self.assertIn({'publish': 'unchanged', 'files': 2}, report)

    def test_unreachable_server_is_skipped_and_nothing_is_counted_twice_when_it_returns(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K3: ('2026-12-03', 1)})
        self.first_run()
        self.server = None
        self.client({K3: ('2026-12-03', 1), K2: ('2026-12-04', 100)})
        status, report = self.run_hub()
        self.assertEqual(status, 1)  # Reported, not fatal.
        self.assertEqual([row['status'] for row in report if 'status' in row], ['failed', 'collected'])
        self.assertEqual(self.days(CLIENT), {'2026-12-03': 1, '2026-12-04': 100})
        self.server = emit(SERVER, {K1: ('2026-12-03', 5), K2: ('2026-12-04', 100)})
        self.assertEqual(self.run_hub()[0], 0)
        self.assertEqual(self.published_total(), 106)

    def test_same_input_again_changes_nothing(self):
        self.server = emit(SERVER, {K1: ('2026-12-04', 100)})
        self.client({K2: ('2026-12-04', 50)})
        self.first_run()
        self.client({K2: ('2026-12-04', 50)})
        status, report = self.run_hub()
        self.assertEqual((status, len(self.gh.commits), len(self.gh.chunks)), (0, 1, 1))
        self.assertIn({'ledger': 'committed', 'changedRows': 0, 'dryRun': False}, report)

    def test_later_copy_raises_each_count_and_moves_the_day_earlier(self):
        self.server = emit(SERVER, {K1: ('2026-12-01', 5)})
        self.client({K2: ('2026-12-04', [1, 100, 0, 7])})
        self.first_run()
        self.server = emit(SERVER, {K1: ('2026-12-01', 5), K2: ('2026-12-03', [3, 120, 2, 5])})
        self.assertEqual(self.run_hub()[0], 0)
        self.assertEqual(self.ledger()[K2], (CLIENT, '2026-12-03', 3, 120, 2, 7))
        self.assertEqual(self.days(CLIENT), {'2026-12-03': 132})  # 2026-12-04 went down, the running total did not.

    def test_open_day_is_kept_in_the_ledger_but_not_published(self):
        self.server = emit(SERVER, {K1: ('2026-12-04', 100)})
        self.client({K2: ('2026-12-03', 1)})
        self.first_run()
        self.server = emit(SERVER, {K1: ('2026-12-04', 100), K3: ('2026-12-06', 9)})
        self.run_hub()
        self.assertEqual(self.days(SERVER), {'2026-12-04': 100})
        self.assertIn(K3, self.ledger())
        self.run_hub(now=NOW + timedelta(days=1))
        self.assertEqual(self.days(SERVER), {'2026-12-04': 100, '2026-12-06': 9})

    def test_a_host_id_other_than_the_pinned_one_fails_only_that_source(self):
        self.server = emit(SERVER, {K1: ('2026-12-04', 100)})
        self.client({K2: ('2026-12-03', 1)})
        self.first_run()
        self.server = emit(OTHER, {K3: ('2026-12-04', 999)})
        self.client({K2: ('2026-12-03', 1), K3: ('2026-12-04', 9)})
        status, report = self.run_hub()
        self.assertEqual((status, report[0]['status'], self.ledger()[K3][0]), (1, 'failed', CLIENT))


class CheckpointTests(HubCase):
    def start(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)})
        self.first_run()

    def test_exit_right_after_the_branch_was_updated_needs_no_repair(self):
        self.start()
        self.client({K2: ('2026-12-04', 100), K3: ('2026-12-05', 9)})
        self.gh.crash_after_ref = True
        with self.assertRaises(KeyboardInterrupt): self.run_hub()
        status, report = self.run_hub()
        self.assertEqual((status, self.days(CLIENT)), (0, {'2026-12-04': 100, '2026-12-05': 9}))
        self.assertIn({'publish': 'unchanged', 'files': 2}, report)

    def test_exit_after_a_day_move_was_committed_but_before_the_branch_update_does_not_wedge(self):
        self.start()
        self.server = emit(SERVER, {K1: ('2026-12-03', 5), K2: ('2026-12-02', 120)})  # Earlier and larger copy of K2.
        self.gh.crash_before_ref = True
        with self.assertRaises(KeyboardInterrupt): self.run_hub()
        self.assertEqual(self.days(CLIENT), {'2026-12-04': 100})  # Branch still old; ledger already moved the day.
        status, _ = self.run_hub()
        self.assertEqual((status, self.days(CLIENT)), (0, {'2026-12-02': 120}))

    def test_ledger_behind_the_branch_stops_before_ingesting(self):
        self.start()
        self.gh.files[f'{CLIENT}.json'] = hub.render(CLIENT, {'2026-12-04': 100, '2026-12-05': 50})  # Another publisher.
        self.client({K2: ('2026-12-04', 100), K3: ('2026-12-05', 1)})
        with self.assertRaisesRegex(hub.Stop, 'behind the published totals'): self.run_hub()
        self.assertNotIn(K3, self.ledger())
        self.assertEqual(len(list((self.state / 'spool' / CLIENT).glob('*.json'))), 2)  # Batches kept for the next good run.

    def test_published_file_of_an_unknown_host_stops(self):
        self.start()
        self.gh.files[f'{OTHER}.json'] = hub.render(OTHER, {'2026-12-01': 1})
        with self.assertRaisesRegex(hub.Stop, 'no configured host'): self.run_hub()

    def test_a_lowered_published_file_is_rewritten_from_the_ledger(self):
        self.start()
        self.gh.files[f'{CLIENT}.json'] = hub.render(CLIENT, {'2026-12-04': 40})
        self.assertEqual((self.run_hub()[0], self.days(CLIENT)), (0, {'2026-12-04': 100}))

    def test_branch_moved_by_an_unrelated_commit_is_retried(self):
        self.start()
        self.client({K2: ('2026-12-04', 100), K3: ('2026-12-05', 9)})
        self.gh.conflicts = 2
        status, report = self.run_hub()
        self.assertEqual((status, report[-1]['publish'], self.days(CLIENT)['2026-12-05']), (0, 'published', 9))

    def test_running_totals_not_single_days_decide(self):
        self.assertIsNone(hub.first_shortfall({'2026-12-03': 100}, {'2026-12-02': 120}))
        self.assertEqual(hub.first_shortfall({'2026-12-02': 10, '2026-12-03': 100}, {'2026-12-02': 10, '2026-12-03': 99}), '2026-12-03')
        self.assertEqual(hub.first_shortfall({'2026-12-02': 100}, {'2026-12-03': 120}), '2026-12-02')

    def test_dry_run_touches_nothing(self):
        self.start()
        before = (self.ledger(), dict(self.gh.files), dict(self.gh.chunks))
        self.client({K2: ('2026-12-04', 100), K3: ('2026-12-05', 9)})
        status, report = self.run_hub(dry_run=True)
        self.assertEqual((status, report[-1]['publish'] if 'publish' in report[-1] else None), (0, 'dry-run'))
        self.assertEqual((self.ledger(), self.gh.files, self.gh.chunks), before)
        self.assertEqual(len(list((self.state / 'spool' / CLIENT).glob('*.json'))), 2)


class BackupTests(HubCase):
    def start(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', [1, 100, 0, 7])})
        self.first_run()

    def test_publish_waits_until_the_change_log_is_stored(self):
        self.start()
        self.client({K2: ('2026-12-04', [1, 100, 0, 7]), K3: ('2026-12-05', 9)})
        self.gh.fail_backup = True
        status, report = self.run_hub()
        self.assertEqual((status, report[-1]['backup'], len(self.gh.commits)), (1, 'failed', 1))
        self.assertIn(K3, self.ledger())  # Collected and committed locally all the same.
        self.gh.fail_backup = False
        self.assertEqual(self.run_hub()[0], 0)
        self.assertEqual((len(self.gh.chunks), self.days(CLIENT)['2026-12-05']), (2, 9))

    def test_replaying_the_change_log_gives_the_ledger_row_for_row(self):
        self.start()
        self.server = emit(SERVER, {K1: ('2026-12-03', 5), K2: ('2026-12-02', [3, 120, 2, 5])})
        self.client({K3: ('2026-12-05', 9)})
        self.run_hub()
        self.assertEqual(hub.verify_backup(CONFIG, self.state, self.gh)[1]['verifyBackup'], 'identical')
        live = self.ledger()
        self.state = Path(self.tmp.name) / 'rebuilt'
        self.assertEqual(hub.restore(CONFIG, self.state, self.gh), {'restore': 'done', 'chunks': 2, 'keys': 3})
        self.assertEqual(self.ledger(), live)
        status, report = self.run_hub()  # A restored ledger passes the checkpoint and has nothing new to publish.
        self.assertIn({'publish': 'unchanged', 'files': 2}, report)

    def test_a_damaged_or_missing_chunk_is_detected(self):
        self.start()
        self.client({K3: ('2026-12-05', 9)})
        self.run_hub()
        chunks = self.gh.fetch_chunks('o/ledger')
        with self.assertRaises(hub.Stop): hub.replay({2: chunks[2]})
        with self.assertRaises(hub.Stop): hub.replay({1: chunks[1].replace('100', '101'), 2: chunks[2]})
        self.assertEqual(len(hub.replay(chunks)[0]), 3)



class GitHubClientTests(unittest.TestCase):
    """The real client against scripted HTTP answers: [(status, body)] in call order."""

    def client(self, script, token='secret'):
        calls = []

        def urlopen(request, timeout):
            calls.append((request.get_method(), request.full_url.removeprefix(hub.GitHub.api), request.get_header('Authorization'),
                          json.loads(request.data) if request.data else None))
            status, body = script.pop(0)
            if status >= 400: raise urllib.error.HTTPError(request.full_url, status, 'error', {}, None)
            return io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())

        patcher = mock.patch.object(hub.urllib.request, 'urlopen', urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return hub.GitHub(token), calls

    def test_reads_the_host_files_at_the_branch_head(self):
        blob = base64.b64encode(b'{"x": 1}\n').decode()
        listing = [{'type': 'file', 'name': f'{SERVER}.json', 'sha': 'b1'}, {'type': 'dir', 'name': 'old', 'sha': 'd1'}]
        gh, calls = self.client([(200, {'object': {'sha': 'h'}}), (200, {'tree': {'sha': 't'}}), (200, listing), (200, {'content': blob})])
        self.assertEqual(gh.read_published('o/p', 'main'), ('h', 't', {f'{SERVER}.json': '{"x": 1}\n'}))
        self.assertEqual(calls[2][:2], ('GET', '/repos/o/p/contents/generated/claude-activity?ref=h'))

    def test_all_files_go_into_one_commit_that_never_forces_the_branch(self):
        gh, calls = self.client([(201, {'sha': 'tree2'}), (201, {'sha': 'commit2'}), (200, {})])
        author = {'name': 'n', 'email': 'e'}
        self.assertEqual(gh.commit_files('o/p', 'main', 'head1', 'tree1', {'b.json': 'B', 'a.json': 'A'}, 'msg', author), 'commit2')
        self.assertEqual([call[:2] for call in calls], [('POST', '/repos/o/p/git/trees'), ('POST', '/repos/o/p/git/commits'),
                                                        ('PATCH', '/repos/o/p/git/refs/heads/main')])
        self.assertEqual(calls[0][3], {'base_tree': 'tree1', 'tree': [
            {'path': 'generated/claude-activity/a.json', 'mode': '100644', 'type': 'blob', 'content': 'A'},
            {'path': 'generated/claude-activity/b.json', 'mode': '100644', 'type': 'blob', 'content': 'B'}]})
        self.assertEqual(calls[1][3], {'message': 'msg', 'tree': 'tree2', 'parents': ['head1'], 'author': author, 'committer': author})
        self.assertEqual(calls[2][3], {'sha': 'commit2', 'force': False})

    def test_a_branch_that_moved_is_a_conflict(self):
        for code in (409, 422):
            gh, _ = self.client([(201, {'sha': 't'}), (201, {'sha': 'c'}), (code, None)])
            with self.assertRaises(hub.Conflict): gh.commit_files('o/p', 'main', 'h', 't', {'a.json': 'A'}, 'msg')

    def test_a_chunk_sent_again_is_accepted_only_with_the_same_content(self):
        gh, calls = self.client([(201, {})])
        gh.put_chunk('o/l', 'log/00000/00000001.jsonl', 'same', 'm')
        self.assertEqual(calls[0][3], {'message': 'm', 'content': base64.b64encode(b'same').decode()})
        gh, _ = self.client([(422, None), (200, b'same')])  # Stored before, answer lost.
        gh.put_chunk('o/l', 'log/00000/00000001.jsonl', 'same', 'm')
        gh, _ = self.client([(422, None), (200, b'other')])
        with self.assertRaises(hub.Stop): gh.put_chunk('o/l', 'log/00000/00000001.jsonl', 'same', 'm')
        gh, _ = self.client([(503, None)])
        with self.assertRaises(hub.ApiError): gh.put_chunk('o/l', 'log/00000/00000001.jsonl', 'same', 'm')

    def test_an_expired_token_still_reads_the_public_branch_but_writes_nothing(self):
        gh, calls = self.client([(401, None), (200, {'object': {'sha': 'h'}}), (401, None), (200, {'tree': {'sha': 't'}}), (401, None), (200, [])])
        self.assertEqual(gh.read_published('o/p', 'main'), ('h', 't', {}))
        self.assertEqual([call[2] for call in calls], ['Bearer secret', None] * 3)
        gh, _ = self.client([(401, None)])
        with self.assertRaises(hub.ApiError): gh.put_chunk('o/l', 'log/00000/00000001.jsonl', 'x', 'm')

    def test_change_log_is_read_back_from_one_archive(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            for name, text in (('o-l-abc123/README.md', 'x'), ('o-l-abc123/log/00000/00000002.jsonl', 'two\n'), ('o-l-abc123/log/00000/00000001.jsonl', 'one\n')):
                info = tarfile.TarInfo(name)
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))
        gh, _ = self.client([(200, archive.getvalue())])
        self.assertEqual(gh.fetch_chunks('o/l'), {1: 'one\n', 2: 'two\n'})
        gh, _ = self.client([(404, None)])
        self.assertEqual(gh.fetch_chunks('o/l'), {})


class SpoolTests(HubCase):
    def test_batch_is_bound_to_its_host_and_validated_on_arrival(self):
        self.assertEqual(self.client({K1: ('2026-12-04', 5)})['status'], 'received')
        other = json.dumps(emit(OTHER, {K1: ('2026-12-04', 5)})).encode()
        with self.assertRaises(ValueError): hub.receive(self.state, CLIENT, other, NOW)
        future = json.dumps(emit(CLIENT, {K1: ('2026-12-04', 5)}, NOW + timedelta(days=30))).encode()
        with self.assertRaises(ValueError): hub.receive(self.state, CLIENT, future, NOW)
        with self.assertRaises(ValueError): hub.receive(self.state, CLIENT, b'x' * (hub.MAX_RECEIVE + 1), NOW)
        self.assertEqual([p.suffix for p in (self.state / 'spool' / CLIENT).iterdir()], ['.json'])

    def test_a_pushed_batch_is_read_by_its_length_without_waiting_for_end_of_file(self):
        payload = json.dumps(emit(CLIENT, {K1: ('2026-12-04', 5)})).encode()
        sent = []
        with mock.patch.object(emitter.subprocess, 'run', lambda command, **options: sent.append((command, options)) or mock.Mock(returncode=0, stdout=b'ok\n')):
            self.assertEqual(emitter.push('hub', payload), 'ok')
        self.assertEqual((sent[0][0][-1], sent[0][1]['input']), ('hub', b'%d\n' % len(payload) + payload))
        stream = io.BytesIO(sent[0][1]['input'] + b'never read')
        self.assertEqual(hub.receive(self.state, CLIENT, hub.read_framed(stream), NOW)['responses'], 1)
        self.assertEqual(stream.read(), b'never read')
        for bad in (payload, b'12', b'0\n', b'-5\nabcde', b'%d\n' % (hub.MAX_RECEIVE + 1), b'%d\n' % (len(payload) + 1) + payload):
            with self.assertRaises(ValueError, msg=bad[:20]): hub.read_framed(io.BytesIO(bad))

    def test_batches_are_removed_only_after_the_ledger_commit_and_do_not_refresh_last_seen(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)}, now=NOW - timedelta(hours=2))
        self.first_run()
        self.run_hub()
        self.assertEqual(list((self.state / 'spool' / CLIENT).glob('*.json')), [])
        seen = hub.describe(self.state)['hosts'][0]
        self.assertEqual((seen['alias'], seen['lastCollected']), ('client', '2026-12-05T23:00:00Z'))
        later = NOW + timedelta(days=15)
        status, report = self.run_hub(now=later)  # Nothing new from the client for 15 days.
        self.assertEqual(hub.describe(self.state)['hosts'][0]['lastCollected'], '2026-12-05T23:00:00Z')
        self.assertEqual((status, report[-1]), (1, {'warning': 'stale', 'source': 'client', 'host': CLIENT, 'lastCollected': '2026-12-05T23:00:00Z'}))

    def test_an_older_batch_arriving_late_does_not_move_last_seen_back(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)}, now=NOW - timedelta(hours=1))
        self.first_run()
        self.run_hub()  # The newer batch is in the ledger and gone from the spool.
        hub.receive(self.state, CLIENT, json.dumps(emit(CLIENT, {K3: ('2026-12-01', 1)}, NOW - timedelta(days=2))).encode(), NOW)
        self.run_hub()
        self.assertEqual(hub.describe(self.state)['hosts'][0]['lastCollected'], '2026-12-06T00:00:00Z')
        self.assertEqual(self.days(CLIENT), {'2026-12-01': 1, '2026-12-04': 100})


class BootstrapTests(HubCase):
    """Cutover: the files published by the old order-based hub must come out byte-identical."""

    def published_by_old_hub(self):
        # Old order was client first: the shared response K2 was counted for the client.
        self.gh = FakeGitHub({f'{CLIENT}.json': hub.render(CLIENT, {'2026-12-04': 150})})
        self.client({K1: ('2026-12-04', 100), K2: ('2026-12-04', 50), K3: ('2026-12-06', 1)})
        self.server = emit(SERVER, {K2: ('2026-12-04', 50), 'd' * 16: ('2026-12-05', 7)})

    def test_existing_attribution_is_kept_and_the_new_host_gets_only_unseen_responses(self):
        self.published_by_old_hub()
        status, report = self.first_run(order='client,server', unchanged='client')
        verified = next(row for row in report if 'bootstrap' in row)
        self.assertEqual((status, verified['keys'], verified['tokens'], verified['added'], verified['newFiles']),
                         (0, 3, 157, 7, [f'{SERVER}.json']))
        self.assertEqual((self.days(CLIENT), self.days(SERVER)), ({'2026-12-04': 150}, {'2026-12-05': 7}))
        self.assertEqual(self.gh.commits, [('Refresh Claude token activity through 2026-12-05', [f'{SERVER}.json'])])
        self.assertNotIn(K3, self.ledger())  # After --through: left for the first normal run,
        self.run_hub()                       # which still finds the pushed batch.
        self.assertEqual((self.ledger()[K3][:2], self.days(CLIENT)), ((CLIENT, '2026-12-06'), {'2026-12-04': 150}))
        self.assertEqual(list((self.state / 'spool' / CLIENT).glob('*.json')), [])

    def test_wrong_order_would_change_an_existing_file_and_commits_nothing(self):
        self.published_by_old_hub()
        with self.assertRaisesRegex(hub.Stop, 'would change the existing file'): self.first_run(order='server,client', unchanged='client')
        self.assertEqual((self.ledger(), self.gh.commits, self.gh.chunks), ({}, [], {}))
        self.assertEqual(len(list((self.state / 'spool' / CLIENT).glob('*.json'))), 1)

    def test_needs_every_source_an_empty_ledger_and_the_base_commit(self):
        self.published_by_old_hub()
        self.server = None
        with self.assertRaisesRegex(hub.Stop, 'missing: server'): self.first_run(order='client,server', unchanged='client')
        self.server = emit(SERVER, {K2: ('2026-12-04', 50)})
        self.gh.history['old'] = {f'{CLIENT}.json': hub.render(CLIENT, {'2026-12-04': 1})}
        with self.assertRaisesRegex(hub.Stop, 'changed since the base commit'):
            self.run_hub(bootstrap={'through': '2026-12-05', 'order': ['client', 'server'], 'unchanged': ['client'], 'base': 'old'})
        self.assertEqual(self.first_run(order='client,server', unchanged='client')[0], 0)
        with self.assertRaisesRegex(hub.Stop, 'empty ledger'): self.first_run(order='client,server', unchanged='client')

    def test_a_normal_run_refuses_an_empty_ledger(self):
        with self.assertRaisesRegex(hub.Stop, 'ledger is empty'): self.run_hub()

    def test_only_dates_and_totals_are_published(self):
        self.published_by_old_hub()
        self.first_run(order='client,server', unchanged='client')
        for text in self.gh.files.values():
            self.assertEqual(set(json.loads(text)), {'schema', 'source', 'host', 'dataThrough', 'days'})
            for key in (K1, K2, 'd' * 16): self.assertNotIn(key, text)


def retired(*aliases):
    return {**CONFIG, 'sources': [{**source, 'retired': True} if source['alias'] in aliases else source for source in CONFIG['sources']]}


class RetiredTests(HubCase):
    """A machine that no longer exists: its history stays published and nothing is asked of it."""

    def start(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)})
        self.first_run()
        self.run_hub()

    def test_retired_server_is_not_contacted_and_causes_no_failure_or_warning(self):
        self.start()
        self.server = None  # Deleted: any pull would fail.
        later = NOW + timedelta(days=40)
        self.client({K2: ('2026-12-04', 100), K3: ('2027-01-10', 9)}, now=later)
        status, report = self.run_hub(now=later, config=retired('server'))
        self.assertEqual((status, report[0]), (0, {'source': 'server', 'host': SERVER, 'status': 'retired'}))
        self.assertEqual([row for row in report if 'warning' in row], [])
        self.assertEqual((self.days(SERVER), self.days(CLIENT)), ({'2026-12-03': 5}, {'2026-12-04': 100, '2027-01-10': 9}))

    def test_without_the_mark_a_deleted_server_fails_every_run_and_dropping_it_stops_the_hub(self):
        self.start()
        self.server = None
        self.assertEqual(self.run_hub(now=NOW + timedelta(days=5))[0], 1)
        only_client = {**CONFIG, 'sources': [source for source in CONFIG['sources'] if source['alias'] == 'client']}
        with self.assertRaisesRegex(hub.Stop, 'no configured host'): self.run_hub(config=only_client)

    def test_retired_client_can_add_nothing_new_but_a_batch_already_waiting_is_taken(self):
        self.start()
        self.client({K2: ('2026-12-04', 100), K3: ('2026-12-05', 9)})  # Arrived before the machine was retired.
        config = retired('client')
        self.assertEqual((hub.accepts_push(CONFIG, CLIENT), hub.accepts_push(config, CLIENT), hub.accepts_push(CONFIG, SERVER)), (True, False, False))
        self.assertEqual((self.run_hub(config=config)[0], self.days(CLIENT)['2026-12-05']), (0, 9))
        later = NOW + timedelta(days=40)
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)}, later)
        status, report = self.run_hub(now=later, config=config)
        self.assertEqual((status, report[1]), (0, {'source': 'client', 'host': CLIENT, 'status': 'retired'}))
        self.assertEqual([row for row in report if 'warning' in row], [])

    def test_first_run_refuses_a_retired_source(self):
        self.server = emit(SERVER, {K1: ('2026-12-03', 5)})
        self.client({K2: ('2026-12-04', 100)})
        with self.assertRaisesRegex(hub.Stop, 'retired'):
            self.run_hub(config=retired('server'), bootstrap={'through': '2026-12-05', 'order': ['server', 'client'], 'unchanged': [], 'base': None})


if __name__ == '__main__': unittest.main()
