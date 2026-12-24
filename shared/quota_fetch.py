#!/usr/bin/env python3
"""Fetch remaining AI service quotas from Claude Code, Codex, and Antigravity CLIs.

Makes no model requests. Caches readings to ~/.cache/quota-meters/snapshot.json
and prints a normalized JSON payload for the GNOME Shell extension and Cinnamon applet.
Optionally scans online Tailscale peers over SSH and deduplicates distinct accounts.
"""

import argparse
import asyncio
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "quota-meters"
DEFAULT_CACHE = CACHE_DIR / "snapshot.json"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "quota-meters"
DEFAULT_CONFIG = CONFIG_DIR / "config.json"

# NOTE: Claude limit resets come from an unofficial, undocumented endpoint, found by reading
# strings in the Claude Code binary (2.1.357) rather than from any published API. Only
# Claude/Anthropic accounts use it. It is fragile and may break without notice: the query
# flag `cedar_ember` is an internal code name, and the server reports `eligible: false`
# (ineligible_reason "surface") unless the User-Agent looks like Claude Code's. If resets
# stop showing, check `_fetch_claude_reset_grants` and `_parse_claude_reset_grants` first.
# A failure here only hides the reset badge; the usage bars come from `claude -p /usage`.
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
SESSION_VARIABLES = ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CODEX_THREAD_ID")
REMOTE_STALE_DROP_SEC = 24 * 3600
TAILNET_SSH_CONNECT_TIMEOUT = 5
TAILNET_PEER_TIMEOUT = 75
MOBILE_OSES = frozenset(("ios", "android", "tvos"))

REMOTE_PYTHON_CMD = (
    "sh -c 'for p in python3 /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3; "
    'do command -v "$p" >/dev/null 2>&1 && exec "$p" - --local-only --no-cache; done; exit 127\''
)

# Matches Claude Code /usage lines such as:
# "Current week (all models): 50% used · day 3 of 7 · resets Jan 15, 4pm (UTC)"
USAGE_LINE = re.compile(
    r"^(.+?):\s*(\d+(?:\.\d+)?)% used(?:\s*[·•|]\s*(?!\s|resets\b)[^·•|\n]*)*"
    r"(?:\s*[·•|]\s*resets\s+([^(\n]+?)\s*(?:\(([^)]*)\))?)?\s*$",
    re.MULTILINE,
)


def _semver_key(name):
    parts = re.findall(r"\d+", name)
    return tuple(int(p) for p in parts) if parts else (0,)


def _build_env():
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in SESSION_VARIABLES and not k.startswith("ANTIGRAVITY_")
    }
    home = Path.home()
    extra_dirs = []

    nvm_dir = Path(os.environ.get("NVM_DIR") or (home / ".nvm")) / "versions" / "node"
    if nvm_dir.is_dir():
        node_bins = []
        for entry in sorted(nvm_dir.iterdir(), key=lambda p: _semver_key(p.name), reverse=True):
            bin_dir = entry / "bin"
            if bin_dir.is_dir():
                node_bins.append(bin_dir)
        # Prefer the newest node bin that has codex, then newest overall.
        codex_bins = [b for b in node_bins if (b / "codex").is_file()]
        other_bins = [b for b in node_bins if b not in codex_bins]
        extra_dirs.extend(codex_bins + other_bins)

    for candidate in (
        home / ".local" / "bin",
        home / "bin",
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
        home / ".npm-global" / "bin",
        home / ".bun" / "bin",
        home / ".volta" / "bin",
        home / ".claude" / "local",
        home / ".gemini" / "antigravity-cli" / "bin",
        home / ".local" / "share" / "gme-eval" / "bin",
    ):
        if candidate.is_dir():
            extra_dirs.append(candidate)

    existing = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged = []
    for d in [str(p) for p in extra_dirs] + existing:
        if d not in merged:
            merged.append(d)
    env["PATH"] = os.pathsep.join(merged)
    return env


def iso_local(moment):
    return datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds")


