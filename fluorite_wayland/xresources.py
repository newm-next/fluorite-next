"""
Takes the colors, borders and gaps of ~/.Xresources over into wayland.conf. Done once, the file is not used otherwise
"""
from __future__ import annotations
from typing import Optional

import os
import re

from .conf import parse


def _read(path: str, defines: dict[str, str], depth: int = 0) -> dict[str, str]:
    """
    xrdb passes the file through the C preprocessor, #define and #include are commonly used for color schemes
    """
    result: dict[str, str] = {}
    with open(path) as f:
        text = re.sub(r'\\\n', '', re.sub(r'/\*.*?\*/', '', f.read(), flags=re.S))
    for line in text.split('\n'):
        line = line.strip()
        if m := re.match(r'#\s*define\s+(\w+)\s+(.*)', line):
            defines[m[1]] = m[2].strip()
        elif m := re.match(r'#\s*include\s+["<](.+?)[">]', line):
            included = os.path.join(os.path.dirname(path), os.path.expanduser(m[1]))
            if depth < 10 and os.path.exists(included):
                result.update(_read(included, defines, depth + 1))
        elif m := re.match(r'(?:fluorite\s*[.*]|\*\.?)\s*(\w+)\s*:\s*(.*)', line):
            value = m[2].strip()
            for _ in range(10):
                value = defines.get(value, value)
            if line.startswith('*') and m[1] in result:
                continue
            result[m[1]] = value
    return result


def convert(text: str, resources: str) -> str:
    """
    text: wayland.conf. Whatever it has got already stays as it is
    """
    defines: dict[str, str] = {}
    have = _read(resources, defines)
    root = parse(text)

    def color(v: Optional[str]) -> Optional[str]:
        return '#' + v.lstrip('#').lower() if v is not None and re.fullmatch(r'#?[0-9a-fA-F]{6}', v) else None

    colors = {'color%d' % i: c for i in range(16) if (c := color(have.get('color%d' % i))) is not None}
    accent = color(defines.get('pr')) or color(have.get('border_focused'))
    if accent is not None:
        colors['accent'] = accent

    def number(*names: str) -> Optional[str]:
        return next((have[n] for n in names if re.fullmatch(r'-?\d+', have.get(n, ''))), None)

    def named(v: Optional[str], *first: str) -> Optional[str]:
        return v and '"%s"' % next((n for n in [*first, *colors] if colors.get(n) == v), v)

    def lines(section: str, values: dict[str, Optional[str]]) -> str:
        there = {k for s in root.sections.get(section, []) for k in s.values}
        width = max(len(k) for k in values) // 4 + 1
        return ''.join('\t%s%s= %s\n' % (k, '\t' * (width - len(k) // 4), v) for k, v in values.items() if v is not None and k not in there)

    border = lines('border', {'width': number('border_width'), 'focused': named(color(have.get('border_focused')), 'accent'),
                              'unfocused': named(color(have.get('border_unfocused')), 'color8')})
    new = ''
    if 'colors' not in root.sections and colors:
        new += '# Colors can be used by their name anywhere in here\ncolors {\n%s}\n\n' % lines('colors', {k: '"%s"' % v for k, v in colors.items()})
    if 'layout' not in root.sections:
        gaps = lines('layout', {'inner_gaps': number('inner_gaps', 'gaps'), 'outer_gaps': number('outer_gaps', 'gaps'),
                                'stack_offset': number('stack_offset'), 'default_master_offset': number('default_master_offset')})
        new += 'layout {\n%s}\n\n' % gaps if gaps else ''

    block = re.search(r'^border[ \t]*\{[ \t]*\n', text, re.M)
    if block is None:
        return text.rstrip('\n') + '\n\n' + new + ('border {\n%s}\n' % border if border else '')
    return text[:block.start()] + new + block.group() + border + text[block.end():]


def main(conf: str, resources: str) -> bool:
    """
    Whether there was anything to do
    """
    try:
        with open(conf) as f:
            text = f.read()
    except FileNotFoundError:
        text = ''
    if not os.path.exists(resources) or {'colors', 'layout'} <= set(parse(text).sections):
        return False
    new = convert(text, resources)
    parse(new)
    if new == text:
        return False
    if text and not os.path.exists(conf + '.before-import'):
        with open(conf + '.before-import', 'w') as f:
            f.write(text)
    with open(conf, 'w') as f:
        f.write(new)
    return True
