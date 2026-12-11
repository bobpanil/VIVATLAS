# VIVATLAS — the design language

A cream, flat, single-font system with exactly one loud colour.

This document is the language itself: the rules, the reasoning, and the places
where the reasoning has a known cost. The CSS in `css/` is its implementation;
`reference/app.css` is the original production stylesheet the whole thing was
lifted from.

---

## 1. The five rules

Everything else follows from these. If you break one, break it deliberately.

**1. The canvas is cream, not white.**
`--canvas: #eeefe9`. Cards are white *on top of* it. The page is the darker
surface and the content sits on it lighter — that inversion is what produces a
sense of depth without a single shadow. A white page background collapses the
whole system flat.

**2. One yellow button per screen. At most.**
`--primary: #f7a501` is the only loud colour in the palette, and it is loud on
purpose: a single instance of it is unmistakably *the action on this screen*. A
second one destroys both. Everything else that is an action is
`.btn-secondary`. The only other places yellow is permitted are marks that
*point at* the action — the active rail in the navigation panel, the tick on a
selected dropdown option, a progress fill.

**3. Flat. No shadows.**
A card is a white fill and one hairline border. Shadows belong only to things
that genuinely float above the page and will be dismissed: menus, popovers,
tooltips, toasts. If it is part of the layout, it does not get a shadow.

**4. Hierarchy comes from weight and size, not colour.**
A heading is not a different hue — it is heavier and larger. The ink ramp
(`--ink` → `--body-ink` → `--mute` → `--ash`) expresses *importance*, and it is
five shades of the same olive-black. Colour in this system is reserved for
meaning: danger, success, a category, a zone.

**5. Selection is a fill flip, not a tint.**
The selected pill tab goes to solid `--ink` with `--on-ink` text. It does not
turn blue. A row of coloured chips reads as a dashboard; this is not a
dashboard.

---

## 2. Colour

### The ink ramp

Five steps of the same olive-black. Body copy is `--body-ink`, *not* `--ink` —
the darkest ink is held back for headings so that hierarchy has somewhere to go.

| Token | Light | Role |
|---|---|---|
| `--ink` | `#23251d` | Headings, emphasis, selected fills |
| `--charcoal` | `#33342d` | Field labels |
| `--body-ink` | `#4d4f46` | **Body copy — the page default** |
| `--mute` | `#6c6e63` | Captions, secondary meta |
| `--stone` | `#767970` | The quietest readable level |
| `--ash` | `#9b9c92` | Disabled only |

### Surfaces

Note the order — the canvas is *darker* than the card on it.

| Token | Light | Role |
|---|---|---|
| `--canvas` | `#eeefe9` | The page |
| `--surface-soft` | `#e5e7e0` | Recessed: secondary buttons, inert chips |
| `--surface-card` | `#ffffff` | Raised: cards, menus, modals |
| `--surface-doc` | `#fcfcfa` | Long-form reading, modal footers |
| `--surface-dark` | `#23251d` | Inverted blocks |

### Lines

Olive, not grey. `--hairline` (`#bfc1b7`) is a card's visible border;
`--hairline-soft` (`#dcdfd2`) is for dividers *inside* one.

### Accents

Each has a `-soft` companion for chip and badge backgrounds. Accents carry
meaning; they are never decoration.

| Token | Light | Meaning |
|---|---|---|
| `--accent-blue` | `#2c84e0` | Focus, information |
| `--accent-red` | `#cd4239` | Danger, destructive |
| `--accent-green` | `#2c8c66` | Success |
| `--accent-purple` | `#7c44a6` | Category |
| `--link-teal` | `#1078a3` | Deliberate links |

### Zone colours

`--zone-common` / `--zone-private` are a semantic pair (shared vs. private in
the original). They are tokens rather than raw hex because they must **invert**
between themes: dark on the light canvas to stay readable as text, light on the
dark one or the amber sinks into the background. Rename them freely; keep the
inversion.

