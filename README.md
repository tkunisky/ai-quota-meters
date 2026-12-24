# AI Quota Meters

Show remaining Claude Code, Codex and Antigravity quotas in the desktop panel.

| Distro | Desktop | What gets installed | Source |
| --- | --- | --- | --- |
| Linux Mint 22.1 | Cinnamon 6.4 | Applet on the right side of the first horizontal panel, normally at the bottom | [cinnamon/](cinnamon/) |
| Ubuntu 20.04 | GNOME Shell 3.36 | Extension on the right side of the top bar | [gnome/](gnome/) |

Choose by desktop if you use a different distro. The GNOME extension targets the legacy 3.36 API.

## Install

From this checkout, run the following as your desktop user.

```bash
./install.sh install
```

The installer detects the desktop. If both desktops are installed and you're connected over SSH, specify the target explicitly.

| Desktop | Install | Uninstall |
| --- | --- | --- |
| Cinnamon | `./install.sh install cinnamon` | `./install.sh uninstall cinnamon` |
| GNOME Shell | `./install.sh install gnome` | `./install.sh uninstall gnome` |

Both installations use symlinks, so keep this checkout in place. The installer leaves other installations alone.

### Linux Mint with Cinnamon

The installer links `cinnamon/` into `~/.local/share/cinnamon/applets/` and enables the applet using the system Python and PyGObject. It places the meters at the start of the panel's right-hand group. Running the installer again keeps any position you chose.

After editing JavaScript, reload just the applet with this command.

```bash
gdbus call --session --dest org.Cinnamon --object-path /org/Cinnamon \
  --method org.Cinnamon.ReloadXlet ai-quota-meters@local APPLET
```

### Ubuntu with GNOME Shell

The installer links `gnome/` into `~/.local/share/gnome-shell/extensions/` and asks GNOME Shell to enable it. If you installed an older version, rerun `./install.sh install gnome` to migrate this checkout to the new identifier, `ai-quota-meters@local`.

On X11, if the shell hasn't discovered the extension yet, press Alt+F2, type `r` and press Enter. Then run `gnome-extensions enable ai-quota-meters@local`.

## Reading the meters

- Each bar spans the full panel height. Its fill shows the remaining percentage for one quota window. Longer windows come first, with general limits before model-specific limits.
- A dim icon and solid dark empty bar mean the CLI is missing. A temporary fetch failure keeps the last reading. Readings older than 20 minutes dim.
- Hover over a bar for its percentage, reset time and countdown. An arrow and count show any manual resets available, colored like the bars by the time left to use the earliest one: green over 7 days, yellow-green 3–7 days, amber 1–3 days, light red 6–24 hours, deep red under 6 hours.
- Click for the full breakdown, including Antigravity's secondary pool when available, to toggle **Scan tailnet**, or to refresh manually.
- When **Scan tailnet** is enabled (stored in `~/.config/quota-meters/config.json`), the fetcher discovers online Tailscale peers via `tailscale status --json`, probes reachable machines over non-interactive SSH, and deduplicates subscriptions by account ID and login email. Distinct subscriptions for the same provider appear as separate sets of bars separated by a faint vertical line.

## Shared code and data

Both desktops use [shared/indicator.js](shared/indicator.js), [shared/stylesheet.css](shared/stylesheet.css) and the [same icons](shared/icons/). The desktop folders contain the entry points, metadata and links to those shared files.

[shared/quota_fetch.py](shared/quota_fetch.py) requires Python 3.8+ and checks the installed `claude`, `codex` and `agy` CLIs every five minutes while the meters are running. Sign in to the CLIs you use. The fetcher reads usage without requesting model completions. Claude's `/usage` command does not report limit resets, so for those the fetcher reuses Claude Code's sign-in token (from `~/.claude/.credentials.json`, or the Keychain on macOS) to ask the same usage endpoint the CLI uses. It saves the snapshot to `~/.cache/quota-meters/snapshot.json` by default.

```bash
python3 quota_fetch.py            # Fetch usage and update the cache
python3 quota_fetch.py --tailnet  # Include distinct accounts across online Tailscale peers
python3 quota_fetch.py --cached   # Print the saved snapshot without contacting services
```

Run `python3 -m unittest discover -s tests` for offline checks. They use temporary settings and simulated CLI responses. The Cinnamon installer test needs the Cinnamon settings schema.
