#!/usr/bin/env python3
"""Fetch remaining AI service quotas from Claude Code, Codex, and Antigravity CLIs.

Makes no model requests. Caches readings to ~/.cache/quota-meters/snapshot.json
and prints a normalized JSON payload for the GNOME Shell extension and Cinnamon applet.
"""

import argparse
import asyncio
import fcntl
import json
import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "quota-meters"
DEFAULT_CACHE = CACHE_DIR / "snapshot.json"

SESSION_VARIABLES = ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CODEX_THREAD_ID")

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

    for candidate in (home / ".local" / "bin", home / "bin", Path("/usr/local/bin")):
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


_ACTIVE_PROCS = set()


async def _run_command(command, cwd, env, timeout=60):
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return b""
    _ACTIVE_PROCS.add(proc.pid)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        if isinstance(sys.exc_info()[1], asyncio.CancelledError):
            raise
        return b""
    finally:
        _ACTIVE_PROCS.discard(proc.pid)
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


def _record_resets(meta, count, details=None):
    if count and count > 0:
        meta["resets_available"] = int(count)
        meta["reset_credits"] = f"{int(count)} reset available" if int(count) == 1 else f"{int(count)} resets available"
        if details:
            meta["reset_details"] = list(details)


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


def _find_cli(name, env):
    binary = shutil.which(name, path=env["PATH"])
    if not binary:
        raise FileNotFoundError(f"{name} CLI not found")
    return binary


async def _probe_claude(cwd, env):
    binary = _find_cli("claude", env)
    usage_out, auth_out = await asyncio.gather(
        _run_command([binary, "-p", "/usage", "--output-format", "json"], cwd, env, timeout=60),
        _run_command([binary, "auth", "status"], cwd, env, timeout=15),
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
        ):
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                return {}
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == 2:
                return message.get("result") or {}

    _ACTIVE_PROCS.add(proc.pid)
    try:
        result = await asyncio.wait_for(_exchange(), timeout=30)
    except (asyncio.TimeoutError, OSError):
        result = {}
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


async def _probe_gemini(cwd, env):
    binary = _find_cli("agy", env)
    out = await _run_command([binary, "usage", "--output-format", "json"], cwd, env, timeout=60)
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


async def probe_all(cwd):
    env = _build_env()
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
        entry = {
            "id": sid,
            "name": name,
            "harness": harness,
            "bars": build_bars(windows, resets),
            "read": iso_local(now),
            "read_epoch": now,
            "error": None,
        }
        if meta:
            entry["meta"] = meta
        results[sid] = entry
    return results


def read_cache(cache_path):
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def refresh_and_save(cache_path):
    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fresh = asyncio.run(probe_all(str(Path.home())))

    lock_path = cache_path.with_suffix(".lock")
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        old = read_cache(cache_path) or {}
        old_services = {s["id"]: s for s in (old.get("services") or []) if isinstance(s, dict) and "id" in s}

        merged_services = []
        for sid, name, harness, _ in SERVICE_SPECS:
            new_entry = fresh.get(sid)
            prev_entry = old_services.get(sid)
            # Keep previous readings for transient failures, but clear them on uninstall.
            if new_entry and (new_entry.get("bars") or new_entry.get("cli_missing")):
                merged_services.append(new_entry)
            elif prev_entry and prev_entry.get("bars"):
                kept = dict(prev_entry)
                if new_entry and new_entry.get("error"):
                    kept["error"] = new_entry["error"]
                    kept["attempt"] = new_entry.get("attempt")
                    kept["attempt_epoch"] = new_entry.get("attempt_epoch")
                merged_services.append(kept)
            elif new_entry:
                merged_services.append(new_entry)
            else:
                merged_services.append({"id": sid, "name": name, "harness": harness, "bars": [], "error": "unavailable"})

        now = time.time()
        good_epochs = [s["read_epoch"] for s in merged_services if s.get("bars") and s.get("read_epoch")]
        last_good = max(good_epochs) if good_epochs else None
        payload = {
            "read": iso_local(last_good) if last_good else None,
            "read_epoch": last_good,
            "attempt": iso_local(now),
            "attempt_epoch": now,
            "services": merged_services,
        }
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
    args = parser.parse_args()

    if args.cached:
        data = read_cache(args.cache) or {"read": None, "read_epoch": None, "services": []}
        print(json.dumps(data))
        return 0

    if args.max_age is not None:
        cached = read_cache(args.cache)
        if cached and cached.get("read_epoch") and (time.time() - cached["read_epoch"]) <= args.max_age:
            print(json.dumps(cached))
            return 0

    data = refresh_and_save(args.cache)
    print(json.dumps(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
