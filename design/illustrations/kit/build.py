#!/usr/bin/env python3
"""Build the agent portraits (illustrations/<name>.svg) from drawing fragments (kit/src/<name>.svg).

Every portrait shares one construction so the set stays cohesive:
  - viewBox 0 32 400 268, subject standing on a ground rule at y=268
  - an ink layer: flat shapes painted in "tone colours", turned into a 45 degree dot screen by the htD filter
  - a glow layer: an amber sun disc behind the subject (15 degree dot screen, htA filter), with the subject's
    silhouette knocked out of it. The page shows the glow only while the agent is working.

Tone colours (ink layer): #00GGff where GG = 255 * (1 - darkness).  #0000ff is solid ink, #00ffff is no ink.
Paper (knock-out) is #000000 or #ffffff. Gradients between tone colours give soft shading.

Fragment format (kit/src/<name>.svg):
  <fragment name="acorn" label="acorn, drawn as ..." sun="205,120,90" ground="rule">
    <defs> ...gradients, ids must start with "acorn-"... </defs>
    ...shapes...
  </fragment>
sun: cx,cy,r of the amber disc (optional, default 205,120,90). ground: "rule" (default) or "none".
"""
import re, sys, pathlib

KIT = pathlib.Path(__file__).resolve().parent
OUT = KIT.parent

SHARED = (
    '<radialGradient id="spotg" cx="0.5" cy="0.5" r="0.7071"><stop offset="0" stop-color="#ff0000"/><stop offset="0.25" stop-color="#ef0000"/>'
    '<stop offset="0.5" stop-color="#bf0000"/><stop offset="0.75" stop-color="#700000"/><stop offset="1" stop-color="#000000"/></radialGradient>'
    '<pattern id="scrKM" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="6" fill="url(#spotg)"/></pattern>'
    '<pattern id="scrAM" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(15)"><rect width="6" height="6" fill="url(#spotg)"/></pattern>'
    '<filter id="htD" x="0" y="0" width="1" height="1" color-interpolation-filters="sRGB"><feColorMatrix type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0.5 -0.5 0.5 0 0"/>'
    '<feComponentTransfer result="m"><feFuncA type="linear" slope="14" intercept="-7.3"/></feComponentTransfer><feFlood flood-color="#3b342c"/><feComposite operator="in" in2="m"/></filter>'
    '<filter id="htA" x="0" y="0" width="1" height="1" color-interpolation-filters="sRGB"><feColorMatrix type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0.5 0.5 0 0 0"/>'
    '<feComponentTransfer result="m"><feFuncA type="linear" slope="14" intercept="-7.3"/></feComponentTransfer><feFlood flood-color="#e0952a"/><feComposite operator="in" in2="m"/></filter>'
    '<filter id="kblack" color-interpolation-filters="sRGB"><feColorMatrix type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0"/></filter>'
    '<radialGradient id="shadowg"><stop offset="0" stop-color="#005766"/><stop offset="1" stop-color="#00000f"/></radialGradient>'
)
GROUND = '<rect x="30" y="268" width="340" height="2.6" rx="1.3" fill="#00529e"/>'


def sun_grad(n, cx, cy, r):
    return (f'<radialGradient id="{n}-sun" gradientUnits="userSpaceOnUse" cx="{cx}" cy="{cy}" r="{r}" fx="{cx-22}" fy="{cy-20}">'
            '<stop offset="0" stop-color="#00b200"/><stop offset="0.55" stop-color="#008f00"/><stop offset="0.88" stop-color="#006b00"/>'
            '<stop offset="1" stop-color="#000000"/></radialGradient>')


def assemble(n, label, defs, ink_id, glow_id, vb="0 32 400 268"):
    x, y, w, h = vb.split()
    return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="{vb}" width="{w}" height="{h}" role="img" aria-label="{label}">\n'
            f'<title>{label}</title>\n<defs>{SHARED}\n{defs}\n</defs>\n'
            f'<g class="glow" style="filter:url(#htA)"><rect x="{x}" y="{y}" width="{w}" height="{h}" fill="url(#scrAM)"/><use href="#{glow_id}" style="mix-blend-mode:screen"/></g>\n'
            f'<g class="ink" style="filter:url(#htD)"><rect x="{x}" y="{y}" width="{w}" height="{h}" fill="url(#scrKM)"/><use href="#{ink_id}" style="mix-blend-mode:screen"/></g>\n'
            '</svg>\n')