def parse_epoch(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return value / 1000.0 if value > 1e11 else float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 3.8 fromisoformat only accepts 0, 3, or 6 fractional digits.
    text = re.sub(
        r"\.(\d+)([+-]\d\d:\d\d)$",
        lambda m: "." + (m.group(1)[:6].ljust(6, "0")) + m.group(2),
        text,
    )
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def _resolve_tz(zone):
    if not zone:
        return None
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+

        return ZoneInfo(zone)
    except Exception:
        pass
    try:
        from dateutil import tz as dateutil_tz

        resolved = dateutil_tz.gettz(zone)
        if resolved is not None:
            return resolved
    except Exception:
        pass
    return None


def parse_usage_reset(when, zone=None, now=None):
    when = (when or "").strip()
    if not when:
        return None
    tz = _resolve_tz(zone)
    now = now or (datetime.now(tz) if tz else datetime.now().astimezone())
    for form in ("%b %d, %I:%M%p", "%b %d, %I%p", "%b %d", "%I:%M%p", "%I%p"):
        try:
            parsed = datetime.strptime(when, form)
        except ValueError:
            continue
        if form.startswith("%I"):
            moment = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if moment < now - timedelta(minutes=5):
                moment += timedelta(days=1)
        else:
            moment = parsed.replace(year=now.year, tzinfo=now.tzinfo)
            if (now - moment).days > 180:
                moment = moment.replace(year=now.year + 1)
        return moment.timestamp()
    return None


def parse_claude_usage(text, now=None):
    windows, resets = {}, {}
    for name, used, when, zone in USAGE_LINE.findall(text or ""):
        key = name.strip()
        windows[key] = max(0.0, min(100.0, 100.0 - float(used)))
        moment = parse_usage_reset(when, zone, now)
        if moment:
            resets[key] = moment
    return windows, resets


def window_meta(name):
    """Return (short_label, hours, specificity) for sorting and display.

    Sorting is decreasing by time span (hours), then increasing by specificity
    (0 = general, 1 = model-specific), e.g.: 1w general > 1w Fable > 1d > 5h.
    """
    raw = str(name).strip()
    if re.search(r"session", raw, re.IGNORECASE):
        m_scope = re.search(r"\(([^)]+)\)", raw)
        scope = m_scope.group(1).strip() if m_scope and not re.match(r"all\b", m_scope.group(1), re.I) else ""
        return (f"5h {scope}" if scope else "5h", 5.0, 1 if scope else 0)

    m = re.search(r"week(?:ly)?\s*(?:\(([^)]+)\))?", raw, re.IGNORECASE)
    if m:
        raw_scope = (m.group(1) or "").strip()
        scope = raw_scope if raw_scope and not re.match(r"all\b", raw_scope, re.I) else ""
        return (f"1w {scope}" if scope else "1w", 168.0, 1 if scope else 0)

    m = re.match(r"^([\d.]+)[-\s]?days?\b", raw, re.IGNORECASE) or re.match(r"^([\d.]+)d\b", raw, re.IGNORECASE)
    if m:
        d = float(m.group(1))
        label = "1w" if abs(d - 7.0) < 1e-6 else f"{d:g}d"
        return (label, 24.0 * d, 0)

    if re.search(r"\bdaily\b", raw, re.IGNORECASE):
        return ("1d", 24.0, 0)

    m = re.match(r"^([\d.]+)[-\s]?hours?\b", raw, re.IGNORECASE) or re.match(r"^([\d.]+)h\b", raw, re.IGNORECASE)
    if m:
        h = float(m.group(1))
        label = "1d" if abs(h - 24.0) < 1e-6 else f"{h:g}h"
        return (label, h, 0)

    return (raw, 0.0, 1)


def build_bars(windows, resets):
    bars = []
    for name, value in (windows or {}).items():
        if not isinstance(value, (int, float)):
            continue
        short_label, hours, specific = window_meta(name)
        reset_val = (resets or {}).get(name)
        reset_epoch = parse_epoch(reset_val)
        bars.append(
            {
                "window": name,
                "short": short_label,
                "percent": round(max(0.0, min(100.0, float(value))), 1),
                "hours": hours,
                "specific": specific,
                "reset": iso_local(reset_epoch) if reset_epoch else None,
                "reset_epoch": reset_epoch,
            }
        )
    bars.sort(key=lambda b: (-b["hours"], b["specific"], b["window"].lower()))
    return bars


def _json_in(out):
    start = out.find(b"{")
    if start < 0:
        return {}
    text = out[start:].decode("utf-8", errors="replace")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _clean_id(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().lower()
    return text or None


def _clean_email(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().lower()
    return text if "@" in text else None


def _build_account_info(sid, acct_id=None, user_id=None, email=None, workspace=None):
    acct_id = _clean_id(acct_id)
    user_id = _clean_id(user_id)
    email = _clean_email(email)
    workspace = str(workspace).strip() if workspace and not isinstance(workspace, bool) else None
    if not (acct_id or user_id or email or workspace):
        return None

    if acct_id and email:
        key = f"{sid}:{acct_id}:{email}"
    elif acct_id and user_id:
        key = f"{sid}:{acct_id}:{user_id}"
    elif acct_id:
        key = f"{sid}:id:{acct_id}"
    elif email:
        key = f"{sid}:email:{email}"
    elif user_id:
        key = f"{sid}:user:{user_id}"
    else:
        key = None

    label = email or workspace or (acct_id[:8] if acct_id else None) or (user_id[:12] if user_id else None)
    info = {}
    if key:
        info["key"] = key
    if acct_id:
        info["id"] = acct_id
    if user_id:
        info["user_id"] = user_id
    if email:
        info["email"] = email
    if workspace:
        info["workspace"] = workspace
    if label:
        info["label"] = label
    return info


def _same_account(a, b):
    """Return True iff two account identity dicts unambiguously refer to the same subscription."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    id_a, id_b = a.get("id"), b.get("id")
    email_a, email_b = a.get("email"), b.get("email")
    uid_a, uid_b = a.get("user_id"), b.get("user_id")

    if id_a and id_b and id_a != id_b:
        return False
    if email_a and email_b and email_a != email_b:
        return False
    if uid_a and uid_b and uid_a != uid_b:
        return False

    if id_a and id_b and id_a == id_b:
        return True
    if email_a and email_b and email_a == email_b:
        return True
    if uid_a and uid_b and uid_a == uid_b:
        return True
    return False


def _merge_account_info(sid, a, b):
    a = a if isinstance(a, dict) else {}
    b = b if isinstance(b, dict) else {}
    return _build_account_info(
        sid,
        acct_id=a.get("id") or b.get("id"),
        user_id=a.get("user_id") or b.get("user_id"),
        email=a.get("email") or b.get("email"),
        workspace=a.get("workspace") or b.get("workspace"),
    )


_ACTIVE_PROCS = set()


async def _run_command(command, cwd, env, timeout=60, stdin_bytes=None, capture_stderr=False):
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return (b"", b"", -1) if capture_stderr else b""
    _ACTIVE_PROCS.add(proc.pid)
    try:
        out, err = await asyncio.wait_for(proc.communicate(input=stdin_bytes), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        if isinstance(sys.exc_info()[1], asyncio.CancelledError):
            raise
        return (b"", b"timeout", -1) if capture_stderr else b""
    finally:
        _ACTIVE_PROCS.discard(proc.pid)
    if capture_stderr:
        return out, err or b"", proc.returncode
    return out


def _extract_reset_info(value):
    """Return (count, details) for available manual quota resets from int, list, or dict."""
    if value is None or isinstance(value, bool):
        return 0, []
    if isinstance(value, (int, float)):
        return (int(value), []) if value > 0 else (0, [])
    if isinstance(value, list):
        details = []
        for item in value:
            if isinstance(item, dict):
                parts = [f"{k}={v}" for k, v in item.items() if v not in (None, "", False)]
                if parts:
                    details.append(", ".join(parts))
            elif item not in (None, ""):
                details.append(str(item))
        return len(value), details
    if isinstance(value, dict):
        items = value.get("credits") or value.get("items") or []
        item_count, details = _extract_reset_info(items) if isinstance(items, list) else (0, [])
        for k in ("availableCount", "available_count", "available", "count", "remaining"):
            raw = value.get(k)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return (int(raw), details) if raw > 0 else (0, [])
        return item_count, details
    return 0, []


def _record_resets(meta, count, details=None, expires_epoch=None):
    if count and count > 0:
        meta["resets_available"] = int(count)
        meta["reset_credits"] = f"{int(count)} reset available" if int(count) == 1 else f"{int(count)} resets available"
        if details:
            meta["reset_details"] = list(details)
        if expires_epoch:
            meta["reset_expires_epoch"] = expires_epoch
            meta["reset_expires"] = iso_local(expires_epoch)


def _format_claude_plan(auth_payload, result_text):
    if isinstance(auth_payload, dict):
        tier = str(auth_payload.get("planTier") or "").strip()
        if tier:
            return tier.replace("_", " ")
        sub = str(auth_payload.get("subscriptionType") or "").strip()
        if sub:
            return sub.replace("_", " ")
    first_line = next((ln.strip() for ln in (result_text or "").splitlines() if ln.strip()), "")
    if "subscription" in first_line.lower():
        return "subscription"
    return None


def _extract_claude_account(auth_payload):
    if not isinstance(auth_payload, dict) or auth_payload.get("loggedIn") is False:
        return None
    email = _clean_email(auth_payload.get("email"))
    org_id = _clean_id(auth_payload.get("orgId") or auth_payload.get("storedLoginOrganizationUuid"))
    org_name = str(auth_payload.get("orgName") or "").strip() or None
    if org_name and email and org_name.lower() == f"{email}'s organization":
        org_name = None
    return _build_account_info("claude", acct_id=org_id, email=email, workspace=org_name)


def _find_cli(name, env):
    binary = shutil.which(name, path=env["PATH"])
    if not binary:
        raise FileNotFoundError(f"{name} CLI not found")
    return binary


async def _claude_oauth_token(cwd, env):
    """Return the Claude Code OAuth access token, or None if it is missing or expired."""
    config_dir = env.get("CLAUDE_CONFIG_DIR") or (str(Path(env["HOME"]) / ".claude") if env.get("HOME") else None)
    creds = {}
    if config_dir:
        try:
            creds = json.loads((Path(config_dir) / ".credentials.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            creds = {}
    if not creds and sys.platform == "darwin":
        out = await _run_command(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"], cwd, env, timeout=10
        )
        creds = _json_in(out)
    oauth = creds.get("claudeAiOauth") if isinstance(creds, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        return None
    expires = parse_epoch(oauth.get("expiresAt"))
    if expires and expires < time.time() + 60:
        return None
    return str(oauth["accessToken"])


def _http_get_json(url, headers, timeout=15):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _format_grant_deadline(epoch):
    return datetime.fromtimestamp(epoch).strftime("%a %b %d, %I:%M %p").replace(" 0", " ")


def _parse_claude_reset_grants(cedar, now=None):
    """Return (count, details, earliest expiry epoch) for limit resets held, from the cedar_ember object."""
    now = time.time() if now is None else now
    count, details, earliest = 0, [], None
    for grant in cedar.get("grants") or []:
        if not isinstance(grant, dict) or grant.get("paused"):
            continue
        left = grant.get("resets_left")
        if isinstance(left, bool) or not isinstance(left, (int, float)) or left <= 0:
            continue
        starts, ends = parse_epoch(grant.get("starts_at")), parse_epoch(grant.get("ends_at"))
        if (starts and starts > now) or (ends and ends <= now):
            continue
        count += int(left)
        kind = {"full": "Full", "five_hour": "5-hour"}.get(grant.get("type"), "Limit")
        line = f"{kind} reset" if int(left) == 1 else f"{int(left)} {kind.lower()} resets"
        if ends:
            line += f", use by {_format_grant_deadline(ends)}"
            earliest = ends if earliest is None else min(earliest, ends)
        if grant.get("use_requires_limit") and not grant.get("usable_now"):
            line += " (once at a limit)"
        details.append(line)
    return count, details, earliest


async def _fetch_claude_reset_grants(cwd, env, version_out):
    """Ask the usage endpoint for limit resets, which `claude -p /usage` does not request.

    NOTE: unofficial and fragile; see the note above CLAUDE_USAGE_URL. Returns None on any
    failure so that the caller falls back to the old reset heuristics.
    """
    token = await _claude_oauth_token(cwd, env)
    if not token:
        return None
    m = re.search(rb"\d+\.\d+\.\d+", version_out or b"")
    agent = f"claude-cli/{m.group(0).decode()} (external, cli)" if m else "claude-cli (external, cli)"
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json",
        "User-Agent": agent,
    }
    loop = asyncio.get_event_loop()
    try:
        body = await loop.run_in_executor(None, _http_get_json, CLAUDE_USAGE_URL, headers)
    except (OSError, ValueError):
        return None
    cedar = body.get("cedar_ember") if isinstance(body, dict) else None
    if not isinstance(cedar, dict) or not cedar.get("eligible"):
        return None
    return _parse_claude_reset_grants(cedar)


async def _probe_claude(cwd, env):
    binary = _find_cli("claude", env)
    usage_out, auth_out, version_out = await asyncio.gather(
        _run_command([binary, "-p", "/usage", "--output-format", "json"], cwd, env, timeout=60),
        _run_command([binary, "auth", "status"], cwd, env, timeout=15),
        _run_command([binary, "--version"], cwd, env, timeout=15),
    )
    payload = _json_in(usage_out)
    result_text = str(payload.get("result") or "")
    windows, resets = parse_claude_usage(result_text)
    if not windows:
        return None, None, None, "no reading from claude /usage"
    meta = {}
    auth_payload = _json_in(auth_out)
    plan = _format_claude_plan(auth_payload, result_text)
    if plan:
        meta["plan"] = plan
    account = _extract_claude_account(auth_payload)
    if account:
        meta["_account"] = account
    grants = await _fetch_claude_reset_grants(cwd, env, version_out)
    if grants is not None:
        _record_resets(meta, *grants)
        return windows, resets, meta, None
    usage_obj = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    for source in (payload, usage_obj):
        for key in ("reset_credits", "resets_available", "usage_resets", "rateLimitResetCredits"):
            rc, rdetails = _extract_reset_info(source.get(key))
            if rc > 0:
                _record_resets(meta, rc, rdetails)
                break
        if meta.get("resets_available"):
            break
    if not meta.get("resets_available"):
        m_reset = re.search(
            r"(?:reset\s+credits?\s*[:\-]\s*(\d+)|\b(\d+)\s+(?:usage\s+)?resets?\s+available\b)",
            result_text,
            re.IGNORECASE,
        )
        if m_reset:
            rc = int(m_reset.group(1) or m_reset.group(2))
            _record_resets(meta, rc)
    return windows, resets, meta, None


async def _probe_codex(cwd, env):
    binary = _find_cli("codex", env)
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "app-server",
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=32 * 1024 * 1024,
        )
    except OSError as exc:
        return None, None, None, f"codex failed: {exc}"

    async def _exchange():
        for message in (
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "quota-meters", "version": "1"}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/rateLimits/read", "params": {}},
            {"id": 3, "method": "account/read", "params": {}},
        ):
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        await proc.stdin.drain()
        rl_result = None
        acct_result = None
        got_rl = False
        got_acct = False
        while not (got_rl and got_acct):
            try:
                if got_rl:
                    # Wait briefly for account/read in case an older codex ignores it.
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=2.0)
                else:
                    line = await proc.stdout.readline()
            except asyncio.TimeoutError:
                break
            if not line:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            mid = message.get("id")
            if mid == 2:
                rl_result = message.get("result") or {}
                got_rl = True
            elif mid == 3:
                acct_result = message.get("result") or {}
                got_acct = True
        return rl_result or {}, acct_result or {}

    _ACTIVE_PROCS.add(proc.pid)
    try:
        result, acct_result = await asyncio.wait_for(_exchange(), timeout=30)
    except (asyncio.TimeoutError, OSError):
        result, acct_result = {}, {}
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        _ACTIVE_PROCS.discard(proc.pid)

    bucket = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    windows, resets = {}, {}
    for key in ("primary", "secondary"):
        win = bucket.get(key)
        if not isinstance(win, dict):
            continue
        used = win.get("usedPercent")
        if not isinstance(used, (int, float)):
            continue
        mins = win.get("windowDurationMins")
        if mins:
            wname = f"{mins / 1440:g}-day window" if mins >= 1440 else f"{mins / 60:g}-hour window"
        else:
            wname = key
        windows[wname] = max(0.0, min(100.0, 100.0 - float(used)))
        when = parse_epoch(win.get("resetsAt"))
        if when:
            resets[wname] = when

    if not windows:
        if proc.returncode and proc.returncode > 0:
            return None, None, None, f"codex app-server exited with status {proc.returncode}"
        return None, None, None, "no reading from codex app-server"
    meta = {}
    if bucket.get("planType"):
        meta["plan"] = str(bucket["planType"])
    credits = bucket.get("credits") or {}
    if credits.get("unlimited"):
        meta["credits"] = "Unlimited credits"
    elif credits.get("hasCredits") and credits.get("balance") is not None:
        meta["credits"] = f"Credits: {credits['balance']}"
    rc, rdetails = _extract_reset_info(result.get("rateLimitResetCredits"))
    if rc > 0:
        _record_resets(meta, rc, rdetails)

    acct_obj = acct_result.get("account") if isinstance(acct_result.get("account"), dict) else {}
    routing = acct_result.get("workspaceRouting") if isinstance(acct_result.get("workspaceRouting"), dict) else {}
    account = _build_account_info(
        "openai",
        acct_id=routing.get("chatgptAccountId") or result.get("accountId"),
        user_id=acct_result.get("userId"),
        email=acct_obj.get("email"),
        workspace=acct_obj.get("workspaceName"),
    )
    if account:
        meta["_account"] = account
    return windows, resets, meta, None


def _antigravity_family(report, family):
    groups = (((report or {}).get("command") or {}).get("data") or {}).get("groups") or []
    windows, resets = {}, {}
    desc = None
    for group in groups:
        if family not in str(group.get("name", "")):
            continue
        if not desc and group.get("description"):
            desc = str(group["description"])
        for bucket in group.get("buckets") or []:
            wname = str(bucket.get("window") or bucket.get("id") or "window")
            frac = bucket.get("remaining_fraction")
            if isinstance(frac, (int, float)):
                windows[wname] = max(0.0, min(100.0, 100.0 * float(frac)))
            when = parse_epoch(bucket.get("reset_time"))
            if when:
                resets[wname] = when
    return windows, resets, desc


def _parse_agy_login_status(text):
    text = (text or "").strip()
    if not text:
        return None, None
    m = re.search(r"signed\s+in\s+as\s+([^\s()]+)", text, re.IGNORECASE)
    if m:
        ident = m.group(1).rstrip(".,;:")
        if "@" in ident:
            return _clean_email(ident), None
        return None, _clean_id(ident)
    m_email = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    if m_email:
        return _clean_email(m_email.group(0)), None
    return None, None


async def _probe_gemini(cwd, env):
    binary = _find_cli("agy", env)
    out, status_out = await asyncio.gather(
        _run_command([binary, "usage", "--output-format", "json"], cwd, env, timeout=60),
        _run_command([binary, "login", "--status"], cwd, env, timeout=15),
    )
    report = _json_in(out)
    windows, resets, _ = _antigravity_family(report, "Gemini")
    # If the user signed into agy over SSH, its OAuth token lives in file storage
    # rather than the desktop keyring; retry with SSH_CONNECTION set to read it.
    if not windows and "SSH_CONNECTION" not in env and "SSH_CLIENT" not in env:
        file_env = dict(env)
        file_env["SSH_CONNECTION"] = "1"
        out, status_out = await asyncio.gather(
            _run_command([binary, "usage", "--output-format", "json"], cwd, file_env, timeout=60),
            _run_command([binary, "login", "--status"], cwd, file_env, timeout=15),
        )
        report = _json_in(out)
        windows, resets, _ = _antigravity_family(report, "Gemini")
    if not windows:
        return None, None, None, "no reading from agy usage"
    meta = {}
    cmd_data = ((report or {}).get("command") or {}).get("data") or {}
    for field in ("plan", "tier", "planType", "plan_name", "tier_name"):
        val = cmd_data.get(field)
        if isinstance(val, str) and val.strip():
            meta["plan"] = val.strip()
            break
    email, user_id = _parse_agy_login_status(status_out.decode("utf-8", errors="replace"))
    acct_id = None
    for field in ("account_id", "accountId", "org_id", "orgId"):
        if cmd_data.get(field):
            acct_id = cmd_data.get(field)
            break
    if not email:
        email = _clean_email(cmd_data.get("email"))
    if not user_id:
        user_id = _clean_id(cmd_data.get("user_id") or cmd_data.get("userId"))
    account = _build_account_info("gemini", acct_id=acct_id, user_id=user_id, email=email)
    if account:
        meta["_account"] = account

    gemini_groups = [
        g for g in (cmd_data.get("groups") or [])
        if isinstance(g, dict) and "Gemini" in str(g.get("name", ""))
    ]
    for source in [cmd_data] + gemini_groups:
        for key in ("reset_credits", "resets_available", "usage_resets", "rateLimitResetCredits"):
            rc, rdetails = _extract_reset_info(source.get(key))
            if rc > 0:
                _record_resets(meta, rc, rdetails)
                break
        if meta.get("resets_available"):
            break
    other_w, other_r, _ = _antigravity_family(report, "Claude")
    if other_w:
        meta["secondary_label"] = "Claude & GPT (via Antigravity)"
        meta["secondary_bars"] = build_bars(other_w, other_r)
    return windows, resets, meta, None


SERVICE_SPECS = (
    ("claude", "Anthropic", "Claude Code", _probe_claude),
    ("openai", "OpenAI", "Codex", _probe_codex),
    ("gemini", "Google Gemini", "Antigravity", _probe_gemini),
)


def _local_hostname():
    return (socket.gethostname() or "localhost").split(".")[0]


def _tailscale_short_name(node):
    if not isinstance(node, dict):
        return None
    dns_name = str(node.get("DNSName") or "").rstrip(".")
    if dns_name:
        return dns_name.split(".")[0]
    host_name = str(node.get("HostName") or "").strip()
    return host_name or None


def _find_tailscale(env):
    binary = shutil.which("tailscale", path=env["PATH"])
    if binary:
        return binary
    mac_bin = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
    if mac_bin.is_file() and os.access(mac_bin, os.X_OK):
        return str(mac_bin)
    return None


async def _discover_tailnet(env):
    """Return (local_host, online_peers, offline_hosts, known_hosts, error)."""
    fallback_host = _local_hostname()
    ts_bin = _find_tailscale(env)
    if not ts_bin:
        return fallback_host, [], set(), {fallback_host}, "tailscale CLI not found"

    out, err, rc = await _run_command(
        [ts_bin, "status", "--json"],
        str(Path.home()),
        env,
        timeout=5,
        capture_stderr=True,
    )
    if rc != 0 or not out:
        msg = (err.decode("utf-8", errors="replace").strip().splitlines() or ["tailscale status failed"])[0]
        return fallback_host, [], set(), {fallback_host}, msg

    data = _json_in(out)
    if not data:
        return fallback_host, [], set(), {fallback_host}, "invalid tailscale status JSON"
    if data.get("BackendState") != "Running":
        state = data.get("BackendState") or "stopped"
        return fallback_host, [], set(), {fallback_host}, f"Tailscale is {state}"

    self_info = data.get("Self") or {}
    local_host = _tailscale_short_name(self_info) or fallback_host
    self_id = self_info.get("ID")
    magic_dns = bool((data.get("CurrentTailnet") or {}).get("MagicDNSEnabled"))

    known_hosts = {local_host}
    online_peers = []
    offline_hosts = set()
    seen_hosts = {local_host.lower()}

    for peer in (data.get("Peer") or {}).values():
        if not isinstance(peer, dict):
            continue
        if self_id and peer.get("ID") == self_id:
            continue
        if peer.get("ShareeNode"):
            continue
        host = _tailscale_short_name(peer)
        if not host or host.lower() in seen_hosts:
            continue
        seen_hosts.add(host.lower())
        known_hosts.add(host)

        os_name = str(peer.get("OS") or "").strip().lower()
        if os_name in MOBILE_OSES:
            continue
        if not peer.get("Online"):
            offline_hosts.add(host)
            continue

        dns_name = str(peer.get("DNSName") or "").rstrip(".")
        ips = [ip for ip in (peer.get("TailscaleIPs") or []) if isinstance(ip, str) and ip]
        ipv4 = next((ip for ip in ips if ":" not in ip), None)
        primary_target = host if (magic_dns and dns_name) else (dns_name or ipv4 or host)
        fallback_target = None
        if ipv4 and ipv4 != primary_target:
            fallback_target = ipv4
        elif dns_name and dns_name != primary_target:
            fallback_target = dns_name

        online_peers.append(
            {
                "host": host,
                "target": primary_target,
                "fallback_target": fallback_target,
            }
        )

    online_peers.sort(key=lambda p: p["host"].lower())
    return local_host, online_peers, offline_hosts, known_hosts, None


def _short_ssh_error(stderr_text, returncode):
    low = (stderr_text or "").lower()
    if "connection refused" in low:
        return "connection refused"
    if "permission denied" in low:
        return "permission denied"
    if "timed out" in low or "timeout" in low:
        return "connection timed out"
    if "could not resolve" in low:
        return "could not resolve host"
    if "host key verification failed" in low:
        return "host key verification failed"
    if returncode == 127:
        return "python3 not found"
    lines = [ln.strip() for ln in (stderr_text or "").splitlines() if ln.strip()]
    if lines:
        return lines[-1][:120]
    return f"ssh exited {returncode}"


async def _probe_remote_peer(peer, script_bytes, env):
    ssh_bin = shutil.which("ssh", path=env["PATH"])
    if not ssh_bin:
        return {"host": peer["host"], "ok": False, "error": "ssh not found"}

    targets = [peer["target"]]
    if peer.get("fallback_target"):
        targets.append(peer["fallback_target"])

    last_err = "ssh failed"
    for idx, target in enumerate(targets):
        cmd = [
            ssh_bin,
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={TAILNET_SSH_CONNECT_TIMEOUT}",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=2",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "LogLevel=ERROR",
            "-T",
            target,
            REMOTE_PYTHON_CMD,
        ]
        out, err, rc = await _run_command(
            cmd,
            str(Path.home()),
            env,
            timeout=TAILNET_PEER_TIMEOUT,
            stdin_bytes=script_bytes,
            capture_stderr=True,
        )
        stderr_text = err.decode("utf-8", errors="replace")
        if rc == 0 and out:
            payload = _json_in(out)
            services = payload.get("services")
            if isinstance(services, list):
                by_id = {s["id"]: s for s in services if isinstance(s, dict) and s.get("id")}
                return {"host": peer["host"], "ok": True, "services": by_id}
            last_err = "invalid remote payload"
            break
        last_err = _short_ssh_error(stderr_text, rc)
        # Only fall back to IP/FQDN on name resolution failure.
        if idx == 0 and "could not resolve" in stderr_text.lower() and len(targets) > 1:
            continue
        break

    return {"host": peer["host"], "ok": False, "error": last_err}


async def probe_all(cwd, env=None):
    env = env if env is not None else _build_env()
    tasks = [probe_fn(cwd, env) for _, _, _, probe_fn in SERVICE_SPECS]
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    now = time.time()
    results = {}
    for (sid, name, harness, _), outcome in zip(SERVICE_SPECS, outcomes):
        if isinstance(outcome, BaseException):
            missing = isinstance(outcome, FileNotFoundError)
            results[sid] = {
                "id": sid,
                "name": name,
                "harness": harness,
                "cli_missing": missing,
                "error": str(outcome) if missing else f"{type(outcome).__name__}: {outcome}",
                "attempt_epoch": now,
                "attempt": iso_local(now),
            }
            continue
        windows, resets, meta, err = outcome
        if err or not windows:
            results[sid] = {
                "id": sid,
                "name": name,
                "harness": harness,
                "error": err or "no reading",
                "attempt_epoch": now,
                "attempt": iso_local(now),
            }
            continue
        account = None
        clean_meta = None
        if isinstance(meta, dict):
            clean_meta = dict(meta)
            account = clean_meta.pop("_account", None)
        entry = {
            "id": sid,
            "name": name,
            "harness": harness,
            "bars": build_bars(windows, resets),
            "read": iso_local(now),
            "read_epoch": now,
            "error": None,
        }
        if account:
            entry["account"] = account
        if clean_meta:
            entry["meta"] = clean_meta
        results[sid] = entry
    return results


def read_config(config_path=DEFAULT_CONFIG):
    defaults = {"tailnet_scan": False}
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults["tailnet_scan"] = bool(data.get("tailnet_scan", False))
    except (OSError, ValueError):
        pass
    return defaults


def read_cache(cache_path):
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _account_from_reading(sid, reading, host, is_local):
    account = reading.get("account") if isinstance(reading.get("account"), dict) else None
    key = (account or {}).get("key") or f"{sid}:host:{host.lower()}"
    entry = {
        "key": key,
        "hosts": [host],
        "primary_host": host,
        "is_local": bool(is_local),
        "bars": list(reading.get("bars") or []),
        "read": reading.get("read"),
        "read_epoch": reading.get("read_epoch"),
        "error": reading.get("error"),
    }
    if account:
        entry["account"] = dict(account)
    if reading.get("meta"):
        entry["meta"] = dict(reading["meta"])
    if reading.get("attempt"):
        entry["attempt"] = reading["attempt"]
    if reading.get("attempt_epoch"):
        entry["attempt_epoch"] = reading["attempt_epoch"]
    return entry


def _previous_accounts_for_service(prev_entry, local_host):
    if not isinstance(prev_entry, dict):
        return []
    raw_accounts = prev_entry.get("accounts")
    if isinstance(raw_accounts, list) and raw_accounts:
        out = []
        for item in raw_accounts:
            if not isinstance(item, dict) or not item.get("bars"):
                continue
            copied = dict(item)
            hosts = [str(h) for h in (item.get("hosts") or []) if h]
            if not hosts:
                hosts = [item.get("primary_host") or local_host]
            copied["hosts"] = hosts
            copied["primary_host"] = item.get("primary_host") or hosts[0]
            copied["is_local"] = bool(item.get("is_local", copied["primary_host"] == local_host))
            out.append(copied)
        return out
    if prev_entry.get("bars"):
        return [_account_from_reading(prev_entry.get("id", ""), prev_entry, local_host, is_local=True)]
    return []


def _dedupe_accounts(sid, candidates):
    """Merge duplicate accounts across hosts while preserving local preference."""
    distinct = []
    for cand in candidates:
        matched = None
        for existing in distinct:
            if _same_account(existing.get("account"), cand.get("account")):
                matched = existing
                break
            if (
                not existing.get("account")
                and not cand.get("account")
                and existing.get("primary_host") == cand.get("primary_host")
            ):
                matched = existing
                break

        if matched is None:
            copied = dict(cand)
            copied["hosts"] = list(dict.fromkeys(cand.get("hosts") or [cand["primary_host"]]))
            distinct.append(copied)
            continue

        # Merge host lists with local host first.
        hosts = list(matched.get("hosts") or [])
        for h in (cand.get("hosts") or [cand["primary_host"]]):
            if h not in hosts:
                hosts.append(h)
        if cand.get("is_local") and not matched.get("is_local"):
            matched["is_local"] = True
            local_h = cand["primary_host"]
            hosts = [local_h] + [h for h in hosts if h != local_h]
            matched["primary_host"] = local_h
        matched["hosts"] = hosts

        merged_acct = _merge_account_info(sid, matched.get("account"), cand.get("account"))
        if merged_acct:
            matched["account"] = merged_acct
            if merged_acct.get("key"):
                matched["key"] = merged_acct["key"]

        # Upgrade a carried-over errored reading if the duplicate host returned a fresh reading.
        matched_has_err = bool(matched.get("error"))
        cand_has_err = bool(cand.get("error"))
        if matched_has_err and not cand_has_err and cand.get("bars"):
            matched["bars"] = list(cand["bars"])
            matched["read"] = cand.get("read")
            matched["read_epoch"] = cand.get("read_epoch")
            matched["error"] = None
            matched.pop("attempt", None)
            matched.pop("attempt_epoch", None)
            if cand.get("meta"):
                matched["meta"] = dict(cand["meta"])

    distinct.sort(
        key=lambda a: (
            not bool(a.get("is_local")),
            str(a.get("primary_host") or "").lower(),
            str((a.get("account") or {}).get("label") or "").lower(),
            str(a.get("key") or "").lower(),
        )
    )
    return distinct


def _merge_service_accounts(
    sid,
    name,
    harness,
    local_host,
    local_reading,
    peer_results,
    offline_hosts,
    known_hosts,
    prev_entry,
    tailnet_enabled,
    now,
):
    prev_accounts = _previous_accounts_for_service(prev_entry, local_host)
    candidates = []

    # 1. Local host
    if local_reading and local_reading.get("bars"):
        candidates.append(_account_from_reading(sid, local_reading, local_host, is_local=True))
    elif local_reading and not local_reading.get("cli_missing"):
        prev_local = next((a for a in prev_accounts if a.get("is_local")), None)
        if prev_local and prev_local.get("bars"):
            kept = dict(prev_local)
            kept["hosts"] = [local_host]
            kept["primary_host"] = local_host
            kept["is_local"] = True
            if local_reading.get("error"):
                kept["error"] = local_reading["error"]
                kept["attempt"] = local_reading.get("attempt")
                kept["attempt_epoch"] = local_reading.get("attempt_epoch")
            candidates.append(kept)

    # 2. Reachable remote peers (when tailnet scanning is enabled)
    reachable_hosts = set()
    unreachable_errors = {h: "offline" for h in offline_hosts}
    if tailnet_enabled:
        for pr in peer_results:
            host = pr["host"]
            if pr.get("ok"):
                reachable_hosts.add(host)
                reading = (pr.get("services") or {}).get(sid)
                if reading and reading.get("bars"):
                    candidates.append(_account_from_reading(sid, reading, host, is_local=False))
                elif reading and not reading.get("cli_missing"):
                    prev_peer = next(
                        (a for a in prev_accounts if not a.get("is_local") and host in (a.get("hosts") or [])),
                        None,
                    )
                    if prev_peer and prev_peer.get("bars"):
                        kept = dict(prev_peer)
                        kept["hosts"] = [host]
                        kept["primary_host"] = host
                        kept["is_local"] = False
                        kept["error"] = f"{host}: {reading.get('error') or 'refresh failed'}"
                        kept["attempt"] = iso_local(now)
                        kept["attempt_epoch"] = now
                        candidates.append(kept)
            else:
                unreachable_errors[host] = pr.get("error") or "unreachable"

        # 3. Preserve recently cached remote-only accounts whose peers are temporarily offline/unreachable
        for prev in prev_accounts:
            if prev.get("is_local") or not prev.get("bars"):
                continue
            prev_hosts = [h for h in (prev.get("hosts") or []) if h != local_host]
            # If any host that owned this account was reached this cycle, trust its fresh report.
            if any(h in reachable_hosts for h in prev_hosts):
                continue
            # Drop peers removed from the tailnet or stale past REMOTE_STALE_DROP_SEC.
            still_known = [h for h in prev_hosts if h in known_hosts]
            if not still_known:
                continue
            read_epoch = prev.get("read_epoch") or 0
            if read_epoch and (now - read_epoch) > REMOTE_STALE_DROP_SEC:
                continue
            kept = dict(prev)
            kept["hosts"] = still_known
            kept["primary_host"] = still_known[0]
            kept["is_local"] = False
            reason = unreachable_errors.get(still_known[0], "unreachable")
            kept["error"] = f"{still_known[0]}: {reason}"
            kept["attempt"] = iso_local(now)
            kept["attempt_epoch"] = now
            candidates.append(kept)

    distinct = _dedupe_accounts(sid, candidates)

    if distinct:
        primary = distinct[0]
        read_epochs = [a["read_epoch"] for a in distinct if a.get("read_epoch")]
        latest_read = max(read_epochs) if read_epochs else primary.get("read_epoch")
        merged = {
            "id": sid,
            "name": name,
            "harness": harness,
            "bars": list(primary["bars"]),
            "read": iso_local(latest_read) if latest_read else primary.get("read"),
            "read_epoch": latest_read,
            "error": primary.get("error"),
            "accounts": distinct,
        }
        if primary.get("account"):
            merged["account"] = dict(primary["account"])
        if primary.get("meta"):
            merged["meta"] = dict(primary["meta"])
        if primary.get("attempt"):
            merged["attempt"] = primary["attempt"]
        if primary.get("attempt_epoch"):
            merged["attempt_epoch"] = primary["attempt_epoch"]
        return merged

    if local_reading:
        empty = dict(local_reading)
        empty["accounts"] = []
        return empty

    return {
        "id": sid,
        "name": name,
        "harness": harness,
        "bars": [],
        "accounts": [],
        "error": "unavailable",
    }


async def _collect_all(cwd, tailnet_enabled):
    env = _build_env()
    local_host = _local_hostname()
    if not tailnet_enabled:
        fresh_local = await probe_all(cwd, env=env)
        return local_host, fresh_local, [], set(), {local_host}, None

    local_task = asyncio.create_task(probe_all(cwd, env=env))
    ts_host, online_peers, offline_hosts, known_hosts, ts_error = await _discover_tailnet(env)
    local_host = ts_host or local_host

    peer_results = []
    if online_peers and not ts_error:
        script_bytes = Path(__file__).read_bytes()
        peer_tasks = [_probe_remote_peer(peer, script_bytes, env) for peer in online_peers]
        peer_results = list(await asyncio.gather(*peer_tasks))

    fresh_local = await local_task
    return local_host, fresh_local, peer_results, offline_hosts, known_hosts, ts_error


def _assemble_payload(
    local_host,
    fresh_local,
    peer_results,
    offline_hosts,
    known_hosts,
    ts_error,
    old_cache,
    tailnet_enabled,
):
    old_services = {
        s["id"]: s for s in ((old_cache or {}).get("services") or []) if isinstance(s, dict) and "id" in s
    }
    now = time.time()

    merged_services = []
    for sid, name, harness, _ in SERVICE_SPECS:
        merged_services.append(
            _merge_service_accounts(
                sid=sid,
                name=name,
                harness=harness,
                local_host=local_host,
                local_reading=fresh_local.get(sid),
                peer_results=peer_results,
                offline_hosts=offline_hosts,
                known_hosts=known_hosts,
                prev_entry=old_services.get(sid),
                tailnet_enabled=tailnet_enabled,
                now=now,
            )
        )

    good_epochs = [s["read_epoch"] for s in merged_services if s.get("bars") and s.get("read_epoch")]
    last_good = max(good_epochs) if good_epochs else None

    tailnet_meta = {
        "enabled": bool(tailnet_enabled),
        "local_host": local_host,
    }
    if tailnet_enabled:
        hosts_ok = [local_host] + [pr["host"] for pr in peer_results if pr.get("ok")]
        peers_failed = [
            {"host": pr["host"], "error": pr.get("error") or "unreachable"}
            for pr in peer_results
            if not pr.get("ok")
        ]
        for h in sorted(offline_hosts, key=str.lower):
            peers_failed.append({"host": h, "error": "offline"})
        tailnet_meta["hosts_ok"] = hosts_ok
        tailnet_meta["peers_failed"] = peers_failed
        if ts_error:
            tailnet_meta["error"] = ts_error

    return {
        "read": iso_local(last_good) if last_good else None,
        "read_epoch": last_good,
        "attempt": iso_local(now),
        "attempt_epoch": now,
        "tailnet": tailnet_meta,
        "services": merged_services,
    }


def refresh_and_save(cache_path, tailnet_enabled=None, config_path=DEFAULT_CONFIG, write_cache=True):
    if tailnet_enabled is None:
        tailnet_enabled = read_config(config_path).get("tailnet_scan", False)

    (
        local_host,
        fresh_local,
        peer_results,
        offline_hosts,
        known_hosts,
        ts_error,
    ) = asyncio.run(_collect_all(str(Path.home()), tailnet_enabled))

    if not write_cache:
        return _assemble_payload(
            local_host,
            fresh_local,
            peer_results,
            offline_hosts,
            known_hosts,
            ts_error,
            old_cache=None,
            tailnet_enabled=tailnet_enabled,
        )

    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_suffix(".lock")
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        old = read_cache(cache_path) or {}
        payload = _assemble_payload(
            local_host,
            fresh_local,
            peer_results,
            offline_hosts,
            known_hosts,
            ts_error,
            old_cache=old,
            tailnet_enabled=tailnet_enabled,
        )
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cache_path)
    return payload


def _handle_term(_signum, _frame):
    for pid in list(_ACTIVE_PROCS):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    os._exit(143)


def main():
    signal.signal(signal.SIGTERM, _handle_term)
    parser = argparse.ArgumentParser(description="Fetch AI CLI quotas for the desktop panel.")
    parser.add_argument("--cached", action="store_true", help="Print cached snapshot without probing CLIs.")
    parser.add_argument("--max-age", type=float, default=None, help="Use cache if fresher than this many seconds.")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="Path to cache JSON file.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to config JSON file.")
    parser.add_argument("--tailnet", action="store_true", help="Force scanning online Tailscale peers.")
    parser.add_argument(
        "--local-only",
        "--no-tailnet",
        dest="local_only",
        action="store_true",
        help="Probe only the local machine without scanning Tailscale peers.",
    )
    parser.add_argument("--no-cache", action="store_true", help="Do not read or write the cache file.")
    args = parser.parse_args()

    if args.cached:
        data = read_cache(args.cache) or {"read": None, "read_epoch": None, "services": []}
        print(json.dumps(data))
        return 0

    if args.local_only:
        tailnet_enabled = False
    elif args.tailnet:
        tailnet_enabled = True
    else:
        tailnet_enabled = read_config(args.config).get("tailnet_scan", False)

    if args.max_age is not None and not args.no_cache:
        cached = read_cache(args.cache)
        cached_tailnet = bool(((cached or {}).get("tailnet") or {}).get("enabled", False))
        if (
            cached
            and cached.get("read_epoch")
            and cached_tailnet == tailnet_enabled
            and (time.time() - cached["read_epoch"]) <= args.max_age
        ):
            print(json.dumps(cached))
            return 0

    data = refresh_and_save(
        args.cache,
        tailnet_enabled=tailnet_enabled,
        config_path=args.config,
        write_cache=not args.no_cache,
    )
    print(json.dumps(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
