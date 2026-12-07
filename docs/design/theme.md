# Aria colour themes

All colours live in `aria_project/static/css/aria.css` as CSS custom properties. There are two
themes with the **same token names**:

| Theme | Selector | Source |
|---|---|---|
| Dark ("deep ocean") | `:root[data-theme="dark"]` | Figma variables (file `bOglhOtSK3Rmv9rFTJmg8n`). The Figma design. |
| Light | `:root, :root[data-theme="light"]` | Designed for this app: pale-water surfaces, deep-ocean navy text, sea-teal brand, coral accent. |

Rules for every screen:
- Use `var(--color-…)` tokens only. No hex, `rgb()` or named colours in templates or page CSS
  (`core/test_theme.py` fails the build if one appears outside the two token blocks).
- Status is never shown by colour alone. Badges and alerts always carry a text label and an icon,
  and also a border or left rule in `--color-<status>-border`.
- Text on a brand fill uses `--color-text-on-brand`, text on the accent uses `--color-text-on-accent`,
  text on a danger fill uses `--color-text-on-error`. `--color-text-inverse` is only for
  `--color-bg-inverse` panels (footer, hero panel, dark table header).
- Form controls, chips and other UI boundaries use `--color-border-control` (3:1).
  `--color-border-default` is for decorative dividers and card edges only.
- Hover/selected washes for brand-coloured controls use `--color-brand-subtle`;
  `--color-info-bg` is for info status only.

## Theme switching

- `localStorage['aria-theme']` is `auto`, `light` or `dark`. Missing or invalid means `auto`.
  `auto` follows `prefers-color-scheme` and updates live when the OS setting changes.
  First-time visitors get `auto`.
- An inline script in `<head>` (`templates/base.html`) resolves the theme before the stylesheets load,
  so there is no flash. It sets `data-theme` and `data-bs-theme` (Bootstrap's own dark mode stays in sync,
  for example the select arrow and close button), `data-theme-pref`, `color-scheme`,
  and `<meta name="theme-color">`. Its `THEME_COLORS` must match `--color-bg-page` (tested).
- `static/js/theme.js` wires the top-nav menu: a 44px button (`aria-label="Colour theme: <choice>"`)
  opens Auto / Light / Dark items with `aria-pressed`. Choosing one saves it, applies it, returns focus
  to the button and announces "Colour theme set to …" in a polite live region. Other open tabs
  follow through the `storage` event.
- If storage is blocked, the choice lasts for the page (kept in memory) and Auto still follows the OS.
- Without JavaScript the light theme is used.

## Type scale

The Figma body sizes are raised by 2px. Headings keep the Figma sizes.

| Token | Size | Use |
|---|---|---|
| `--text-h1` / `--text-h2` / `--text-h3` | 32 / 24 / 20px | headings (40 / 32 / 28 line height) |
| `--text-body` | 18px (Figma 16) | body, inputs, buttons |
| `--text-body-sm` | 16px (Figma 14) | secondary text, badges, table cells |
| `--text-label` | 16px (Figma 14) | form labels |
| `--text-nav` | 17px (Figma 15) | top-nav links, small buttons |
| `--text-caption` | 14px (Figma 12) | counts, tiny captions |

Checked in Chrome at 390px and 1440px: no page scrolls sideways.

## Tokens

| Token | Light | Dark |
|---|---|---|
| `--color-bg-page` | `#eef4f6` | `#07111a` |
| `--color-bg-surface` | `#ffffff` | `#0d1a26` |
| `--color-bg-subtle` | `#dfeaef` | `#152638` |
| `--color-bg-inverse` | `#07111a` | `#030a10` |
| `--color-bg-inverse-raised` | `#0d1a26` | `#0a1824` |
| `--color-text-primary` | `#0b1f33` | `#e8eef3` |
| `--color-text-secondary` | `#475b6d` | `#93a4b4` |
| `--color-text-inverse` | `#eef3f7` | `#eef3f7` |
| `--color-text-on-inverse-muted` | `#8c9dad` | `#8c9dad` |
| `--color-text-on-brand` | `#ffffff` | `#041019` |
| `--color-text-on-accent` | `#0b1f33` | `#041019` |
| `--color-brand-primary` | `#0a6b7f` | `#5cc6ee` |
| `--color-brand-primary-hover` | `#08566a` | `#8ad6f3` |
| `--color-brand-subtle` | `#ddeff2` | `#10324a` |
| `--color-brand-accent` | `#ec5f38` | `#ff7a59` |
| `--color-brand-accent-hover` | `#f37650` | `#ff9677` |
| `--color-border-default` | `#cfdce3` | `#1d3042` |
| `--color-border-strong` | `#5e7487` | `#3a5267` |
| `--color-border-control` | `#5e7487` | `#5d7891` |
| `--color-focus-ring` | `#0a6b7f` | `#5cc6ee` |
| `--color-success` | `#0a6b1d` | `#5ee8b0` |
| `--color-success-bg` | `#e6f4e8` | `#0e2c24` |
| `--color-success-border` | `#3f8f4f` | `#2f8a6a` |
| `--color-warning` | `#5b3106` | `#eec651` |
| `--color-warning-bg` | `#fbefd6` | `#2c2410` |
| `--color-warning-border` | `#a8781e` | `#8f7426` |
| `--color-error` | `#b8325e` | `#df7e86` |
| `--color-error-bg` | `#fbe9ee` | `#33161c` |
| `--color-error-border` | `#d0607c` | `#b5566a` |
| `--color-error-hover` | `#8e2443` | `#e99aa0` |
| `--color-text-on-error` | `#ffffff` | `#041019` |
| `--color-info` | `#203876` | `#79a1fc` |
| `--color-info-bg` | `#e5ebf7` | `#121f3d` |
| `--color-info-border` | `#5a74b0` | `#5873bd` |
| `--color-chart-1` | `#1f6fd1` | `#3d8fe6` |
| `--color-chart-2` | `#c4570f` | `#e2793a` |
| `--color-chart-3` | `#00876b` | `#16a884` |
| `--color-chart-4` | `#9a6b00` | `#c4961c` |
| `--color-chart-5` | `#c2407e` | `#dc6098` |
| `--color-chart-6` | `#6a4ce2` | `#9580ee` |
| `--color-chart-grid` | `#cfdce3` | `#1d3042` |
| `--color-chart-axis` | `#5e7487` | `#5d7891` |

