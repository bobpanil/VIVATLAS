# VIVATLAS design system

The full design language of VIVATLAS, extracted as a self-contained folder.
Copy the whole directory into another project and link one stylesheet.

**Read [DESIGN.md](DESIGN.md) first** — it is the language itself: the rules,
the palette, the reasoning, and the measured accessibility numbers including
the places the system falls short. This file is only about wiring it up.

---

## Install

Copy `design-system/` into the new project, then:

```html
<link rel="stylesheet" href="/design-system/css/vivatlas.css">
```

That is the whole installation. No build step, no dependencies, no framework —
plain CSS custom properties and plain classes.

### Avoid the theme flash

Put this **inline in `<head>`, before the stylesheet**. Without it the page
paints light for a frame before `theme.js` runs, and a dark-theme user gets a
white flash on every navigation.

```html
<script>
(function(){try{var m=localStorage.getItem('vivatlas-theme')||'auto';
var d=m==='dark'||m==='oled'||(m==='auto'&&matchMedia('(prefers-color-scheme: dark)').matches);
if(d)document.documentElement.setAttribute('data-theme',m==='oled'?'oled':'dark');
document.documentElement.setAttribute('data-thememode',m);}catch(e){}})();
</script>
```

Then load the rest at the end of `<body>`:

```html
<script src="/design-system/js/theme.js"></script>
<script src="/design-system/js/dropdown.js"></script>
<script src="/design-system/js/tooltip.js"></script>
```

All three are optional and independent. `dropdown.js` and `tooltip.js` are
progressive enhancement — without them you get a native `<select>` and a native
tooltip, both of which still work.

### Production

`vivatlas.css` uses `@import`, which costs four serial round trips. Any bundler
will inline them; without one, concatenate in order:

```bash
cat css/fonts.css css/tokens.css css/base.css css/components.css > vivatlas.bundle.css
```

### Font paths

`fonts.css` resolves the four `.woff2` files relative to itself (`../fonts/`).
If you serve fonts from elsewhere, rewrite those four `url()` values — it is the
only place they appear.

---

## What's in here

```
design-system/
├── DESIGN.md              the design language — start here
├── README.md              this file
├── preview.html           living style guide; open it in a browser
│
├── css/
│   ├── vivatlas.css       entry point (imports the four below, in order)
│   ├── fonts.css          @font-face — IBM Plex Sans, four alphabet subsets
│   ├── tokens.css         every colour, size and radius + the three themes
│   ├── base.css           reset, page defaults, scrollbars, focus, a11y
│   └── components.css     the primitives
│
├── js/
│   ├── theme.js           light / dark / oled / auto switching
│   ├── dropdown.js        custom <select> (progressive enhancement)
│   └── tooltip.js         custom title tooltips (progressive enhancement)
│
├── fonts/                 IBM Plex Sans woff2 subsets + ttf + OFL licence
├── brand/
│   ├── logo/              wordmark + lockup, light/dark, svg/png/webp
│   ├── icon/              app icon, svg + png
│   └── favicon/           favicon, apple-touch-icon
├── android/
│   └── colors.xml         the same palette as Android resources
└── reference/
    ├── app.css            the ORIGINAL production stylesheet, unmodified
    └── extension-popup.css the browser-extension implementation
```

### `reference/` — why it's here

`reference/app.css` is the untouched 6,545-line production stylesheet. The
`css/` folder is a curated extraction from it: the tokens, the base layer and
the reusable primitives, with the catalogue-specific layout left behind.

Keep the reference file. When you need something the extraction didn't carry —
the card grid, the sidebar shell, the change feed, the admin tables — it is all
in there, with its original comments explaining why each rule exists.

---

## Components

Class names are the originals, so any rule here traces straight back to
`reference/app.css`.

| Class | What it is |
|---|---|
| `.cta` | The yellow primary button. **One per screen, at most.** |
| `.btn-secondary` | Every other real action |
| `.btn-danger` | Destructive; outlined, not filled |
| `.btn-icon` | Bare icon button — a close cross, a kebab |
| `.fld` | Form field: `<label>` wrapping a `<span>` caption and the control |
| `.dd`, `.dd-btn`, `.dd-list`, `.dd-opt` | Custom dropdown |
| `.card` | Flat surface, hairline border, no shadow |
| `.box` | Section block inside a page or modal |
| `.preview` | Framed image |
| `.filters` / `.filter` | Pill tabs; the selected one flips to dark |
| `.tags` / `.tag` | Monospaced token; **border style encodes provenance** |
| `.badge` + `-primary`/`-on`/`-off`/`-info` | Status word |
| `.modalcard` + `-head`/`-body`/`-foot` | Modal: pinned head, scrolling body |
| `.sheet` + `-head`/`-body`/`-foot` | Anchored popover; a bottom panel on phones |
| `.toast` | Auto-dismissing confirmation |
| `.tip` | Tooltip chip |
| `.panel` / `.panel-item` | Dark navigation rail |
| `.t-display`, `.t-h1`, `.t-h2`, `.eyebrow`, `.t-key`, `.t-caption` | Type scale |
| `.vh-text`, `.skip` | Screen-reader-only text, skip link |

---

## Licence

- **Code and CSS** — Apache 2.0, with the rest of VIVATLAS. See `../LICENSE`.
- **IBM Plex Sans** — SIL Open Font Licence 1.1; the full text ships in
  `fonts/OFL-IBM-Plex.txt`.
- **Brand assets in `brand/`** — the VIVATLAS logo, wordmark and app icon are
  **not** covered by the code licence. They identify VIVATLAS specifically.
  Replace them with your own marks in a different project; the palette, type
  and components are yours to take, the identity is not.
