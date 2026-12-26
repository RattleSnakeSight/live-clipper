# UI design

The web UI is plain HTML, CSS and ES modules in `live_clipper/web/`. No build step, no framework, no CDN,
no web fonts and nothing vendored. The server serves it at `/`; every API call uses the auth cookie.

## Skills used and what they decided

| Skill | Decision |
|---|---|
| `ui-ux-pro-max` (design system search: "local utility tool dashboard calm trustworthy") | Minimal, Swiss-style app look; WCAG AA contrast, visible focus, reduced motion, large click targets. Its suggested web fonts were dropped: the app works offline, so it uses the system font stack. |
| `taste-skill:design-taste-frontend` (app-screen run, dealt style `accent-ladder`) | One hue at full strength only on small marks (primary button, active nav text, switches, progress); neutral greys carry the areas. Flat surfaces, no shadows at rest, no hero header, KPIs as plain text, sentence case. The dealt raspberry was replaced by the product's own calm teal (no violet or indigo). |
| `antislop:antislop-ui` | No gradients, glass, glow, decorative dots or icon tiles; a status dot only where it marks a real state; no invented numbers (counts come from the API, zeros print as zeros); empty states say why and give the one next action. |
| `antislop:antislop-copywriting` | All UI text: plain verbs, named actions ("Start watching", "Post to YouTube Shorts"), no buzzwords, no em dashes in our copy, one plain line per explanation. |
| `fixing-accessibility` | Native controls first; every input has a label and an `aria-describedby` help line; errors sit next to the field with `aria-invalid`; native `<dialog>` for confirmations; the tour is `role="dialog"` with a focus trap and Escape; `aria-live` for status text; skip link. |
| `baseline-ui` | Tailwind/React rules did not apply (vanilla stack); kept the transferable ones: `text-wrap: balance/pretty`, tabular numbers, `dvh`, a fixed z-index scale, only transform/opacity transitions under 200 ms, destructive actions behind a confirm dialog. |

## Direction

A calm, grouped look in the manner of a phone's settings app (clear hierarchy, grouped rows, familiar
switches, readable status), balanced with what a media workstation needs on a wide screen (channel health,
the review queue and the clip editor side by side). Reading: an app screen for people who clip streams as a
side project; energy low, section rhythm varied by content, motion limited to hover and focus feedback.

Each screen is built around the one decision made there:

| Screen | Decision | What leads |
|---|---|---|
| Dashboard | What needs me now? | One row per thing that waits on you (clips to post, failed posts, parts that did not start). Below it, monitoring on the left (channels, problems first) and clip work on the right (recent clips, posting) |
| Clips | Which clip do I post or fix? | The review queue, then the library |
| One clip | Is it good, and where does it go? | The video, the decision, where it was posted; the editor beside them with Render again always in reach |
| Sources | How do I want to watch this platform? | What already works without an account, then one chosen way to connect: its portal steps, only its fields, the address to copy, one button. Limits and uncommon errors one click away |
| Destinations | What is left before this account can post? | Who posts here, then four numbered steps (keys, sign-in, check the account and rights, on) with only the next one open. The account the provider reported is shown before the switch |
| Settings | Which answer do I change? | One row per setting, the control on the right when it is short |

## Tokens

One stylesheet, `app.css`: tokens first, then components that use only tokens. The look is that of a quiet
product site: neutral greys, large tight titles, a lot of space, round white groups and one accent.

| Token | Light | Dark |
|---|---|---|
| Ground, surface | `#f5f5f7`, `#ffffff` | `#000000`, `#1c1c1e` |
| Raised, quiet button | `#f5f5f7`, `#e8e8ed` | `#2c2c2e`, `#3a3a3c` |
| Text, muted | `#1d1d1f`, `#6e6e73` (4.66:1 on the ground) | `#f5f5f7`, `#a1a1a6` |
| Accent | `oklch(0.50 0.14 h)` | `oklch(0.54 0.11 h)` |

`h` is the hue chosen in Settings > Appearance (200, teal, by default). The lightness and chroma are fixed per
theme, so white text on the accent passes 4.5:1 at every hue; `accentLC()` in `js/accent.js` holds the same two
pairs and must change with them. `js/theme-boot.js` sets the theme before the first paint.