## Contrast (WCAG 2.2 AA)

Text needs 4.5:1. UI boundaries, focus rings and chart marks need 3:1. Every row below is asserted by
`core/test_theme.py` from the values in `aria.css`, so changing a token that breaks a pair fails the tests.

| Foreground | Background | Needs | Light | Dark |
|---|---|---|---|---|
| `text-primary` | `bg-page` | 4.5:1 | 15.03 | 16.26 |
| `text-primary` | `bg-surface` | 4.5:1 | 16.69 | 15.05 |
| `text-primary` | `bg-subtle` | 4.5:1 | 13.63 | 13.14 |
| `text-secondary` | `bg-page` | 4.5:1 | 6.33 | 7.44 |
| `text-secondary` | `bg-surface` | 4.5:1 | 7.03 | 6.88 |
| `text-secondary` | `bg-subtle` | 4.5:1 | 5.75 | 6.01 |
| `brand-primary` | `bg-page` | 4.5:1 | 5.52 | 9.75 |
| `brand-primary` | `bg-surface` | 4.5:1 | 6.14 | 9.03 |
| `brand-primary` | `bg-subtle` | 4.5:1 | 5.01 | 7.88 |
| `brand-primary` | `brand-subtle` | 4.5:1 | 5.17 | 6.83 |
| `text-on-brand` | `brand-primary` | 4.5:1 | 6.14 | 9.85 |
| `text-on-brand` | `brand-primary-hover` | 4.5:1 | 8.24 | 11.88 |
| `text-on-accent` | `brand-accent` | 4.5:1 | 4.98 | 7.48 |
| `text-on-accent` | `brand-accent-hover` | 4.5:1 | 5.98 | 9.04 |
| `text-on-error` | `error` | 4.5:1 | 5.74 | 6.83 |
| `text-on-error` | `error-hover` | 4.5:1 | 8.46 | 8.78 |
| `text-inverse` | `bg-inverse` | 4.5:1 | 17.03 | 17.82 |
| `text-on-inverse-muted` | `bg-inverse` | 4.5:1 | 6.83 | 7.15 |
| `text-primary` | `info-bg` | 4.5:1 | 13.96 | 13.93 |
| `success` | `success-bg` | 4.5:1 | 5.89 | 9.72 |
| `success` | `bg-surface` | 4.5:1 | 6.70 | 11.44 |
| `success` | `bg-page` | 4.5:1 | 6.03 | 12.36 |
| `success-border` | `success-bg` | 3:1 | 3.52 | 3.53 |
| `warning` | `warning-bg` | 4.5:1 | 9.76 | 9.39 |
| `warning` | `bg-surface` | 4.5:1 | 11.13 | 10.76 |
| `warning` | `bg-page` | 4.5:1 | 10.02 | 11.62 |
| `warning-border` | `warning-bg` | 3:1 | 3.43 | 3.43 |
| `error` | `error-bg` | 4.5:1 | 4.92 | 5.87 |
| `error` | `bg-surface` | 4.5:1 | 5.74 | 6.26 |
| `error` | `bg-page` | 4.5:1 | 5.17 | 6.76 |
| `error-border` | `error-bg` | 3:1 | 3.19 | 3.54 |
| `info` | `info-bg` | 4.5:1 | 9.30 | 6.45 |
| `info` | `bg-surface` | 4.5:1 | 11.12 | 6.97 |
| `info` | `bg-page` | 4.5:1 | 10.01 | 7.53 |
| `info-border` | `info-bg` | 3:1 | 3.85 | 3.57 |
| `border-control` | `bg-page` | 3:1 | 4.37 | 4.13 |
| `border-control` | `bg-surface` | 3:1 | 4.86 | 3.82 |
| `border-control` | `bg-subtle` | 3:1 | 3.97 | 3.34 |
| `focus-ring` | `bg-page` | 3:1 | 5.52 | 9.75 |
| `focus-ring` | `bg-surface` | 3:1 | 6.14 | 9.03 |
| `focus-ring` | `bg-subtle` | 3:1 | 5.01 | 7.88 |
| `chart-1` | `bg-surface` | 3:1 | 4.94 | 5.26 |
| `chart-1` | `bg-page` | 3:1 | 4.45 | 5.68 |
| `chart-2` | `bg-surface` | 3:1 | 4.45 | 5.89 |
| `chart-2` | `bg-page` | 3:1 | 4.01 | 6.37 |
| `chart-3` | `bg-surface` | 3:1 | 4.49 | 5.84 |
| `chart-3` | `bg-page` | 3:1 | 4.04 | 6.31 |
| `chart-4` | `bg-surface` | 3:1 | 4.69 | 6.48 |
| `chart-4` | `bg-page` | 3:1 | 4.22 | 7.00 |
| `chart-5` | `bg-surface` | 3:1 | 4.85 | 5.17 |
| `chart-5` | `bg-page` | 3:1 | 4.37 | 5.59 |
| `chart-6` | `bg-surface` | 3:1 | 5.61 | 5.53 |
| `chart-6` | `bg-page` | 3:1 | 5.05 | 5.98 |

