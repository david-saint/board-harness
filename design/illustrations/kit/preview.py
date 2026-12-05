#!/usr/bin/env python3
"""Render a contact sheet of portraits: usage  preview.py out.png [name ...]
Each row: idle at 400 px, working (with glow) at 400 px, then working at 168 px and idle at 96 px (the sizes the page uses)."""
import sys, re, pathlib, subprocess, tempfile, shutil, urllib.parse
KIT = pathlib.Path(__file__).resolve().parent; ILL = KIT.parent
out = pathlib.Path(sys.argv[1]).resolve(); names = sys.argv[2:] or sorted(p.stem for p in ILL.glob('*.svg') if p.stem != 'folder')
tmp = pathlib.Path(tempfile.mkdtemp())
rows = []
for n in names:
    s = (ILL / f'{n}.svg').read_text()
    (tmp / f'{n}-work.svg').write_text(s)
    (tmp / f'{n}-idle.svg').write_text(re.sub(r'<g class="glow".*?</g>\n', '', s, flags=re.S))
    rows.append(f'<div class="r"><b>{n}</b><img src="{n}-idle.svg" width="400"><img src="{n}-work.svg" width="400"><img src="{n}-work.svg" width="168"><img src="{n}-idle.svg" width="96"></div>')
html = ('<!doctype html><meta charset="utf-8"><style>body{margin:0;background:#f6f2ea;font:600 15px/1 system-ui;color:#1f1b16}'
        '.r{display:flex;align-items:flex-end;gap:28px;padding:14px 20px;border-bottom:1px solid #ddd3c2}.r b{width:80px}</style>' + ''.join(rows))
(tmp / 'sheet.html').write_text(html)
h = 300 * len(names) + 10
C = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
prof = tempfile.mkdtemp()
subprocess.run([C, '--headless=new', f'--user-data-dir={prof}', '--allow-file-access-from-files', '--hide-scrollbars', '--virtual-time-budget=4000',
                f'--window-size=1260,{h}', f'--screenshot={out}', 'file://' + urllib.parse.quote(str(tmp / 'sheet.html'))],
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
shutil.rmtree(prof, ignore_errors=True); shutil.rmtree(tmp, ignore_errors=True)
print(out)