def build_fragment(path):
    s = path.read_text()
    m = re.search(r'<fragment\s([^>]*)>(.*)</fragment>', s, re.S)
    if not m:
        raise SystemExit(f'{path.name}: no <fragment> element')
    attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
    body = m.group(2)
    n = attrs['name']
    if n != path.stem:
        raise SystemExit(f'{path.name}: name="{n}" does not match the file name')
    label = attrs.get('label', n)
    cx, cy, r = [float(v) for v in attrs.get('sun', '205,120,90').split(',')]
    dm = re.search(r'<defs>(.*?)</defs>', body, re.S)
    fdefs = dm.group(1) if dm else ''
    shapes = body[:dm.start()] + body[dm.end():] if dm else body
    for i in re.findall(r'id="([^"]+)"', body):
        if not i.startswith(n + '-'):
            raise SystemExit(f'{path.name}: id "{i}" must start with "{n}-"')
    if re.search(r'<(image|script|foreignObject)\b', body) or 'http' in body.replace('http://www.w3.org', ''):
        raise SystemExit(f'{path.name}: images, scripts and links are not allowed')
    ground = GROUND if attrs.get('ground', 'rule') == 'rule' else ''
    ink = f'<g id="{n}-ink">{ground}{shapes.strip()}</g>'
    glow = f'<g id="{n}-glow"><circle cx="{cx:g}" cy="{cy:g}" r="{r:g}" fill="url(#{n}-sun)"/><use href="#{n}-ink" filter="url(#kblack)"/></g>'
    defs = fdefs.strip() + '\n' + sun_grad(n, cx, cy, r) + '\n' + ink + '\n' + glow
    return n, assemble(n, label, defs, f'{n}-ink', f'{n}-glow')


# The three portraits drawn first keep their own drawings; they get the shared construction around them.
LEGACY = {
    'heron': dict(label='heron, drawn as a heron mid-stride against a low sun', prefix=('h-',), ink='t-heron', glow='a-heron'),
    'cedar': dict(label='cedar, drawn as a cedar tree under a crescent moon', prefix=('c-',), ink='t-cedar', glow=None, vb='0 30 400 268'),
    'flint': dict(label='flint, drawn as a split flint stone', prefix=('f-',), ink='t-flint', glow=None),
}


def legacy(n, spec, orig_defs):
    def grab(i):
        m = re.search(r'<(\w+) id="%s"' % re.escape(i), orig_defs)
        tag = m.group(1)
        # find the matching close tag, counting nesting of the same tag
        pos, depth = m.start(), 0
        for t in re.finditer(r'<(/?)%s\b[^>]*?(/?)>' % tag, orig_defs[pos:]):
            if t.group(2):
                if depth == 0:
                    return orig_defs[pos:pos + t.end()]
                continue
            depth += -1 if t.group(1) else 1
            if depth == 0:
                return orig_defs[pos:pos + t.end()]
    ids = [i for i in re.findall(r'<\w+ id="([^"]+)"', orig_defs) if i.startswith(spec['prefix'])]
    parts = [grab(i) for i in ids] + [grab(spec['ink'])]
    if spec['glow']:
        parts.append(grab(spec['glow']))
        glow_id = spec['glow']
    else:
        glow_id = f'{n}-glow'
        parts.append(sun_grad(n, 205, 120, 90))
        parts.append(f'<g id="{glow_id}"><circle cx="205" cy="120" r="90" fill="url(#{n}-sun)"/><use href="#{spec["ink"]}" filter="url(#kblack)"/></g>')
    return assemble(n, spec['label'], '\n'.join(parts), spec['ink'], glow_id, spec.get('vb', '0 32 400 268'))


def main(names):
    built = []
    orig = (KIT / 'legacy-defs.txt')
    for n, spec in LEGACY.items():
        if names and n not in names:
            continue
        if orig.exists():
            (OUT / f'{n}.svg').write_text(legacy(n, spec, orig.read_text()))
            built.append(n)
    for p in sorted((KIT / 'src').glob('*.svg')):
        if names and p.stem not in names:
            continue
        n, svg = build_fragment(p)
        (OUT / f'{n}.svg').write_text(svg)
        built.append(n)
    print('built', len(built), ' '.join(built))


if __name__ == '__main__':
    main(set(sys.argv[1:]))
