# DESIGN.md · `runpod_now` Visual & Interaction System

Mode: **Operate** (Cloud Gaming Launcher & Ephemeral GPU Rig Control Surface)
Style Foundation: **True-Black Flat** (`seed 950522830`, Ruled T-Frame shell)

## 1. Visual World & Core Decisions

- **Ground & Elevation by Lightness Alone:** True neutral carbon black (`#000000` ground, `#111111` primary panel surface, `#1b1b1b` hover/well, `#262626` raised nested surface). Zero navy/slate tint, zero decorative CSS gradients, zero resting shadows or glows.
- **The One Hue (Data & Live Rig Signal):** GeForce Electric Lime (`#c6f24e`, paired with `#222a10` dark tint pill). Constrained strictly to live rig telemetry, verified SHA-256 save badges, active pipeline stages, and primary chart series (under 3% pixel budget).
- **Primary Action by Inversion:** Primary CTAs ("Oyna", "Rig Başlat", "Ayarları Kaydet") use crisp high-contrast inversion (`#ffffff` pill fill with `#000000` ink, 21:1 contrast).
- **Iconography:** 100% authored `1.5px`-stroke vector SVG icons (`16px` nav/inline, `18px` action). Zero emoji anywhere in UI chrome, labels, or empty states.

## 2. Design Tokens

| Token | Value | Role |
| :--- | :--- | :--- |
| `--ground` | `#000000` | App shell, sidebar, top bar, and page canvas |
| `--surface` | `#111111` | Cards, game tiles, settings panels |
| `--raised` | `#222222` | Inner wells, segmented tracks, active nav pill, skeletons |
| `--border` | `#1a1a1a` | `1px` structural T-frame and card dividers |
| `--rule` | `#161616` | `1px` table row rules |
| `--control` | `#3d3d3d` | Input and secondary button outlines |
| `--text` | `#ffffff` | Primary foreground ink (21:1 on ground) |
| `--muted` | `#b4b4b4` | Secondary labels and descriptions (9.3:1 on surface) |
| `--faint` | `#949494` | Metadata, axis ticks, and placeholders (>= 4.6:1 on raised) |
| `--accent` / `--positive` | `#c6f24e` | Live telemetry, verified save state, chart series |
| `--negative` | `#e5484d` | Destructive actions and error states (`#2c1a20` pill bg) |
| `--warning` | `#e5a93b` | Provisioning / attention states (`#2b2414` pill bg) |

## 3. Typography & Numerals

- **Primary Face:** `Inter` (`wght 400, 500, 600`) loaded with system Neo-Grotesk fallback (`-apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif`) for crisp tabular figures across macOS and Windows.
- **Scale:** `22px/600` view title (`h1`) · `16px/600` panel title (`h2`) · `24px–28px/500` KPI figure · `14px/400` body & controls · `12px/400` metadata & table headers.
- **Tabular Figures:** `font-variant-numeric: tabular-nums` enforced on live stopwatch, real-time USD cost ticker, VRAM/price columns, and timestamps; literal IDs and endpoints wrapped in `<code>`.

## 4. Shell & Signature Elements

1. **Ruled T-Frame Shell:** `228px` fixed left sidebar + `64px` top bar with global search (`/` or `Cmd+K`), system readiness chips, and Quick Stream Preset switcher behind a full-height `1px` divider, plus a persistent bottom-left **Live Rig Telemetry Dock** visible from every route.
2. **GeForce NOW Game Shelf & Instant Launch:** Game cards with `460:215` native Steam header cover art + deterministic authored geometric SVG cover fallback when offline, Ludusavi verified-save indicator, ephemeral disk fit check, and single-click **Oyna** flow.
3. **5-Stage Live Rig & Save Pipeline:** Visualizes `GPU Seçimi -> Ephemeral Pod -> SSH Tüneli -> Save Hydrate -> Moonlight Akışı` with live terminal drawer.
4. **Two-Column Settings & Spend Pair Charts:** Strict two-column settings layout (`app-screens.md` §8.2) and paired per-session bar + cumulative spend SVG line chart (`app-screens.md` §6).
