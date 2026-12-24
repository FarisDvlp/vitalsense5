---
name: VitalSense 5
description: Clinical PPG monitoring and multi-device web platform in Light Clinical Mode (zero-build Vanilla HTML5/CSS3/JS).
colors:
  brand-blue: "#1B75BC"
  brand-blue-hover: "#155E99"
  brand-blue-active: "#104B7A"
  brand-cyan: "#27AAE1"
  brand-cyan-hover: "#1C93C7"
  brand-tint: "#EBF5FC"
  brand-border: "#B8DCF2"
  canvas: "#F5F7FA"
  surface: "#FFFFFF"
  surface-subtle: "#F8FAFC"
  surface-muted: "#EEF2F6"
  border: "#E2E8F0"
  border-strong: "#CBD5E1"
  ppg-grid: "#E4E4E4"
  ppg-grid-line: "#C9C9C9"
  ppg-trace: "#313131"
  text-primary: "#0F172A"
  text-secondary: "#475569"
  text-muted: "#64748B"
  text-inverse: "#FFFFFF"
  metric-prv: "#CD5656"
  metric-pr: "#CD5656"
  metric-rr: "#E98D62"
  metric-pi: "#B369D3"
  metric-spo2: "#64C25E"
  metric-bp: "#4E54A7"
  success-bg: "#ECFDF5"
  success-text: "#065F46"
  success-border: "#A7F3D0"
  success-dot: "#16A34A"
  danger: "#DC2626"
  danger-hover: "#B91C1C"
  danger-active: "#991B1B"
  danger-bg: "#FEF2F2"
  danger-text: "#991B1B"
  danger-border: "#FECACA"
  warning-bg: "#FFFBEB"
  warning-text: "#92400E"
  warning-border: "#FDE68A"
  warning-dot: "#D97706"
  neutral-bg: "#F1F5F9"
  neutral-text: "#475569"
  neutral-border: "#CBD5E1"
  neutral-dot: "#64748B"
typography:
  page-title:
    fontFamily: "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 600
    lineHeight: 1.35
    letterSpacing: "-0.02em"
  section-heading:
    fontFamily: "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif"
    fontSize: "1rem"
    fontWeight: 600
    lineHeight: 1.35
    letterSpacing: "0"
  body:
    fontFamily: "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "0"
  label:
    fontFamily: "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 600
    lineHeight: 1.35
    letterSpacing: "0.04em"
  metric-primary:
    fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "2.25rem"
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "-0.02em"
    fontFeature: "tnum"
  metric-compact:
    fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "1.75rem"
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "-0.02em"
    fontFeature: "tnum"
  telemetry-timer:
    fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "1.125rem"
    fontWeight: 500
    lineHeight: 1.35
    letterSpacing: "0"
    fontFeature: "tnum"
  telemetry-unit:
    fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: 1.35
    letterSpacing: "0"
rounded:
  xs: "4px"
  sm: "6px"
  md: "8px"
  lg: "12px"
  full: "9999px"
spacing:
  space-1: "4px"
  space-2: "8px"
  space-3: "12px"
  space-4: "16px"
  space-5: "20px"
  space-6: "24px"
  space-8: "32px"
  space-10: "40px"
  space-12: "48px"
components:
  button-primary:
    backgroundColor: "{colors.brand-blue}"
    textColor: "{colors.text-inverse}"
    rounded: "{rounded.sm}"
    height: "40px"
    padding: "0 16px"
  button-primary-hover:
    backgroundColor: "{colors.brand-blue-hover}"
  button-secondary:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.sm}"
    height: "40px"
    padding: "0 16px"
  button-destructive:
    backgroundColor: "{colors.danger}"
    textColor: "{colors.text-inverse}"
    rounded: "{rounded.sm}"
    height: "40px"
    padding: "0 16px"
  button-destructive-hover:
    backgroundColor: "{colors.danger-hover}"
  kpi-card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.md}"
    padding: "16px"
  input-control:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.sm}"
    height: "40px"
    padding: "0 12px"
  badge-online:
    backgroundColor: "{colors.success-bg}"
    textColor: "{colors.success-text}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
  badge-recording:
    backgroundColor: "{colors.danger-bg}"
    textColor: "{colors.danger-text}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
---

# Design System: VitalSense 5

## Overview

**Creative North Star: "The Clinical Instrument"**

