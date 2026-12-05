"""Keep the token badges tied to the published per-tool totals and free of active content."""
from datetime import date
import importlib.util
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

spec = importlib.util.spec_from_file_location('render_badges', Path(__file__).resolve().parents[1]/'scripts/render_badges.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

TODAY = date(2026, 12, 5)


def codex(days=(('2026-12-01', 1_200_000_000), ('2026-12-02', 34_567)), lifetime=None):
    data = {'schema': 1, 'days': [{'date': d, 'tokens': t} for d, t in days]}
    if lifetime is not None: data['summary'] = {'lifetimeTokens': lifetime}
    return data


def host(name, days):
    return {f'{name}.json': {'schema': 1, 'host': name, 'days': [{'date': d, 'tokens': t} for d, t in days]}}


class BadgeTests(unittest.TestCase):
    def test_totals_are_per_tool_across_hosts(self):
        claude = {**host('1ea969af', [('2026-12-01', 10)]), **host('3f87ec80', [('2026-12-01', 5), ('2026-12-03', 7)])}
        self.assertEqual(m.totals(codex(), claude, TODAY), {'codex': 1_200_034_567, 'claudecode': 22})

    def test_reject_mismatch_future_bad_host_and_empty(self):
        good = host('1ea969af', [('2026-12-01', 10)])
        with self.assertRaises(ValueError): m.totals(codex(lifetime=1), good, TODAY)
        with self.assertRaises(ValueError): m.totals(codex((('2026-12-09', 5),)), good, TODAY)
        with self.assertRaises(ValueError): m.totals(codex(), {'1ea969af.json': {**good['1ea969af.json'], 'host': 'ffffffff'}}, TODAY)
        with self.assertRaises(ValueError): m.totals(codex(), {}, TODAY)
        with self.assertRaises(ValueError): m.totals(None, good, TODAY)

    def test_short_format(self):
        self.assertEqual([m.short(n) for n in (999, 1_500, 2_879_433_756, 13_301_345_521, 123_456_789_012, 4 * 10**12)],
                         ['999', '1.50K', '2.88B', '13.30B', '123.5B', '4.00T'])

    def test_badge_is_static_labelled_and_brand_colored(self):
        for key, color in (('codex', '#3941FF'), ('claudecode', '#D97757')):
            for theme in m.THEMES:
                svg = m.badge(key, 13_301_345_521, theme)
                root = ET.fromstring(svg)
                tags = {n.tag.rsplit('}', 1)[-1] for n in root.iter()}
                self.assertFalse(tags & {'script', 'foreignObject', 'image', 'style', 'a'})
                self.assertIn('13,301,345,521 tokens', root.get('aria-label'))
                self.assertIn('13.30B', svg)
                self.assertIn(color, svg)
                self.assertEqual(root.get('height'), '32')
                self.assertGreater(int(root.get('width')), 150)

    def test_glyphs_come_from_tool_tiles(self):
        for _, icon, _ in m.TOOLS.values():
            self.assertTrue(m.glyph_path(icon).startswith('M'))


if __name__ == '__main__':
    unittest.main()
