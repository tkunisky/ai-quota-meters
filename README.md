# AI Quota Meters (Ubuntu Top Bar)

GNOME Shell extension (Ubuntu 20.04 / GNOME Shell 3.36) that displays remaining AI service quotas for **Claude Code** (Anthropic), **Codex** (OpenAI), and **Antigravity** (Google Gemini) in the Ubuntu top bar.

## What it shows

- Monochrome logos for **Claude**, **OpenAI**, and **Gemini**, each followed by full-height vertical quota bars glued together with no text labels.
- When a service has manual quota resets available (e.g. Codex `rateLimitResetCredits`), a small green circle-arrow and count appear immediately to the right of its bars, with details in the hover tooltip and click menu.
- Bars are ordered by decreasing time span and increasing specificity (e.g. `1w (all models)` → `1w (Fable)` → `1d` → `5h`).
- **Hover** over a service or individual bar for a focused dark tooltip showing exact percentages, reset times, and countdowns (highlighting the hovered bar).
- **Click** to open the full dropdown breakdown for all three services (including Antigravity's Claude & GPT pool if present) plus a manual **Refresh** button.
- Refreshes automatically in the background every 5 minutes using the installed `claude`, `codex`, and `agy` CLIs (no model requests) and caches readings to `~/.cache/quota-meters/snapshot.json`.

## Files

- `extension/extension.js` — GNOME Shell 3.36 panel indicator, Cairo bar renderer, hover tooltip, and popup menu.
- `extension/stylesheet.css` — Top bar, dark tooltip, and Yaru light popup menu styles.
- `extension/quota_fetch.py` — Standalone Python 3.8+ async CLI quota probe and atomic cache updater (also symlinked at `./quota_fetch.py`).
- `extension/icons/` — Monochrome SVG logos (light for the dark top bar/tooltip, dark for the light popup menu).
- `install.sh` — Symlinks `extension/` to `~/.local/share/gnome-shell/extensions/quota-meters@tim.kunisky` and enables it.

## Install / Uninstall

```bash
./install.sh install
./install.sh uninstall
```

On X11, if you edit `extension.js`, reload GNOME Shell with `Alt+F2` → `r` → `Enter`.

To test the quota fetcher standalone:

```bash
python3 quota_fetch.py          # live probe + update cache
python3 quota_fetch.py --cached # print cached snapshot
```