VitalSense 5 is a real-time clinical PPG monitoring and multi-device web platform served over FastAPI/Uvicorn to both desktop browsers and Raspberry Pi 5 displays. This system operates strictly in **Operate mode**: every pixel exists to make live physiological readings, hardware health, and recording actions effortless to scan during long monitoring sessions.

The visual identity commits exclusively to **Light Clinical Mode**. High-contrast ink on cool neutral paper (`#F5F7FA` canvas, `#FFFFFF` cards, `1px` `#E2E8F0` hairline borders) keeps eye strain low under hospital or laboratory lighting while guaranteeing rapid GPU-lightweight rendering with zero frameworks, zero build steps, and zero heavy compositing layers.

**Key Characteristics:**
- **Zero-build Vanilla stack:** Pure HTML5, CSS3 custom properties (`tokens.css`), and lightweight Vanilla JavaScript—no React, Tailwind, or Node.js runtime.
- **Light Clinical Mode only:** Single high-contrast light palette; Dark Mode is intentionally excluded in Phase 1.
- **Instrument-grade legibility:** Functional split between `Inter` for interface chrome and `JetBrains Mono` (`tabular-nums`) for all live telemetry, units, timestamps, and recording timers.
- **Flat structural layering:** Separation comes from `#F5F7FA` canvas vs. `#FFFFFF` surface and `1px` `#E2E8F0` hairlines, never thick shadows, gradients, or card-in-card nesting.
- **Real-time chart purity:** Zero `backdrop-filter` or slow CSS animations anywhere near the PPG waveform canvas so 200 Hz sweep rendering stays smooth on Raspberry Pi 5.

## Colors

A restrained cool-neutral clinical canvas anchors two brand blues and five strictly scoped physiological metric accents.

### Brand Primary
- **VitalSense Blue** (`#1B75BC`): Primary actions (`SAVE`, `LOGIN`, `RECORD` confirmation flows where non-destructive), active navigation state, links, and active tab borders. Hover `#155E99`, active `#104B7A`.
- **VitalSense Cyan** (`#27AAE1`): Secondary brand highlight, keyboard `:focus-visible` outlines, and active connectivity indicators. Hover `#1C93C7`.
- **Brand Tint** (`#EBF5FC`) & **Brand Border** (`#B8DCF2`): Selected sidebar navigation rows, selected patient rows, and text selection highlight.

### Surfaces & Borders
- **Clinical Canvas** (`#F5F7FA`): Application shell background behind the sidebar, top bar, KPI grid, and waveform section.
- **Card Surface** (`#FFFFFF`): Elevated flat layer for KPI cards, top bar, sidebar, form panels, tables, and modals.
- **Subtle Surface** (`#F8FAFC`): Table headers, read-only metadata strips inside modals, and subtle hover rows.
- **Muted Surface** (`#EEF2F6`): Disabled inputs, neutral hover backgrounds, and collapsed icon rail hover targets.
- **Hairline Border** (`#E2E8F0`): Standard `1px` structural divider on cards, inputs, tables, sidebar, and top bar.
- **Strong Border** (`#CBD5E1`): Hover borders on secondary buttons and form controls.
- **PPG Chart Grid** (`#E4E4E4`), **Grid Line** (`#C9C9C9`), **PPG Trace** (`#313131`): Dedicated clinical oscilloscope palette matching `ppg_canvas.js`.

### Text Hierarchy
- **Primary Ink** (`#0F172A`): Headings, live sensor values, primary labels, active controls (`> 16:1` on `#FFFFFF`).
- **Secondary Ink** (`#475569`): Body copy, descriptions, table cells, navigation labels, and secondary text on `#F5F7FA` canvas (`> 6.9:1`).
- **Muted Ink** (`#64748B`): Helper hints and secondary metadata strictly on `#FFFFFF` surfaces (`> 4.7:1`). Use Secondary Ink (`#475569`) when placing small text directly on `#F5F7FA` to preserve WCAG AA contrast.

### 5 Clinical Metric Accents
- **PRV & PR Crimson** (`#CD5656`): Heart rate variability (`PRV` / RMSSD) and pulse rate (`PR`).
- **RR Terracotta** (`#E98D62`): Respiratory rate (`RR`).
- **PI Violet** (`#B369D3`): Perfusion index (`PI`).
- **SpO2 Emerald** (`#64C25E`): Peripheral oxygen saturation (`SpO2`).
- **BP Indigo** (`#4E54A7`): Blood pressure (`BP` — SYS/DIA).

