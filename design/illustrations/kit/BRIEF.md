# Drawing agent portraits: brief for each illustrator

board-harness gives each AI agent a random name from a pool of 49 (heron, cedar, flint, acorn, wren, anvil …). The web page shows each agent's portrait on its "desk", 168 px wide on desktop and 96 px on phone, beside its name. You are drawing some of these portraits. They must look like **one set by one illustrator**: same construction, same light, same scale, same level of finish. The owner judges visual quality first. A stiff, clip-art or uneven drawing counts as unfinished.

## Look at these first
- `/private/tmp/claude-501/s/654957879212/scratchpad/ill/legacy.png`: heron, cedar and flint, the approved originals and the quality bar. Each row shows the portrait idle at 400 px, working (amber sun) at 400 px, working at 168 px, and idle at 96 px.
- `/private/tmp/claude-501/s/654957879212/scratchpad/ill/acorn.png`: acorn, a simpler worked example of the fragment format. It is a floor, not a target: aim for heron and flint.
- Source: `kit/src/acorn.svg` (the fragment format) and `kit/build.py` (how fragments become portraits; its docstring explains the tone colours).
- The page they live in: `/Volumes/SAINT SSD/Development/clients/playground/board-harness/design/screens/desks-opening@2x.png`.

## How a portrait is built (do not change build.py)
You write only `kit/src/<name>.svg`, a `<fragment>`; `python3 kit/build.py <name>` turns it into `illustrations/<name>.svg`.
- **Canvas:** viewBox `0 32 400 268`. The build adds the ground rule at y=268 (x 30–370).
- **Ink layer:** you paint flat shapes in *tone colours*, and a filter turns them into a 45° halftone dot screen in warm ink.
  - Tone colour = `#00GGff` with GG = 255 × (1 − darkness). For example `#0000ff` is solid ink, `#0040ff` 75 %, `#0080ff` 50 %, `#00c0ff` 25 %, `#00e6ff` 10 %, and `#00ffff` is no ink.
  - Paper, the knock-out, is `#ffffff` (or `#000000`). Paint it on top of tone shapes to cut details out.
  - Gradients between tone colours give soft shading. Put them in the fragment's `<defs>`, with ids starting with `<name>-`.
  - `url(#shadowg)` is a shared soft radial fill for cast shadows on the ground.
- **Glow layer:** the build adds an amber sun disc behind the subject, with the subject's silhouette knocked out of it automatically. Set its centre and radius with `sun="cx,cy,r"` (r 80–95), so it sits behind the upper part of the subject and is partly covered by it, the way heron's sun sits behind its head and back. The page shows this glow only while the agent is working. Never use amber or any other colour in the ink layer.

## Rules for a cohesive set
- **Subject:** the thing the name means, drawn naturalistically, like a printed field guide or a halftone woodcut. No cartoon faces, no eyes on objects, no text, no frames.
- **Scale and placement:** one subject, standing on or resting at the ground line (y=268), its main mass inside x 80–340 and no higher than y≈55. It should fill the frame about as fully as flint or acorn: roughly 170–230 units tall, or 220–300 wide for low subjects. Centre it around x≈205.
  - Flying or sky things still relate to the ground. A tern can stand, an owl can sit on a short stump, a comet goes in the sky with the ground still drawn, and kelp stands up from the ground.
- **Light** comes from the upper left: lit faces lighter or knocked out, shadow sides dark, and a cast shadow ellipse (`url(#shadowg)`) where the subject meets the ground.
- **Tones:**
  - Use 3–5 tone steps plus gradients. Keep solid darks (`#0000ff`–`#0020ff`) for the deepest shadow and key features.
  - Mix solid darks with real paper. Large areas of flat mid-tone look mushy.
- **Detail** comes from paper knock-outs (white shapes and lines on dark), as in flint's ridges and the acorn's cup scales, and from changes of tone, not thin dark outlines.
  - The dot screen is 6 units apart, so any feature thinner than about 4 units breaks up.
  - Dark lines must be at least 3–4 units wide, and knock-out lines at least 3.
- **Props:** at most one or two small props, such as a few reeds, a grass tuft or a pebble. Keep them quiet and lighter in tone than the subject. Many subjects need none.
- **Silhouette:** must be recognisable at 96 px. Test it and simplify until it reads.
- **Build quality:** use many deliberate shapes (heron and flint have dozens). Use smooth curves; avoid lumpy hand-coordinates. Plan the drawing at full size, then refine.
- **Label:** each fragment gets `label="<name>, drawn as …"`, a short description for screen readers.

## Process (required)
1. Write `kit/src/<name>.svg` for each of your names.
2. Run `cd "/Volumes/SAINT SSD/Development/clients/playground/board-harness/design/illustrations/kit" && python3 build.py <names…> && python3 preview.py <out.png> <names…> heron flint`. Include heron and flint in each sheet so you always compare against the bar.
3. LOOK at the PNG with the Read tool. Judge it as a professional illustrator would: does it read at 96 px, is the scale right next to heron and flint, is the light consistent, is it as finished as flint? Redraw until it is genuinely good. Expect several rounds per subject.
4. Write sheets to `/private/tmp/claude-501/s/654957879212/scratchpad/ill/<your lane>/`.

## Boundaries
Write only your own `kit/src/<name>.svg` files. The build writes `illustrations/<name>.svg` for them. Do not edit `build.py`, `preview.py`, other illustrators' files, the originals (heron, cedar, flint, folder) or anything outside `design/illustrations/`. Do not publish anything.

Final report (short): your names; for each, one line on what you drew; the path of your final contact sheet; and any drawing you are still unhappy with.
