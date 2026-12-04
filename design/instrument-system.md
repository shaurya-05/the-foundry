# The instrument system

The FOUND3RY UI is an instrument panel: it reports state, it does not decorate. This replaces the earlier
"Liquid Glass" language (blur, 22px radii, soft layered shadows), which read as a default. Canon: Omega leads
(legends, readouts, dial hierarchy), Porsche Design supports (function, no decoration), Rams gates last.
Palette is unchanged: graphite, h3ros signal orange, and the live blue.

Tokens live in `frontend/styles/globals.css` ("Instrument system"); the type roles are loaded in `frontend/app/layout.tsx`.

## Type: two superfamilies, three roles

| Role | Face | Token | Used for |
|---|---|---|---|
| Instrument lettering | Barlow Condensed 500/600/700 | `--font-label` | Headlines, legends, big numerals, buttons |
| Text | Barlow 400/500/600 | `--font-ui` | UI copy, brief lines, H3RO's answers |
| Data | IBM Plex Mono 400/500 | `--font-data` | Dates, counts, ids, source tags, receipts |

All three are SIL OFL, self-hosted from `frontend/app/fonts` via `next/font/local` (licences in `LICENSES.md`; the build never fetches from Google, which once failed CI). Barlow's lineage is road signage
and gauge lettering; Plex Mono's is the typewriter. Six families used to load; the mix, not any one face, was the
problem. **No italic face is loaded**, so nothing in the UI may be italic (a browser would fake the slant); emphasis is
weight. Do not add a family without removing one.

Scale: legends 11/16 uppercase +0.14em; readouts 12/16; text 15/24; item titles 17/24; headline 28/32. Line heights sit
on the 8-point grid.

## Surface: flat, ruled, small radii

- Panels are flat graphite with a 1px rule (`--rule`, `--rule-strong`). No blur, no gradient wash, no ambient shadow.
- Two radii only: `--r-panel` 4px, `--r-ctl` 2px. Round is reserved for the orb and status lamps.
- One ornament, because it marks an edge: **corner registration ticks** (`--tick-c`, signal orange) on the main panels
  (`.liquid-glass-strong`, `.bay-panel`). Drawn inside the border, because panels clip overflow.
- The bay is a sparse 1px dot grid on a 24px pitch.

## Parts

| Class | What it is |
|---|---|
| `.legend` | The small tracked uppercase label that names a region |
| `.readout` | A figure you compare down a column: Plex Mono, tabular |
| `.led` (`--alert`, `--live`) | A square lamp. Orange needs you, blue is live, grey is idle |
| `.rule` | A hairline |

## Colour discipline

Signal orange means *needs you* (and the corner ticks). Blue means *live / actionable*. Everything else is graphite and
grey. Do not introduce a green or amber; there is no "success colour" in this palette on purpose.

## Rules for new work

1. If it does not carry information or mark an edge, remove it.
2. Numbers go in `.readout`; categories go in `.legend`; both align in columns.
3. Sentences are sentence-case. Caps are for legends and tags only.
4. No italics, no shadows, no blur, no gradients, no third radius.
5. Check it at 1920x1080: the brief must fit one screen.

## Verified

Every route renders exactly three families (measured by computed style on `/`, `/login`, `/tasks`, `/projects`,
`/settings`, `/pricing`, `/download`). Dark and light themes both render. Typecheck, lint and the production build pass.