The accent is kept for the one main action of a screen, switches, progress and links. Every other button is a
quiet grey fill, and so is the selected navigation row. A status inside a list is a dot and a word in its own
colour; a status that stands alone is a tinted pill. Delete and Reject are red on a red tint.
Radii: 20 px groups and panels, 12 px controls, buttons and pills fully round. Lists are grouped: a small label,
then one white group whose rows are split by hairlines. No shadows at rest; dialogs, toasts, the notifications
panel and the tour card are the only raised surfaces. Only the top bar and the phone bar are translucent.

Motion is short (at most 200 ms), only opacity, colour and small transforms, and off under
`prefers-reduced-motion`. Reduced transparency, more contrast and Windows contrast themes have their own rules
at the end of the stylesheet.

Type: system font stack. Titles 32 px on a phone to 44 px, sections 21 px, body 16 px (also the size that keeps phone browsers
from zooming in on focus), small text 14 px.

Control heights come from four tokens (`--tap`, `--tap-small`, `--field`, `--row`): 36, 32, 42 and 38 px
with a mouse, and 44, 44, 44 and 48 px below 761 px wide or on a touch screen. Every button, field and
stand-alone link is at least 24 px in both sizes; a link inside a sentence is as tall as its line.

## Behaviour

- Help: every control carries `data-help`. Form fields show it as visible helper text; buttons and links get
  a screen-reader description and a tooltip, after a short rest of the pointer or at once on keyboard focus
  (Escape hides it).
  `tests/ui/test_help_coverage.py` fails on any visible control without it.
- Tour: `js/tour.js`. Starts after the wizard on first use, or on the first open when `tour.state` is null.
  Steps cover every screen; each step lists the controls in the highlighted area using their own help text,
  so it cannot drift from the UI. Missing targets (no clips yet, no channel needing action) fall back to a
  centred card that still explains the screen. Result goes to `tour.state` (`completed`/`skipped`) and
  `tour.version` in the app database; Settings > Replay tutorial runs it again.
- Wizard: answers are saved on every Next, so a reload resumes at the first unanswered question.
  `show_if` is evaluated client-side with the same rules as the server.
- Navigation: the sidebar groups the screens by job (Watch, Clip, Post, App). Below 761 px a bar at the
  bottom holds Dashboard, Channels, Clips and Menu; Menu opens the same grouped list as a sheet.
- Responsive down to 360 px: grids collapse to one column; the clip library keeps its title and status
  columns and moves channel, age and length under the title; each row's buttons share the row's width.
- Polling: `patch()` in `js/ui.js` redraws a section only when its markup changed, so a refresh does not take away a
  text selection, a hover or a scroll position. Back returns to where a page was left, except for a link to one card, which goes to that card.
- The button that saves a long form (format, preset, one clip) stays in view at the bottom of its panel.
- `[hidden]` always wins: components set their own `display`, so the stylesheet restores `display: none` for
  hidden elements. Conditional fields (the webhook questions, the title-check interval) rely on it.
- The tour card sits below its target, else above, else beside it, so it does not cover what it explains.

## Review of 2026-11

Changes from a review of the rendered app at 1280 px and 390 px, with the same skills as above plus `chisle`
(prefer a native feature or CSS over new script).

| Finding | Change |
|---|---|
| Conditional fields were visible while hidden (`.field` set `display: grid`) | `[hidden] { display: none !important; }` |
| Phone: clip titles broke one syllable per line and the status column was cut off | Two-column library on a phone |
| Phone: the link to the clips waiting for approval was last on the page | A review row with one button directly under the title |
| The dashboard was a grid of tall cards with the same sentence on each | One grouped list; a line that is true for every channel by default is left out |
| Almost every control was under 44 px on a phone | Height tokens, switch and rows as above |
| The tour card covered the channel cards it described | Placement beside the target; one line per kind of control |
| The same capture notice on every source card | Shown once above the cards |
| Settings showed wizard-sized fields for short answers | Rows with the control on the right; yes/no as a switch |

## Review of 2026-12

A new look at the user's request: as calm and spacious as apple.com, with every control, label and step where it
was. Only the language was taken (type scale, neutrals, spacing, round groups); no artwork, text, code or fonts.

| Finding | Change |
|---|---|
| Two stylesheets, the second overriding the first | One `app.css`, rewritten; tokens for both themes at the top |
| Teal tint on the ground, buttons and navigation competed with the one main action | Neutral greys; the accent only where it means something |
| Every status in a list was a filled pill | A dot and a word in lists |
| Dashboard, Channels and Status were redrawn on every poll | Redrawn only when something changed |
| Save scrolled away in long editors | It stays at the bottom of the panel |
| Tooltips opened while the pointer only passed over a button | They wait 0.4 s |