Notes:
- The Figma `border/strong` (`#3a5267`) is only 2.17:1 on the dark surface, so dark controls use
  `--color-border-control` `#5d7891` instead. `border-strong` and `border-default` stay as the Figma values
  for decorative lines.
- The light accent `#ec5f38` was chosen so that the navy label reaches 4.5:1 and the fill still reaches
  3:1 on white (3.35:1). A white label on coral fails, so the accent button uses a dark label in both themes.
- Inverse panels (hero, footer, dark table header) override `--color-focus-ring` to `--color-text-inverse`,
  so the focus ring stays visible on them in the light theme.

## Colour-blind check

Simulated with Machado, Oliveira & Fernandes (2009) at severity 1.0 for protanopia, deuteranopia and
tritanopia. Distances are OKLab ΔE ×100. 8 or more is the target; 15 or more is the floor for normal vision.

**Status foregrounds** (success / warning / error / info), every pair compared:

| Theme | Colours | Worst protan | Worst deutan | Worst tritan | Worst normal |
|---|---|---|---|---|---|
| Light | `#0a6b1d` `#5b3106` `#b8325e` `#203876` | 11.7 | 9.0 | 10.9 | 18.5 |
| Dark | `#5ee8b0` `#eec651` `#df7e86` `#79a1fc` | 10.9 | 11.0 | 13.9 | 17.0 |

How the statuses stay apart:
- **Hue and lightness.** Red and green are the pair most often confused, so they also differ in
  lightness and hue family. In light mode the warning text is a dark brown and success is a mid green.
  Error is pushed toward raspberry, which keeps a blue component under deuteranopia. Info is a navy blue.
  In dark mode success is a light mint and error a mid rose.
- **Tinted backgrounds** differ in hue and lightness, for example pale amber against pale rose.
- **Shape and words.** Each status has its own icon (check, info, loader, triangle) and a text label.
  Alerts also have a 4px left rule, and badges a 1px border.

**Chart series** (`--color-chart-1` … `-6`), assign in this order and never cycle:

| Theme | Series | Worst adjacent CVD | Worst adjacent normal | vs surface |
|---|---|---|---|---|
| Light | `#1f6fd1` `#c4570f` `#00876b` `#9a6b00` `#c2407e` `#6a4ce2` | 9.9 (protan) / 9.7 (tritan) | 16.4 | all ≥ 4.0:1 |
| Dark | `#3d8fe6` `#e2793a` `#16a884` `#c4961c` `#dc6098` `#9580ee` | 9.8 (protan) / 9.8 (tritan) | 17.3 | all ≥ 5.1:1 |

Validated with the dataviz skill's `validate_palette.js` against the surface and page colours of
each theme. The checks were lightness band, chroma floor, CVD separation, normal-vision floor and
contrast, and all passed.

Limits on the chart series:
- For forms where every series can sit next to every other (scatter, small multiples), only the first
  three series are distinct enough: all pairs pass in both themes. Past three, fold the extras into
  "Other" or split the chart.
- Series 4 (ochre) and series 2 (orange) are close in hue, so give charts with four or more series direct
  labels and a table view. The analytics page already has the table view (`analytics:data`).
- Status colours are reserved and are never used as chart series.