### Semantic Status Colors
- **Success (`Online`, `Finger: Detected`, `Sent`)**: Background `#ECFDF5`, text `#065F46`, border `#A7F3D0`, dot `#16A34A`.
- **Danger (`Recording`, `Failed`, Destructive)**: Solid `#DC2626` (hover `#B91C1C`, active `#991B1B`); soft badge background `#FEF2F2`, text `#991B1B`, border `#FECACA`.
- **Warning (`Weak Signal`, `Low Battery`, `Pending`)**: Background `#FFFBEB`, text `#92400E`, border `#FDE68A`, dot `#D97706`.
- **Neutral (`Offline`, `Idle`, `Disconnected`)**: Background `#F1F5F9`, text `#475569`, border `#CBD5E1`, dot `#64748B`.

### Named Rules
- **The Metric Color Discipline Rule.** The 5 clinical metric accents (`#CD5656`, `#E98D62`, `#B369D3`, `#64C25E`, `#4E54A7`) are reserved strictly for the `4px` left accent bar on their corresponding KPI card and direct physiological signal association. Never paint full card backgrounds, buttons, or unrelated chrome with metric colors.
- **The Flat Contrast Rule.** On colored soft badges (`#ECFDF5`, `#FEF2F2`, `#FFFBEB`), text and dot indicators must use their paired deep semantic foreground (`#065F46`, `#991B1B`, `#92400E`)—never generic gray—so every status pill exceeds `6:1` contrast.

## Typography

**UI / Navigation / Form / Table Font:** `Inter` with system fallbacks (`-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`).
**Telemetry / Units / Timestamps / Timer Font:** Self-hosted `JetBrains Mono` (`/assets/fonts/JetBrainsMono-*.ttf`, weights 300–700) with mandatory `font-variant-numeric: tabular-nums`.

### Hierarchy

| Role | Font Family | Size | Weight | Line Height | Tracking | Purpose |
|---|---|---|---|---|---|---|
| **Page Title** | `Inter` | `1.25rem` (`20px`) | `600` | `1.35` | `-0.02em` | Top bar view title, modal titles |
| **Section Heading** | `Inter` | `1rem` (`16px`) | `600` | `1.35` | `0` | Page sections and form headings |
| **Body** | `Inter` | `0.9375rem` (`15px`) | `400` | `1.5` | `0` | General copy, form inputs, descriptions |
| **UI Control / Nav** | `Inter` | `0.875rem` (`14px`) | `500` | `1.35` | `0` | Buttons, sidebar links, table cells, badges |
| **Label** | `Inter` | `0.75rem` (`12px`) | `600` | `1.35` | `0.04em` | KPI titles, form labels, table headers |
| **Metric Primary** | `JetBrains Mono` | `2.25rem` (`36px`) | `600` | `1.15` | `-0.02em` | PRV, RR, PI, SpO2, PR live KPI values |
| **Metric Compact** | `JetBrains Mono` | `1.75rem` (`28px`) | `600` | `1.15` | `-0.02em` | Dual BP value (`118/76`) and compact KPI cards |
| **Telemetry Timer** | `JetBrains Mono` | `1.125rem` (`18px`) | `500` | `1.35` | `0` | Live recording timer (`00:00:00.000`) |
| **Telemetry Unit & Timestamp** | `JetBrains Mono` | `0.75rem` (`12px`) | `400` | `1.35` | `0` | Units (`ms`, `brpm`, `%`, `mmHg`, `bpm`), clock, logs |

### Named Rules
- **The Zero-Jitter Telemetry Rule.** Every live sensor number, blood pressure pair, battery percentage, timestamp, table metric cell, and recording timer must apply `.tabular-nums` (`font-family: var(--font-mono); font-variant-numeric: tabular-nums;`). Digits must never shift horizontally during rapid WebSocket updates.

## Layout

Phase 2 replaces the single full-bleed header layout with a predictable clinical workspace shell built on a `4px` spacing grid (`4, 8, 12, 16, 20, 24, 32, 40, 48px`).

### Application Shell
1. **Collapsible Left Sidebar**
   - **Expanded width:** `240px` (`--sidebar-width`) on desktop (`>= 1024px`).
   - **Collapsed width:** `64px` (`--sidebar-collapsed-width`) icon-only rail with accessible tooltips on toggle.
   - **Mobile drawer (`< 1024px`):** Slides in over the canvas with a flat `#0F172A` (`45%` opacity) scrim—no `backdrop-filter`.
   - **Surface:** `#FFFFFF` with `1px solid #E2E8F0` right border.
   - **Primary navigation items:** Live Monitor, Patients, History, Devices, Settings (with Admin-only tabs: User Management, Web Lab Sync inside Settings).
