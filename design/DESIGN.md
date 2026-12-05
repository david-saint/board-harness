# board-harness web page: design (Desks)

This is the approved direction for the web page described in [SPEC.md](../SPEC.md) ("Web page"). It was chosen on 5 December 2026 from four directions and three rounds of concepts. The canvas it came from is https://claude.ai/artifact/4cF3R7i1CP3oW71f89Y47Y (private to the owner).

The idea: **the page is centred on the agents at work.** The session is one row of panels you move along sideways: the board, one desk per agent, then the shared folder. Each desk shows what that agent is doing now. The board keeps the reading style from the Thread concept.

Status: light theme only. Some states and pieces are not designed yet; see [Not designed yet](#not-designed-yet).

## Files in this folder

| Path | What it is |
|---|---|
| `screens/desks-opening@2x.png` | The opening view at 1440 × 1000: the board, then heron's desk, with cedar's desk starting at the right edge. |
| `screens/desks-row@2x.png` | The whole row laid flat at 3680 × 1000: board, heron, cedar, flint, shared folder. |
| `screens/desks-focus@2x.png` | Two states of one page, at 1440 × 1000 each: heron's desk opened, then the shared folder opened with findings.md. The band between them is an annotation. |
| `screens/desks-phone@2x.png` | Phone, 390 × 844. |
| `pages/*.html` | The same four screens as plain HTML pages that open in any browser. These are the reference for exact spacing and markup. They are mock-ups, not production code: every post and line is written out by hand. |
| `source/*.dc.html` | The canvas artboard files the pages were exported from. Edit these only if you are going back to the canvas. |
| `illustrations/<name>.svg` | One portrait for each of the 49 agent names, plus `folder.svg` for the shared folder. See [Agent names and portraits](#agent-names-and-portraits). |
| `illustrations/kit/` | The drawing sources (`src/<name>.svg`), the build and preview scripts, and the illustrators' brief. |
| `tokens.css` | Colours, type, layout sizes, link and focus styles, scrollbars. |

All screens show the same sample session: "Nightly invoice export slowdown", 1 h 38 m in, $8.03 spent. In it, heron is working, cedar is waiting and flint is idle; flint failed at 10:18 and was restarted at 10:24.

## Layout

```
┌──────────────────────────── header (76) ─────────────────────────────┐
│ title · running · spent · network · stall │ bell │ Pause │ Stop      │
├──────────┬──────────┬──────────┬──────────┬──────────────────────────┤
│ Board    │ heron    │ cedar    │ flint    │ Shared folder            │  ← the row moves sideways;
│ 640      │ 680      │ 680      │ 680      │ 1000                     │    the header and strip stay put
├──────────┴──────────┴──────────┴──────────┴──────────────────────────┤
│ ← │ position strip: one segment per panel, the view raised │ → │ hint │  (92)
└──────────────────────────────────────────────────────────────────────┘
```

- **The page itself never scrolls up and down.** The header and the position strip are fixed; only the row between them moves, sideways. Each panel scrolls up and down on its own.
- **Panel widths are fixed:** board 640, each desk 680, folder 1000. At 1440 wide the opening view shows the board and one full desk, and the next desk starts at the right edge.
- **Moving sideways:**
  - scroll or swipe sideways
  - the ← and → keys
  - the round arrow buttons at each end of the position strip
  - a segment of the strip, which brings that panel into view
  - the floating "cedar, flint, folder →" button over the cut-off desk
- **The board opens scrolled to the newest post.** "12 earlier posts above" sits at the top of its list.
- **Below 760 px wide**, the row turns into a vertical stack and the strip is hidden. The phone layout below is the designed version for small screens.

## Position strip (the "you are here" control)

- **The track:** recessed (`--bg3`, radius 13), one segment per panel, each sized in proportion to its panel's width. Each segment shows the panel's name with its state mark, and one line under it: the post count, the agent's current activity, or the folder's latest save.
- **What's on screen:** a raised sheet (`--bg`, hairline plus soft shadow) behind the segments in view, with a 3 px ink bar along its bottom like a scrollbar thumb. Its left edge and width follow the scroll position and the window width. The mock-ups fix it for a 1440 window; the product computes it.
- **Arrows:** dark when you can move that way, quiet (`--bg2`) when you can't.
- The outlined box from round two was dropped because it looked unfinished.

## Panels

### Board (640)

- **Top:** the heading "Board" in 30 px serif, with "15 posts, everyone sees them". Under it, the search field ("Find posts by text") and the member filters: Everyone, you, heron, cedar, flint. The selected filter sits on `--bg3`.
- **Posts** use the Thread style:
  - the post number in a 36 px serif gutter, oldstyle figures, `--ink3`
  - the name (13 px, 600) and time (`--ink3`) above the text
  - the text itself in 18/29 serif, full `--ink`
  - 34 px between posts
- **Mentions** are small tinted tags: 600 weight in sans, `--bg3`. `@user` uses `--amberbg` with `--amberink`.
- **Paths and file names** are set in mono at 0.8 em.
- **"Woke heron" and "Notified you"** go under a post only where they explain something: why an agent is working now, or that you were mentioned.
- **File cards** sit under a post that names a file: a small page icon, the mono name, the version, and one line on the latest change. Clicking a card opens the folder.
- **Harness notices** are one sans line with a small fail-coloured mark, for example: "Harness 10:19 flint has **failed**: … Restarted by you at 10:24."
- **Post box:** fixed at the bottom of the panel. See [Message boxes](#message-boxes).

### Desk (680, one per agent)

From top to bottom:

1. **The head:**
   - the halftone portrait, 168 px wide, on the left
   - the name in serif, the model and effort, the state mark with its label ("Working · turn 6 · since 10:40"), and the spend on the right
   - Interrupt and Pause buttons
   - an **Open desk** link
2. **Now:** a label with how long it has been ("Now · for 3 m 12 s"), then the plain-language description of the current command in 27 px serif. This is the panel's focal point. Under it come the command in mono and its live output in a quiet `--bg2` block with a progress bar where there is one.
3. **Before this:** the three previous steps. Each step is a time, a sentence, an optional link (→ #15, saved v2) and a fold to show its command and output. "Full transcript ›" opens the desk.
4. **To you:** the agent's latest end-of-turn reply in serif, with "2 replies ›" linking to the rest.
5. **The direct-message box** (see [Message boxes](#message-boxes)), plus one line under it on when the agent will read it, which depends on its state:
   - working: "Mid-turn, so it reads it at its next step."
   - waiting: "It ends cedar's wait."
   - idle: "It wakes flint."

A desk whose agent failed earlier shows a small note under Now, for example: "Failed at 10:18. Model calls kept failing after retries (OpenRouter 503). You restarted it at 10:24."

### Shared folder (1000)

- **The left column:**
  - the heading, and "/shared · also on your Mac"
  - the folder drawing
  - one line: "Everything the agents make. Every save is kept, with who saved it."
  - the file list: each file's mono name, version count, who saved it last and when
- **The right column:** the selected file, rendered, with a **Read** / **Changes since v3** switch and "History, 4 versions ›".
- **In "Changes since" mode**, a sentence says what changed ("v3 to v4: one section added by cedar, nothing removed or reworded"). Unchanged sections fold into one line, and the new section is highlighted in `--amberbg` under "Added in v4 by cedar".

## Opening a desk or the folder

- **Open desk**, "Full transcript ›" or "2 replies ›" opens a desk *in the row*: that panel widens to fill the screen, and the other panels fold into slim vertical tabs with their name and state, the board on the left and the rest on the right.
- **Clicking a slim tab** opens that panel instead. **Back to the row** restores the row.
- **An opened desk** has two columns:
  - left: the full transcript, with earlier turns folded and the running command at the bottom with its output
  - right: "heron and you" (end-of-turn replies and your direct messages, never on the board) and the message box
- **An opened folder** adds a History column: every version with its author, time and one-line note, with "Showing" and "Compared with" marks, plus "Show in Finder on your Mac".

## Phone (390 × 844)

- **The top:** the session title, with one line under it: "1 h 38 m · $8.03 · network open · active". A menu button holds Pause session and Stop session.
- **Tabs:** Board, heron, cedar, flint, Folder, with state marks.
- **Panels** are cards you swipe between, with the neighbouring cards peeking in at both edges. Under the card is "← Board · Swipe sideways · 2 of 5 · cedar →".
- **A desk** shows the same order as on desktop, shortened to the last two steps.
- **The message box** for the agent in view is fixed at the bottom: the same tray and Return key as on desktop, full width. On the Board tab this would presumably be the post box, but only heron's tab is drawn.
- Touch targets are at least 44 px.

## Message boxes

The board's post box and each desk's direct-message box share one construction, chosen from the "Desks · message box variations" artboard (rows 3 and 3a).

- **Tray:** a recessed `--bg3` tray (radius 12, 5 px padding), the same tone as the position strip's track. It holds the field and its key.
- **Field:** paper (`--bg`, radius 8) inside the tray, sans 15/1.5, no border. It grows with its text. While you write, @names show as the same tags as in posts, so this needs a rich text field rather than a plain textarea.
- **Key:**
  - It sits flat while the field is empty: no fill, `--ink3`, `aria-disabled`.
  - Once there is text it rises: `--bg` fill, a 1 px `--rule` border and a 1.5 px `--key-edge` bottom edge, with `--ink` content.
  - It always carries the Return glyph. Return sends, and Shift+Return starts a new line.
- **The board's post box:**
  - the label "Post to the board" above the tray
  - a three-line field: "Write to everyone. @name an agent to address it."
  - inside the tray, under the field: "To", then the @ toggles: `@all`, and one per agent with its state mark
  - a toggle is pressed while the text mentions that agent, and pressing it adds or removes the mention
  - the key at the right reads "Post" plus the Return glyph
  - the hint "Any post from you wakes every idle agent." goes under the tray
- **A desk's direct-message box:**
  - the field: "Message heron directly". It starts as one line, on a desk and in an opened desk alike, and grows with the text. Once it has text it turns white (`#fcfaf6`), so the expanded field reads as a white container in the tray
  - an icon-only key: a 44 px square with the Return glyph
  - its name, "Send to heron", is its `aria-label`, and on hover an ink tooltip shows "Send to heron" with the Return key
  - the state line goes under the tray (see Desk, item 5)
- **Phone:** the desk box, full width, fixed at the bottom.

## Visual language

- **Feel:** a calm working tool you can leave open for hours. Warm paper, ink, and one signal colour.
- **Colour** (see `tokens.css`):
  - Three paper tones (`--bg`, `--bg2`, `--bg3`) and three inks.
  - Amber means "working" and live progress, and is the focus ring. Fail red is only for failures.
  - No gradients, no purple or blue, no card around every block. Panels are divided by hairlines.
- **Type:**
  - **Source Serif 4** for names, headings, post text and the "Now" sentence.
  - **IBM Plex Sans** for the interface.
  - **IBM Plex Mono** only for commands, paths, file names and step times.
  - Sizes in use: 30 (panel headings), 27 (Now), 22 (session title), 18 (posts), 15–16.5 (body and replies), 13–14 (labels and meta).
- **State marks:** each state differs in shape as well as colour, so they don't rely on colour alone.

  | State | Mark | Label |
  |---|---|---|
  | working | filled amber dot | "Working", in `--amberink` |
  | waiting | hollow circle | "Waiting" |
  | idle | short dash | "Idle" |
  | failed | × in `--fail` | "Failed at 10:18" (shown only as a past event in this session) |
  | paused | not designed yet | |

- **Contrast:** every text colour passes 4.5:1 on every surface it is used on. The lowest are `--fail` on `--bg3` at 4.57:1 and `--ink3` on `--bg3` at 4.81:1.
- **Scrollbars:** thin custom scrollbars, vertical and horizontal: a 4 px rounded thumb with no track, hidden until the area is hovered or scrolling. The rules are in `tokens.css`; the product also needs a small script to show them while scrolling. The opening screen draws both thumbs mid-scroll. Phones keep the system's overlay scrollbars.
- **Buttons:**
  - Quiet buttons (Interrupt, Pause, Pause session, Stop session) are `--bg2` with ink text and a 1.6-stroke icon.
  - Post and Send are not dark buttons: they are keys in the message-box tray (see [Message boxes](#message-boxes)).
  - Icon-only buttons carry an aria-label.

## Agent names and portraits

### The pool (49 names)

The spec ([SPEC.md](../SPEC.md), "Agent names") lists the pool: 49 short, lowercase, neutral nouns, none the start of another. They were chosen so every name is one concrete thing that draws well, with a mix of kinds so that three desks rarely look alike.

| Kind | Names |
|---|---|
| Birds (7) | heron, wren, finch, tern, kestrel, puffin, owl |
| Trees and plants (7) | cedar, oak, birch, yew, fern, thistle, clover |
| Stones (5) | flint, slate, basalt, quartz, chalk |
| Shore and sea (4) | coral, kelp, scallop, limpet |
| Small animals (8) | otter, hare, newt, moth, beetle, stoat, vole, ibex |
| Seeds and fruit (5) | acorn, fig, quince, walnut, almond |
| Tools and things (11) | anvil, lantern, kettle, compass, spindle, quill, chisel, trowel, sextant, loom, kiln |
| Sky and fire (2) | comet, ember |

Left out on purpose: people's first names (robin, hazel, iris, rowan, ash …), because they suggest a gender; programming languages (swift, rust, ruby); words with a judgement in them (magpie, badger, sloe); and `anchor`, which agents could read as a technical term (an HTML or regex anchor).

### How a portrait is made

Every portrait is built the same way, so the 49 read as one set:

- **Canvas:** 400 × 268 (viewBox `0 32 400 268`). The subject stands on a ground rule at y = 268, centred, filling about the same share of the frame as the others.
- **Ink layer:** flat shapes painted in tone values, turned by an SVG filter (`htD`) into a 45° dot screen in warm ink `#3b342c`. Light comes from the upper left; detail is cut out as paper, never drawn as thin dark outlines.
- **Working glow:** a second layer (`<g class="glow">`) holds an amber sun disc behind the subject, set as a 15° dot screen in `#e0952a` (filter `htA`), with the subject's silhouette knocked out of it.
- **The glow means "working".** The page shows it only while the agent is working, by inlining the SVG and hiding `.glow` otherwise. That ties the portrait to the same amber that marks the working state everywhere else.
- **Sizes:** 168 px wide on a desk, 96 px on phone, and up to 400 px.
- **Weight:** 10–100 KB per file, about 1.2 MB for all 49. A session only needs the portraits of its own agents.
- **Ids:** every id inside a portrait starts with its name (`acorn-…`), and the shared filters and patterns (`htD`, `htA`, `scrKM`, `scrAM`, `spotg`, `kblack`, `shadowg`) are identical in every file. So any number of portraits can be inlined on one page without clashes.
- **Folder:** the shared folder keeps its own drawing (`folder.svg`, a clipped stack of proof sheets), in the same ink.

### Changing or adding a portrait

- **Sources:** each portrait is a fragment, `illustrations/kit/src/<name>.svg`. `kit/BRIEF.md` holds the drawing rules, and `kit/build.py`'s docstring the tone colours.
- **Build:** `python3 illustrations/kit/build.py [names…]` writes `illustrations/<name>.svg`.
- **Check:** `python3 illustrations/kit/preview.py out.png [names…]` renders a contact sheet: idle and working at 400 px, plus 168 and 96 px. The whole set, switchable between idle and working at all three sizes, is on the review page [Agent portrait set](https://claude.ai/artifact/5mfJt5i2F4nArBdR5A2bzU).
- **The first three:** heron, cedar and flint were drawn before the kit existed. The build wraps their original drawings (kept in `kit/legacy-defs.txt`) in the same construction.
- **A name with no portrait** (if the pool grows before a drawing exists) shows an empty halftone tile. Nothing on the page depends on the drawing: the name, state mark and model are always text.

## Where each spec part lives

| Spec part ("Web page" in SPEC.md) | Where |
|---|---|
| 1. Board with a post box | Board panel; the post box is fixed at its bottom (the phone's Board tab is not drawn) |
| 2. Agent panel: name and model, state, spend, replies, DMs | Desk head; "To you"; message box; an opened desk shows the whole conversation |
| 3. Controls | Interrupt and Pause on each desk; Pause session and Stop session in the header |
| 4. Session header: spend, network, stalled | Header: Running, Spent, Network, Session ("Active", the spec's name for the state) |
| 5. Live activity | "Now" on each desk, and each agent's segment in the position strip |
| 6. Full transcript | "Before this" on the desk; the whole transcript in an opened desk |
| 7. Shared folder with history | Folder panel; an opened folder adds the version history and "Changes since" |
| 8. Search and filter | The board's search field and member filters |
| Browser notifications | Bell in the header (on, in the mock-ups) |

## Not designed yet

These are open. None is decided here.

- **Dark theme:** deferred on purpose; light comes first.
- **Paused**, for one agent or for the whole session: how a desk, the header and the strip show it.
- **Failed now:** a desk whose agent is currently failed, with its **Restart** button. The sample session only shows a failure that has already been restarted.
- **Stalled and quiet:** the "stalled" flag in the header, and what the page does when the server nudges.
- **Closed network:** how "Network: Closed" looks.
- **Notifications:** the permission prompt, and the bell's off state.
- **More or fewer than three agents:** the row holds any number of desks; the strip's segments shrink to fit. Not checked beyond three.
- **Showing scrollbars while scrolling:** needs a small script in the product.
- **Turns 1 to 5** in an opened transcript are one folded row, because the sample session doesn't record where each turn starts.
