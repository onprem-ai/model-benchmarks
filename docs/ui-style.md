# UI style: frameless, dense, one number per fact

The style of the bench app's Throughput and Index pages, for every human UI we build. The reference
implementation is `app/src/bench_app/static/app.css` (sections "Throughput page" and "Index page") with the
markup in `app.js` (`showThroughput`, `showIndex`).

The human UI is the second client of a service (see `AGENTS.md`): it shows what the API returns, computes
nothing the API could, and every capability exists as an MCP tool first.

## Principles

1. **Frameless.** No cards, panels, rounded boxes or drop shadows around content. A page runs from edge to edge;
   its parts touch and are separated by one hairline (`1px solid var(--line)`).
2. **Dense.** Rows only as tall as their content. No vertical air that carries nothing; no line wrapping in
   names when one line fits.
3. **One large number per fact.** Each cell, tile or gauge leads with one large monospace figure. What
   qualifies it goes below in small type, one fact per line, and only when it says something (no
   "0 errors", no "finished" for the normal state).
4. **Exceptions are colored, the normal state is not.** Plain text for what went as expected; a color only for
   what needs a look.
5. **Actions take no room.** Buttons for a row or cell appear on hover, positioned over the content, and leave
   the layout unchanged. Destructive actions ask first.
6. **Live pages keep their state.** A page that redraws on a timer keeps scroll positions, open dialogs and
   inputs not applied yet.

## Tokens

```css
:root {
  --bg: #0e0e0e; --panel: #161616; --panel2: #1d1d1d; --line: #2b2b2b; --text: #e8e8e8; --muted: #8f8f8f;
  --accent: #5aa9ff; --good: #3ecf8e; --warn: #f5b74e; --bad: #ff6b6b; --run: #b38cff;
  --mono: "SF Mono", "Cascadia Code", "Fira Code", Consolas, monospace;
}
```

| Token | Use |
|---|---|
| `--bg` | the page and every compartment (frameless: no second surface color for content) |
| `--panel`, `--panel2` | inputs, buttons, dialogs, tooltips only |
| `--line` | hairlines between compartments and table rows |
| `--muted` | secondary lines, column heads, section titles |
| `--accent` | links, the primary action, focus |
| `--good` / `--warn` / `--bad` / `--run` | success / errors that need a look / failed or cancelled / running now |
| `#4a4f57` | the stronger rule between column groups |

## Typography

| Element | Style |
|---|---|
| Body | system sans (`-apple-system, "Segoe UI", Inter, sans-serif`), 14px / 1.45 |
| Page title (`h1`) | 20px, weight 650 |
| Section title | 13px, uppercase, letter-spacing .04em, `--muted`, padding 12px 24px |
| Large figure | `--mono`, weight 600 (18px in table cells; up to 120px as a page's hero figure), tabular numbers |
| Secondary line | 11px, line-height 1.35, `--muted` (or the exception's color), no wrapping |
| Column head | 12px, `--muted`; a sub-label (agent, unit) as a second smaller line |

## Layout

- **Compartments.** The page's container has no padding and no max width (`main:has(.ix-page)`); each direct
  child is a compartment with `border-bottom: 1px solid var(--line)` and 24px horizontal padding. The order:
  page head (title and one sentence on how to read the page), the main content, further sections with a
  section title, notes last.
- **Tables.** Cells 6px 8px, first and last column 24px from the page edge, a hairline under each row, none
  under the last. Row hover: a barely visible lightening.
- **Column groups.** Where a group of columns begins (a suite, a totals column), a clearly visible rule
  (`border-left: 2px solid #4a4f57`) and 14px of air; the group's label above, centered, in `--text`.
- **Frozen first column.** In a wide table the name column stays put and only the other columns scroll
  sideways: `position: sticky; left: 0`, a solid `--bg` background (also under the row hover), and an inset
  hairline on its right edge (`box-shadow: inset -1px 0 var(--line)`). The sideways scroll lives in the
  table's compartment (`overflow-x: auto`), never on the page.
- **Identifiers.** The name a human chose is shown; technical ids (served model name, run id) go into a
  tooltip or the detail page, not into a second line of every row.

## Status and counts

- A finished, complete result shows only its figure.
- A run not done shows one line with its state and progress (`running 17/60`, `cancelled 149/225`) in the
  state's color, plus a thin progress bar while it runs.
- Timeouts and errors are different things and never share a count: `12 timeouts` (`--muted`: the model's
  result, scored 0) and `2 errors` (`--warn`: something broke), each on its own line.
- An empty cell shows a muted dash.

## Charts

As on the Throughput page: no frame or background behind the plot, hairline axes, a crosshair with a
tooltip on hover, the current value as a large hero figure over the chart, the series' colors from the
tokens above.

## Checklist for a new page

- [ ] No `.panel`, card or box around content; compartments with hairlines between them
- [ ] One large figure per cell or tile; qualifiers below, one per line, only when they say something
- [ ] Colors only for exceptions; timeouts apart from errors
- [ ] Row and cell actions on hover, without changing the layout
- [ ] Wide tables: frozen name column, sideways scroll inside the table only
- [ ] Redraws keep scroll, dialogs and pending inputs
- [ ] Rendered and looked at in a narrow and a wide window before it ships