2. **Top Bar**
   - **Height:** Fixed `56px` (`--topbar-height`), sticky at top of the main workspace column.
   - **Surface:** `#FFFFFF` with `1px solid #E2E8F0` bottom border.
   - **Left cluster:** Sidebar toggle button, active view title, active patient identity pill.
   - **Right cluster:** Multi-device selector dropdown + refresh button + `Online`/`Offline` badge, compact UART/ESP32 status indicator, battery readout (`JetBrains Mono` `tabular-nums`), and live clock (`DD/MM/YYYY HH:mm:ss`).
3. **Live Monitor Grid (Main Workspace on `#F5F7FA` Canvas)**
   - Padding: `24px` desktop, `16px` tablet/mobile. Vertical gap between major regions: `20px`.
   - **6-Card KPI Grid:**
     - Desktop (`>= 1280px`): `repeat(6, minmax(0, 1fr))` with `16px` gap.
     - Tablet / Small Laptop (`768px–1279px`): `repeat(3, minmax(0, 1fr))` with `12px` gap.
     - Mobile (`< 768px`): `repeat(2, minmax(0, 1fr))` with `12px` gap.
     - Order: `PRV` (`#CD5656`), `RR` (`#E98D62`), `PI` (`#B369D3`), `SpO2` (`#64C25E`), `BP` (`#4E54A7`), `PR` (`#CD5656`).
   - **Live PPG Waveform Region:** Full-width `#FFFFFF` container enclosing a `40px` metadata bar (`Source`, `Finger: Detected/Not Detected`, sample rate) above the `#E4E4E4` canvas (`260px–320px` height desktop, `220px` mobile). Canvas background uses `#E4E4E4` with `#C9C9C9` grid lines and `#313131` sweep trace.
   - **Recording Control Bar:** Flat `#FFFFFF` bar with `1px solid #E2E8F0` border housing primary session actions (`RECORD` / `STOP`, `CANCEL` when active) and the live `00:00:00.000` `tabular-nums` recording timer.
4. **Modal Catatan (Save Measurement Notes Modal)**
   - Narrow, focused dialog (`max-width: 520px`) centered on a flat `rgba(15, 23, 42, 0.45)` scrim.
   - Header: concise title (`Save Measurement`) + close icon button.
   - Body: single subtle `#F8FAFC` measurement summary strip (PRV, RR, PI, SpO2, BP, PR in `tabular-nums`) followed by the clinical notes input/textarea (`Notes / Catatan (Opsional)`).
   - Footer: `DISCARD` (destructive) on the left and `SAVE` (primary `#1B75BC`) on the right.

### Breakpoints
- `>= 1280px`: Full desktop — expanded sidebar (`240px`) + 6-column KPI row.
- `1024px–1279px`: Compact desktop / landscape tablet — collapsible sidebar + 3-column KPI grid.
- `768px–1023px`: Tablet portrait — drawer sidebar + 3-column KPI grid.
- `480px–767px`: Large mobile — drawer sidebar + 2-column KPI grid + stacked top bar metadata.
- `< 480px`: Small mobile — 2-column compact KPI grid + full-width modal footer actions.

## Elevation & Depth

VitalSense 5 uses **flat clinical layering** with zero ambient card shadows. Depth is communicated through surface value (`#F5F7FA` canvas vs. `#FFFFFF` surface) and crisp `1px solid #E2E8F0` hairline borders.

- **No Shadow (`--shadow-none: none`):** Default for KPI cards, PPG container, top bar, sidebar, tables, badges, and form panels.
- **Micro Lift (`--shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.06)`):** Optional subtle separation on floating dropdown menus and popovers only.
- **Modal Elevation (`--shadow-modal: 0 12px 28px rgba(15, 23, 42, 0.14)`):** Reserved exclusively for dialog windows (`Modal Catatan`, Patient, History, Settings) above the `#0F172A` `45%` scrim.

### Named Rules
- **The Single-Surface Rule.** Never place a bordered card inside another bordered card (`card-in-card`). Group sub-sections inside a panel using whitespace (`16px–24px`), typography hierarchy, or a single horizontal `1px solid #E2E8F0` hairline divider.

## Shapes

