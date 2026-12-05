from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


claude = load('claude_activity')
ai = load('ai_activity')
TODAY = date(2026, 11, 28)
NOW = datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)
HOST = '0a1b2c3d'


def line(msg_id, req, stamp, output=10, cache_read=100, kind='assistant'):
    return json.dumps({'type': kind, 'requestId': req, 'timestamp': stamp, 'cwd': '/home/secret-project',
                       'message': {'id': msg_id, 'model': 'claude-opus-5-5', 'content': [{'text': 'private'}],
                                   'usage': {'input_tokens': 1, 'output_tokens': output,
                                             'cache_creation_input_tokens': 5, 'cache_read_input_tokens': cache_read}}})


class ResponseTests(unittest.TestCase):
    def responses(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            for i, lines in enumerate(files):
                path = Path(tmp) / 'projects' / f'p{i}' / 'session.jsonl'
                path.parent.mkdir(parents=True)
                path.write_text('\n'.join(lines) + '\nnot json\n', encoding='utf-8')
            return claude.responses([Path(tmp)])

    def test_repeated_response_is_one_record_with_the_largest_counts_and_earliest_time(self):
        first = [line('m1', 'r1', '2026-11-27T00:00:05Z', output=10, cache_read=90), line('m1', 'r1', '2026-11-27T00:00:06Z', output=3)]
        resumed = [line('m1', 'r1', '2026-11-26T23:59:59Z', output=2, cache_read=50), line('m2', 'r2', '2026-11-27T23:59:59Z')]
        self.assertEqual(sorted(self.responses([first, resumed]).values()),
                         [('2026-11-26', [1, 10, 5, 100]), ('2026-11-27', [1, 10, 5, 100])])

    def test_days_use_utc_user_lines_are_skipped_and_the_open_day_is_included(self):
        lines = [line('m1', 'r1', '2026-11-28T08:59:00Z'), line('m2', 'r2', '2026-11-27T15:30:00Z', kind='user'),
                 line('m3', 'r3', '2026-11-28T08:00:00+09:00')]
        self.assertEqual(sorted(day for day, _ in self.responses([lines]).values()), ['2026-11-27', '2026-11-28'])

    def test_missing_projects_directory_is_an_error_not_an_empty_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError): claude.responses([Path(tmp)])


class EmitTests(unittest.TestCase):
    good = {'schema': 2, 'source': claude.SOURCE, 'host': HOST, 'generatedAt': '2026-11-28T09:00:00Z',
            'responses': [['a' * 16, '2026-11-27', [1, 2, 3, 4]]]}

    def test_emit_carries_only_hashes_days_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'projects' / 'p' / 's.jsonl'
            path.parent.mkdir(parents=True)
            path.write_text(line('msg_secret', 'req_secret', '2026-11-27T01:00:00Z') + '\n', encoding='utf-8')
            sent = json.dumps(claude.emit(HOST, claude.responses([Path(tmp)]), NOW))
        for private in ('msg_secret', 'req_secret', 'secret-project', 'claude-opus', 'private'): self.assertNotIn(private, sent)
        self.assertEqual(set(json.loads(sent)), {'schema', 'source', 'host', 'generatedAt', 'responses'})
        generated, found = claude.parse_emit(json.loads(sent), HOST, NOW)
        self.assertEqual((generated, list(found.values())), (NOW, [('2026-11-27', (1, 10, 5, 100))]))

    def test_emit_is_accepted_only_from_the_expected_host(self):
        self.assertEqual(claude.parse_emit(self.good, HOST, NOW)[1], {'a' * 16: ('2026-11-27', (1, 2, 3, 4))})
        with self.assertRaises(ValueError): claude.parse_emit(self.good, 'ffffffff', NOW)

    def test_invalid_records_are_refused(self):
        row = self.good['responses'][0]
        for bad in ({**self.good, 'schema': 1}, {**self.good, 'source': 'other'}, {**self.good, 'generatedAt': None},
                    {**self.good, 'responses': None}, {**self.good, 'responses': [row, row]},
                    {**self.good, 'responses': [['raw-message-id', '2026-11-27', [1, 2, 3, 4]]]},
                    {**self.good, 'responses': [['a' * 16, '2026-11-27', [1, 2, 3, -4]]]},
                    {**self.good, 'responses': [['a' * 16, '2026-11-27', [0, 0, 0, 0]]]},
                    {**self.good, 'responses': [['a' * 16, '2026-11-27', [1, 2, 3]]]},
                    {**self.good, 'responses': [['a' * 16, '2026-11-27', 10]]},
                    {**self.good, 'responses': [['a' * 16, '2026-11-7', [1, 2, 3, 4]]]}):
            with self.assertRaises(ValueError, msg=bad): claude.parse_emit(bad, HOST, NOW)

    def test_a_clock_ahead_of_the_hub_is_refused_beyond_a_small_skew(self):
        claude.parse_emit({**self.good, 'generatedAt': '2026-11-28T09:04:00Z'}, HOST, NOW)
        with self.assertRaises(ValueError): claude.parse_emit({**self.good, 'generatedAt': '2026-11-28T09:06:00Z'}, HOST, NOW)
        with self.assertRaises(ValueError): claude.parse_emit({**self.good, 'responses': [['a' * 16, '2026-11-29', [1, 2, 3, 4]]]}, HOST, NOW)
        later = NOW + timedelta(days=30)  # A batch may be read long after it was made.
        self.assertEqual(claude.parse_emit(self.good, HOST, later)[0], NOW)