### The dark panel — the one deliberate exception

`--panel: #04060d` does not come from this palette. It comes from the **logo**,
which arrives with its own black `#06080f`; if the navigation panel were any
other shade, a rectangle would show around the artwork. The panel continues the
logo's canvas, and it stays dark in *every* theme, including light.

The two palettes very nearly agree by luck: the house orange in the artwork is
`#f39e05`, the system's is `#f7a501` — a hair apart. So the yellow button keeps
its own yellow and still doesn't clash with the logo.

Inside the panel the ink ramp is replaced wholesale by `--panel-text` /
`--panel-bright` / `--panel-mute`. Do not reach for `--ink` in there.

---

## 3. Themes

Three, selected by an attribute on `<html>`:

```html
<html>                     <!-- light: the default, no attribute needed -->
<html data-theme="dark">
<html data-theme="oled">   <!-- pure black, so AMOLED pixels switch off -->
```

Each theme redefines only the base tokens; the aliases and every component
follow automatically. `--primary` and `--on-primary` are **not** overridden —
the yellow and its dark text work on both grounds, and a button that changed
colour with the theme would stop being *the* button.

The light theme is the original design. Dark and OLED were added afterwards and
are ours, not inherited.

---

## 4. Type

**IBM Plex Sans, and nothing else.** It ships with the application rather than
being pulled from a CDN — the UI must open with the network dead. It is split
by alphabet, so a Cyrillic page never downloads the Latin tails.

**Weights 400–700 only.** IBM Plex Sans has no 800. Asking for one makes the
browser synthesise it, and the letters smear. Where the design calls for 800,
use 700 — it is the heaviest real weight.

`--mono` is a system stack with no webfont behind it: monospace is rare enough
here not to justify the bytes.

### The scale

| Role | Size | Weight | Tracking |
|---|---|---|---|
| Display | 24px | 700 | −0.6px |
| H1 (modal) | 18px | 700 | −0.02em |
| H2 / section | 15px | 600 | −0.01em |
| **Body** | **16px** | **400** | — (line-height 1.5) |
| Body small | 14px | 400/700 | — |
| Caption | 13px | 500 | — |
| Micro | 11–12px | 500–700 | — |
| Eyebrow | 12px | 700 | +0.02em, uppercase |
| Key label | 11px mono | 500 | +0.1em, uppercase |

Tracking tightens as size grows. It goes **positive only on uppercase
micro-text**, which needs the air.

Two hard floors:
- **Form fields never go below 16px.** Safari on iOS zooms the page when a
  smaller field takes focus.
- **Buttons and fields are 40px / 44px minimum height** so they line up in a row.

---

## 5. Space, radius, motion

Spacing is a 4px base: `--s-xs` 4, `--s-sm` 8, `--s-md` 12, `--s-lg` 16,
`--s-xl` 24, `--s-xxl` 32. Use the tokens, not arbitrary pixels.

Radii: `--r-xs` 3 · `--r-sm` 6 (chips, menu options) · **`--r-md` 9 (the
default: cards, buttons, fields)** · `--r-lg` 13 (modals, sheets) · `--r-full`.

Motion is 0.12s–0.3s, `ease` for most things. The one signature curve is
`cubic-bezier(0.22, 1, 0.36, 1)` on card transforms — a soft settle rather than
a mechanical ease. Every animation decorates a state that is already legible
without it, and `prefers-reduced-motion` disables the lot in `base.css`.

---

## 6. Signature patterns

Three ideas that are more than styling, and are the parts most worth carrying
into a new project.

### Provenance encoded as border style

`.tag` uses the **border style** to say where a fact came from:

- **solid** — a rule derived it, unambiguously, always the same way
- **dashed** — a model guessed it
- **filled** — a human decided it; the decision is made, so it is solid ink