- **Inputs & Buttons:** Gently crisp `6px` border radius (`--radius-sm`).
- **Cards, Panels, Tables & PPG Container:** `8px` border radius (`--radius-md`) with `1px solid #E2E8F0` hairline border.
- **KPI Accent Bar:** `4px` solid vertical left bar (`border-left: 4px solid var(--color-metric-*)`) flush with the card's left edge. Keep `overflow: hidden` so the `4px` bar clips cleanly to the card radius.
- **Modals:** `12px` border radius (`--radius-lg`).
- **Status Badges:** Full pill `9999px` (`--radius-full`) so status indicators remain immediately distinguishable from rectangular interactive buttons.
- **Icons:** Inline SVG icons exclusively, `16px–20px` square, `1.75px` uniform stroke, `stroke-linecap: round`, `stroke-linejoin: round`.

## Components

Every interactive component defines `default`, `hover`, `focus-visible`, `active`, and `disabled` states (plus `error` where applicable). Transitions are limited to `120ms` (`--duration-fast`) or `180ms` (`--duration-base`) using `cubic-bezier(0.2, 0, 0, 1)`.

### 1. KPI Metric Cards (6 Canonical Variants)
Compact telemetry cards presenting a single physiological metric with instant color-coded scanning.
- **Anatomy:** Metric label (`Inter` `12px` `600` uppercase, `#475569`), optional sub-label (`RMSSD`, `SYS / DIA`), primary live value (`JetBrains Mono` `36px` `600` `tabular-nums`, `#0F172A`; `28px` for `BP`), and unit (`JetBrains Mono` `12px` `400`, `#64748B`).
- **Surface:** `#FFFFFF`, `1px solid #E2E8F0`, `8px` radius, `16px` padding, `4px` left accent bar:
  - **PRV (`RMSSD`):** `#CD5656` (`ms`)
  - **RR:** `#E98D62` (`brpm`)
  - **PI:** `#B369D3` (`%`)
  - **SpO2:** `#64C25E` (`%`)
  - **BP (`SYS / DIA`):** `#4E54A7` (`mmHg`)
  - **PR:** `#CD5656` (`bpm`)
- **Offline / No-Data State:** Value renders `--` in `#64748B` while retaining exact width to avoid layout shifts.

### 2. Status Badges
Flat semantic pills indicating connection, sensor contact, recording, and Web Lab sync state.
- **Anatomy:** `9999px` radius, `1px` border, `4px 10px` padding, `Inter` `12px` `600`, `6px` dot indicator or `12px` inline SVG icon.
- **Variants:**
  - `Online`: `#ECFDF5` bg, `#065F46` text, `#A7F3D0` border, `#16A34A` dot.
  - `Recording`: `#FEF2F2` bg, `#991B1B` text, `#FECACA` border, `#DC2626` dot (no slow pulse animation over real-time chart areas).
  - `Finger: Detected`: `#ECFDF5` bg, `#065F46` text, `#A7F3D0` border, `#16A34A` check/dot icon.
  - `Sent`: `#ECFDF5` bg, `#065F46` text, `#A7F3D0` border, `#16A34A` check icon.
  - `Failed`: `#FEF2F2` bg, `#991B1B` text, `#FECACA` border, `#DC2626` alert icon.
  - `Offline` / `Finger: Not Detected`: `#F1F5F9` bg, `#475569` text, `#CBD5E1` border, `#64748B` dot.

### 3. Buttons
Clear three-tier clinical action hierarchy with crisp `6px` radius and `40px` standard height (`34px` compact `--sm`).
- **Primary (`SAVE`, `LOGIN`, `CREATE USER`, `EXPORT CSV`):** Solid `#1B75BC` fill, `#FFFFFF` text, no border. Hover `#155E99`, active `#104B7A`, disabled `#EEF2F6` bg / `#64748B` text.
- **Secondary (`PATIENT`, `HISTORY`, `CLOSE`, `NEW`, `CANCEL` dialog):** `#FFFFFF` fill, `#0F172A` text, `1px solid #E2E8F0` border. Hover `#F8FAFC` bg / `#CBD5E1` border, active `#EEF2F6`.
- **Destructive (`RECORD` / `STOP` clinical alert action, `DISCARD`, `DELETE`, `LOGOUT`):** Solid `#DC2626` fill, `#FFFFFF` text. Hover `#B91C1C`, active `#991B1B`.
- **Ghost / Icon (Sidebar toggle, refresh devices, modal close):** Transparent bg, `#475569` icon. Hover `#EEF2F6` bg / `#0F172A` icon, active `#E2E8F0`.
- **Focus Ring (All):** `outline: 2px solid #27AAE1; outline-offset: 2px;`.

