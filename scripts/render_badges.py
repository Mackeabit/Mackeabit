"""Render the Codex and Claude Code lifetime-token badges shown above the activity snake.

Reads the same published sources as ai_activity.py (generated/codex-activity.json and
generated/claude-activity/*.json), sums each tool separately and writes four static SVGs:
generated/tokens-{codex,claudecode}-{dark,light}.svg. Standard library only.

Brand colors: Claude Code #D97757 (simple-icons), Codex #B1A7FF -> #7A9DFF -> #3941FF
(the gradient of @lobehub/icons-static-svg@1.101.0 codex-color.svg, the source of assets/tools/codex.svg).
Glyphs are read from assets/tools/*.svg so the badges and the Tech & Tools tiles stay identical.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ai_activity import HOST_FILE, daily  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
TOOLS = {  # key: (display name, icon file, ring/disc fill)
    'codex': ('Codex', 'codex.svg', ('#B1A7FF', '#7A9DFF', '#3941FF')),
    'claudecode': ('Claude Code', 'claudecode.svg', ('#D97757',)),
}
THEMES = {
    'dark': {'bg': '#161b22', 'fg': '#e6edf3', 'muted': '#9198a1'},
    'light': {'bg': '#ffffff', 'fg': '#1f2328', 'muted': '#59636e'},
}
# Widest advance (em) of Segoe UI, Arial and Helvetica for each character the badges print.
_CHARS = ' .0123456789BCKMTadeklnostux'
_ADV = {
    400: [0.28, 0.28, 0.56, 0.56, 0.56, 0.56, 0.56, 0.56, 0.56, 0.56, 0.56, 0.56, 0.67, 0.72, 0.67, 0.9, 0.61, 0.56, 0.59, 0.56, 0.5, 0.24, 0.57, 0.59, 0.5, 0.34, 0.57, 0.5],
    600: [0.28, 0.28, 0.56, 0.56, 0.56, 0.56, 0.58, 0.56, 0.56, 0.56, 0.56, 0.56, 0.72, 0.72, 0.72, 0.92, 0.61, 0.56, 0.61, 0.56, 0.56, 0.28, 0.61, 0.61, 0.56, 0.36, 0.61, 0.56],
    700: [0.28, 0.28, 0.58, 0.58, 0.58, 0.58, 0.58, 0.58, 0.58, 0.58, 0.58, 0.58, 0.72, 0.72, 0.72, 0.96, 0.61, 0.56, 0.62, 0.56, 0.56, 0.28, 0.61, 0.61, 0.56, 0.39, 0.61, 0.56],
}
WIDTH = {w: dict(zip(_CHARS, row)) for w, row in _ADV.items()}


def text_width(text, size, weight=400):
    return sum(WIDTH[weight].get(ch, 0.62) for ch in text) * size


def short(n):
    for div, suffix in ((10**12, 'T'), (10**9, 'B'), (10**6, 'M'), (10**3, 'K')):
        if n >= div:
            value = n / div
            return f'{value:.2f}{suffix}' if value < 100 else f'{value:.1f}{suffix}'
    return str(n)


def totals(codex, claude_files, today=None):
    """Lifetime tokens per tool, validated exactly like the snake's combined series."""
    today = today or datetime.now(timezone.utc).date()
    if codex is None or codex.get('schema') != 1: raise ValueError('Codex activity file missing or unexpected')
    codex_days = daily(codex['days'], 'tokens', today, 'Codex')
    codex_total = sum(codex_days.values())
    lifetime = codex.get('summary', {}).get('lifetimeTokens')
    if lifetime is not None and lifetime != codex_total: raise ValueError('Codex days do not add up to lifetimeTokens')
    claude_total = 0
    for name, data in sorted(claude_files.items()):
        match = HOST_FILE.match(name)
        if not match or data.get('schema') != 1 or data.get('host') != match.group(1):
            raise ValueError(f'Unexpected Claude activity file {name}')
        claude_total += sum(daily(data['days'], 'tokens', today, name).values())
    if codex_total <= 0 or claude_total <= 0: raise ValueError('A badge would show zero tokens')
    return {'codex': codex_total, 'claudecode': claude_total}


def glyph_path(icon):
    """The tool's 24x24 glyph path from its Tech & Tools tile."""
    paths = re.findall(r'<path[^>]* d="([^"]+)"', (ROOT / 'assets' / 'tools' / icon).read_text(encoding='utf-8'))
    if len(paths) != 1: raise ValueError(f'Expected one glyph path in {icon}')
    return paths[0]


def badge(key, tokens, theme):
    name, icon, colors = TOOLS[key]
    t = THEMES[theme]
    h, x_text = 32, 36
    number, unit = short(tokens), ' tokens'
    x_number = x_text + text_width(name, 12, 600) + 10
    w = round(x_number + text_width(number, 13, 700) + text_width(unit, 12) + 14)
    label = f'{name}: {tokens:,} tokens'
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="{label}">',
           f'<title>{label}</title>']
    if len(colors) > 1:
        stops = ''.join(f'<stop offset="{i / (len(colors) - 1):.2f}" stop-color="{c}"/>' for i, c in enumerate(colors))
        out.append(f'<defs><linearGradient id="ring" x1="0" y1="0" x2="1" y2="0">{stops}</linearGradient>'
                   f'<linearGradient id="disc" x1="0" y1="0" x2="0" y2="1">{stops}</linearGradient></defs>')
        ring, disc = 'url(#ring)', 'url(#disc)'
    else:
        ring = disc = colors[0]
    out += [f'<rect x=".75" y=".75" width="{w - 1.5}" height="{h - 1.5}" rx="{(h - 1.5) / 2}" fill="{t["bg"]}" stroke="{ring}" stroke-width="1.5"/>',
            f'<circle cx="16" cy="16" r="11.5" fill="{disc}"/>',
            f'<path transform="translate(9 9) scale(.5833)" fill="#ffffff" fill-rule="evenodd" d="{glyph_path(icon)}"/>',
            f'<text x="{x_text}" y="20.5" font-family="{FONT}" font-size="12" font-weight="600" fill="{t["muted"]}">{name}</text>',
            f'<text x="{x_number:.1f}" y="20.5" font-family="{FONT}" font-size="12" fill="{t["muted"]}">'
            f'<tspan font-size="13" font-weight="700" fill="{t["fg"]}">{number}</tspan>{unit}</text>',
            '</svg>\n']
    return ''.join(out)


def main():
    codex_path = ROOT / 'generated' / 'codex-activity.json'
    codex = json.loads(codex_path.read_text(encoding='utf-8')) if codex_path.exists() else None
    folder = ROOT / 'generated' / 'claude-activity'
    claude = {p.name: json.loads(p.read_text(encoding='utf-8')) for p in sorted(folder.glob('*.json'))} if folder.is_dir() else {}
    counts = totals(codex, claude)
    for key, tokens in counts.items():
        for theme in THEMES:
            (ROOT / 'generated' / f'tokens-{key}-{theme}.svg').write_text(badge(key, tokens, theme), encoding='utf-8', newline='\n')
    print(f"Badges: Codex {counts['codex']:,} tokens, Claude Code {counts['claudecode']:,} tokens.")


if __name__ == '__main__':
    main()