class HostIdTests(unittest.TestCase):
    def test_register_creates_the_id_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state' / 'claude-host-id'
            first = claude.register(path)
            self.assertRegex(first, r'^[0-9a-f]{8}$')
            self.assertEqual((claude.register(path), claude.read_host_id(path)), (first, first))

    def test_emit_never_creates_an_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'claude-host-id'
            with self.assertRaises(FileNotFoundError): claude.read_host_id(path)
            projects = Path(tmp) / 'claude' / 'projects' / 'p'
            projects.mkdir(parents=True)
            (projects / 's.jsonl').write_text(line('m1', 'r1', '2026-11-27T01:00:00Z') + '\n', encoding='utf-8')
            command = [sys.executable, '-I', '-B', str(SCRIPTS / 'claude_activity.py'), '--emit',
                       '--claude-dir', str(Path(tmp) / 'claude'), '--host-id-file', str(path)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout, path.exists()), (1, '', False))
            self.assertIn('--register', result.stderr)
            path.write_text('not-an-id\n', encoding='utf-8')
            with self.assertRaises(ValueError): claude.read_host_id(path)
            path.write_text(HOST + '\n', encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            sent = json.loads(result.stdout)
            self.assertEqual((sent['host'], [row[1:] for row in sent['responses']]), (HOST, [['2026-11-27', [1, 10, 5, 100]]]))


class CombineTests(unittest.TestCase):
    codex = {'schema': 1, 'dataThrough': '2026-11-26', 'days': [{'date': '2026-11-25', 'tokens': 10}, {'date': '2026-11-26', 'tokens': 20}]}

    def host(self, host, days):
        return {f'{host}.json': {'schema': 1, 'host': host, 'days': [{'date': d, 'tokens': n} for d, n in days]}}

    def test_sums_codex_and_every_host_per_day(self):
        hosts = {**self.host('0a1b2c3d', [('2026-11-26', 5), ('2026-11-27', 7)]), **self.host('ffff0000', [('2026-11-26', 1)])}
        result = ai.combine(self.codex, hosts, TODAY)
        self.assertEqual(result['days'], [{'date': '2026-11-25', 'tokens': 10}, {'date': '2026-11-26', 'tokens': 26},
                                          {'date': '2026-11-27', 'tokens': 7}])
        self.assertEqual((result['dataThrough'], result['sources']), ('2026-11-27', 3))

    def test_works_with_either_source_missing(self):
        self.assertEqual(ai.combine(None, self.host('0a1b2c3d', [('2026-11-27', 7)]), TODAY)['dataThrough'], '2026-11-27')
        self.assertEqual(ai.combine(self.codex, {}, TODAY)['dataThrough'], '2026-11-26')

    def test_rejects_mislabelled_future_or_duplicate_host_data(self):
        for files in ({'0a1b2c3d.json': self.host('ffff0000', [('2026-11-26', 1)])['ffff0000.json']},
                      self.host('0a1b2c3d', [('2026-11-29', 1)]),
                      self.host('0a1b2c3d', [('2026-11-26', 1), ('2026-11-26', 2)]),
                      {'laptop.json': {'schema': 1, 'host': 'laptop', 'days': []}}):
            with self.assertRaises(ValueError): ai.combine(self.codex, files, TODAY)


if __name__ == '__main__': unittest.main()