### 4. Form Controls
Clean clinical inputs with explicit visible `<label>` elements above every field—never placeholder-only forms.
- **Inputs & Selects:** `40px` height (`textarea` min `88px`), `0 12px` padding, `#FFFFFF` bg, `1px solid #E2E8F0` border, `6px` radius, `Inter` `14px` text (`JetBrains Mono` for numeric/API fields).
- **Hover:** Border shifts to `#CBD5E1`.
- **Focus:** Border shifts to `#1B75BC` with `2px solid #27AAE1` outer focus ring.
- **Error:** Border `#DC2626`, paired with a `12px` `#991B1B` recovery message directly below the input.
- **Disabled:** `#EEF2F6` bg, `#64748B` text, `cursor: not-allowed`.
- **Checkbox:** `18px × 18px`, `accent-color: #1B75BC`, aligned to a `>= 36px` click target row.

### 5. PPG Waveform Container
High-efficiency real-time waveform frame built to protect Raspberry Pi 5 CPU/GPU budgets.
- **Meta bar:** `#FFFFFF` header strip (`40px`), bottom hairline `1px solid #E2E8F0`, displaying `Source`, `Finger: Detected` badge, and sample rate (`200 Hz` `tabular-nums`).
- **Canvas:** Background `#E4E4E4`, grid lines `#C9C9C9`, trace `#313131`. Strictly zero `backdrop-filter`, zero CSS blur, and zero CSS transitions on the canvas wrapper.
- **Offline overlay:** Solid opaque/high-opacity flat `#E4E4E4` surface message (`DEVICE OFFLINE / DISCONNECTED` in `#991B1B`, `Inter` `14px` `600`)—never frosted glass.

### 6. Navigation & Modals
- **Sidebar Nav Item:** `40px` height, `0 12px` padding, `6px` radius, `Inter` `14px` `500`, `18px` inline SVG icon. Active item uses `#EBF5FC` fill, `#1B75BC` text/icon, and `600` weight.
- **Modal Catatan (`Save Measurement`):** `#FFFFFF` dialog, `12px` radius, `1px solid #E2E8F0`, `--shadow-modal`, centered over flat `rgba(15, 23, 42, 0.45)` scrim. Closes cleanly on `Escape` or explicit `DISCARD`/`CLOSE` action.

## Do's and Don'ts

### Do:
- **Do** use `tokens.css` custom properties (`var(--color-*)`, `var(--space-*)`, `var(--radius-*)`) across all Phase 2 stylesheets rather than hardcoding hex values.
- **Do** apply `JetBrains Mono` with `font-variant-numeric: tabular-nums` to every live sensor value, unit, blood pressure reading, battery level, timestamp, and recording timer.
- **Do** preserve the exact VitalSense 5 brand (`#1B75BC`, `#27AAE1`), light canvas (`#F5F7FA`, `#FFFFFF`, `#E2E8F0`, `#E4E4E4`), and 5 metric accent colors (`#CD5656`, `#E98D62`, `#B369D3`, `#64C25E`, `#4E54A7`).
- **Do** use crisp inline SVGs (`1.75px` stroke) for all icons so rendering is sharp across laptop and Raspberry Pi 5 displays.
- **Do** keep every interactive state (`hover`, `focus-visible`, `active`, `disabled`, `error`) explicit and keyboard-accessible with `#27AAE1` focus rings.
- **Do** pair every error input and failed sync badge with clear, actionable recovery text.

### Don't:
- **Don't** add Dark Mode tokens, themes, or toggles in Phase 1; focus exclusively on Light Clinical Mode.
- **Don't** use decorative CSS gradients (`linear-gradient`, `radial-gradient`, or gradient text) anywhere in the UI.
- **Don't** apply heavy drop shadows or colored glowing halos to cards, buttons, or badges.
- **Don't** nest bordered cards inside other bordered cards (`card-in-card`); use whitespace or a `1px` hairline divider instead.
- **Don't** use `backdrop-filter` or slow CSS animations anywhere near the real-time PPG waveform canvas or live telemetry strip.
- **Don't** use Unicode emojis as UI icons or status markers.
- **Don't** paint full KPI card backgrounds with metric accent colors—keep metric colors strictly on the `4px` left accent bar.
- **Don't** introduce React, Tailwind, Node.js, or build steps into `web/frontend/`.