Provenance is carried by *form*, not colour, so it survives colour-blind readers
and greyscale printing. If your project has anything with a "who decided this?"
question, this generalises.

### Progressive enhancement in the components

The custom dropdown keeps the real `<select>` in the form. Its value is
submitted, and the whole thing works with JavaScript off; the script hides the
native control and builds a styled button and list over it. The tooltip does the
same — with the script gone, the native `title` tooltip simply remains.

Neither component is the only way to use the page. That is the standard.

### Hover changes the border, not the fill

A card on hover keeps its colour and gains an edge (`border-color: var(--ink)`).
Nothing lights up, nothing shifts. It is the same restraint as rule 3, applied
to interaction.

---

## 7. Accessibility — measured

Contrast ratios, computed against the light canvas `#eeefe9` and the white card
`#ffffff`. These are real measurements, not aspirations, and two of them are
below AA.

| Pair | Ratio | |
|---|---|---|
| `--ink` on canvas | 13.41 | AAA |
| `--charcoal` on canvas | 10.87 | AAA |
| `--body-ink` on canvas | 7.20 | AAA |
| `--body-ink` on card | 8.33 | AAA |
| `--mute` on card | 5.19 | AA |
| `--mute` on canvas | **4.49** | **just under AA (4.5)** |
| `--stone` on canvas | **3.83** | **large text only** |
| `--ash` on canvas | 2.40 | disabled only — WCAG exempts it |
| `--on-primary` on `--primary` | 7.64 | AAA |
| white on `--primary` | 2.03 | **never do this** |
| `--zone-common` on canvas | 4.60 | AA |
| `--zone-private` on canvas | 4.98 | AA |

The dark and OLED themes are more comfortable throughout: `--mute` reaches 6.06
and 6.63 on their canvases, and `--ash` clears AA at 4.55 / 4.61.

**Known gaps, stated plainly:**

- `--mute` on the *cream canvas* is 4.49 — a hundredth under AA. On a white
  card it passes at 5.19. For small text on the canvas, use `--body-ink`.
- `--stone` is large-text only. The token's own comment records that it was
  already raised once from `#b6b7af` (≈1.9:1, a clear failure); it is now the
  quietest *legible* level rather than a conformant one.
- Accent-on-soft-fill pairs land in the 3.1–4.3 range — **AA-large only**. The
  badges in `components.css` use them at 11px/600, which is not "large" by
  WCAG. If you need conformant badges, darken the text colour or lighten the
  fill.

**What the system does get right:**

- One focus treatment everywhere: 2px `--accent-blue`, offset 2, on
  `:focus-visible` only — so a mouse click does not ring the control but Tab
  does. Fields use offset 1, because they already have a border to sit against.
- Hidden text is *clipped* (`clip-path: inset(50%)`), never pushed off-screen
  with `left: -9999px`. In RTL, pushing left blows the document width out by
  10000px and shifts the entire page.
- `prefers-reduced-motion` is honoured globally.
- `prefers-color-scheme` is honoured through the `auto` theme mode.

---

## 8. Right to left

The system is bidirectional. `dir="rtl"` on `<html>` does most of the work by
itself, and the components use **logical properties**
(`inset-inline-start`, `margin-inline-start`, `border-inline-end`) precisely so
that it can.

What logical properties cannot express — a physical `translateX`, a chevron that
must point "toward reading" — is collected in **one block** at the end of
`components.css`. Keep every RTL exception there; scattering them is how
mirroring rots.

---

## 9. What to take, and what to leave

**Take** the token layer, the five rules, the type scale, and the three
signature patterns in §6. Those are the language.

**Adapt** the zone colours (rename them) and the dark panel (its colour is
bound to *this* logo — rebind it to yours, or drop the exception entirely and
let the panel be cream).

**Leave** the catalogue-specific layout in `reference/app.css`: the card grid
and its column knob, the scan bar, the change feed, the admin tables. They are
in the reference file if you want to mine them, but they are application, not
language.
