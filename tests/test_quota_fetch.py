"""Check quota fetching, account deduplication, and tailnet scanning offline."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import quota_fetch


def _write_exe(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class QuotaTest(unittest.TestCase):
    def test_codex_refresh_failure_and_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "snapshot.json"
            cli = _write_exe(
                Path(tmp) / "codex",
                """#!/bin/sh
[ "$*" = app-server ] || exit 1
read -r init
read -r ready
read -r request
echo '{"id":2,"result":{"rateLimits":{"primary":{"windowDurationMins":300,"usedPercent":25}}}}'
""",
            )

            def codex():
                with patch.object(quota_fetch, "_build_env", return_value={"PATH": tmp}):
                    snapshot = quota_fetch.refresh_and_save(cache, tailnet_enabled=False)
                return next(s for s in snapshot["services"] if s["id"] == "openai")

            reading = codex()
            self.assertEqual(reading["bars"][0]["percent"], 75)
            cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            failed = codex()
            self.assertTrue(failed["error"])
            self.assertEqual(failed["bars"], reading["bars"])
            cli.unlink()
            missing = codex()
            self.assertTrue(missing["cli_missing"])
            self.assertFalse(missing.get("bars"))

    def test_account_extraction_all_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = tmp_path / "snapshot.json"
            _write_exe(
                tmp_path / "claude",
                r"""#!/bin/sh
if [ "$1" = auth ] && [ "$2" = status ]; then
  printf '%s\n' '{"loggedIn":true,"email":"Alice@Example.com","orgId":"ORG-1","orgName":"Alice@Example.com'\''s Organization","planTier":"max_20x"}'
  exit 0
fi
printf '%s\n' '{"result":"Current week (all models): 20% used · resets Jan 15, 4pm (UTC)\nCurrent session: 10% used"}'
""",
            )
            _write_exe(
                tmp_path / "codex",
                """#!/bin/sh
[ "$*" = app-server ] || exit 1
read -r init
read -r ready
read -r req2
read -r req3
# Reply out of order to verify ID routing.
echo '{"id":3,"result":{"userId":"user-1","account":{"email":"work@jhu.edu","workspaceName":"Lab"},"workspaceRouting":{"chatgptAccountId":"ACCT-1"}}}'
echo '{"id":2,"result":{"accountId":"ACCT-1","rateLimits":{"planType":"sci","primary":{"windowDurationMins":10080,"usedPercent":17}}}}'
""",
            )
            _write_exe(
                tmp_path / "agy",
                """#!/bin/sh
if [ "$1" = login ] && [ "$2" = --status ]; then
  echo 'Signed in as alice.g@gmail.com (Google OAuth).'
  exit 0
fi
echo '{"command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":0.95,"reset_time":"2026-12-26T21:52:45Z"}]}]}}}'
""",
            )

            with patch.object(quota_fetch, "_build_env", return_value={"PATH": tmp}):
                snapshot = quota_fetch.refresh_and_save(cache, tailnet_enabled=False)

            by_id = {s["id"]: s for s in snapshot["services"]}
            self.assertEqual(by_id["claude"]["account"]["email"], "alice@example.com")
            self.assertEqual(by_id["claude"]["account"]["id"], "org-1")
            self.assertNotIn("workspace", by_id["claude"]["account"])

            self.assertEqual(by_id["openai"]["account"]["email"], "work@jhu.edu")
            self.assertEqual(by_id["openai"]["account"]["id"], "acct-1")
            self.assertEqual(by_id["openai"]["account"]["workspace"], "Lab")
            self.assertEqual(by_id["openai"]["bars"][0]["percent"], 83.0)

            self.assertEqual(by_id["gemini"]["account"]["email"], "alice.g@gmail.com")
            self.assertEqual(by_id["gemini"]["bars"][0]["percent"], 95.0)

    def test_account_matching_rules(self):
        a1 = quota_fetch._build_account_info("openai", acct_id="ws-1", email="a@example.com")
        a2 = quota_fetch._build_account_info("openai", acct_id="ws-2", email="a@example.com")
        self.assertFalse(quota_fetch._same_account(a1, a2))

        a1_id_only = quota_fetch._build_account_info("openai", acct_id="ws-1")
        self.assertTrue(quota_fetch._same_account(a1, a1_id_only))
        merged = quota_fetch._merge_account_info("openai", a1_id_only, a1)
        self.assertEqual(merged["email"], "a@example.com")
        self.assertEqual(merged["id"], "ws-1")

        c1 = quota_fetch._build_account_info("claude", acct_id="org-1", email="alice@co.com")
        c2 = quota_fetch._build_account_info("claude", acct_id="org-1", email="bob@co.com")
        self.assertFalse(quota_fetch._same_account(c1, c2))

        self.assertFalse(quota_fetch._same_account(None, a1))

    def test_tailnet_scan_deduplicates_and_keeps_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = tmp_path / "snapshot.json"
            config = tmp_path / "config.json"
            config.write_text(json.dumps({"tailnet_scan": True}), encoding="utf-8")

            # Local CLIs: claude (shared), openai (jhu), gemini (shared)
            _write_exe(
                tmp_path / "claude",
                """#!/bin/sh
if [ "$1" = auth ]; then
  echo '{"loggedIn":true,"email":"shared@gmail.com","orgId":"org-shared","planTier":"max_20x"}'
  exit 0
fi
echo '{"result":"Current week (all models): 25% used"}'
""",
            )
            _write_exe(
                tmp_path / "codex",
                """#!/bin/sh
read -r init; read -r ready; read -r r2; read -r r3
echo '{"id":2,"result":{"accountId":"acct-jhu","rateLimits":{"planType":"sci","primary":{"windowDurationMins":10080,"usedPercent":17}}}}'
echo '{"id":3,"result":{"userId":"u-jhu","account":{"email":"me@jhu.edu","workspaceName":"Lab"},"workspaceRouting":{"chatgptAccountId":"acct-jhu"}}}'
""",
            )
            _write_exe(
                tmp_path / "agy",
                """#!/bin/sh
if [ "$1" = login ]; then
  echo 'Signed in as shared.g@gmail.com (Google OAuth).'
  exit 0
fi
echo '{"command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":0.97}]}]}}}'
""",
            )

            ts_payload = {
                "BackendState": "Running",
                "CurrentTailnet": {"MagicDNSEnabled": True},
                "Self": {"ID": "self-1", "DNSName": "laptop-xps.tail.ts.net.", "OS": "linux", "Online": True},
                "Peer": {
                    "k1": {
                        "ID": "peer-1",
                        "DNSName": "desktop-ser5.tail.ts.net.",
                        "OS": "linux",
                        "Online": True,
                        "TailscaleIPs": ["100.84.186.108"],
                    },
                    "k2": {
                        "ID": "peer-2",
                        "DNSName": "desktop-macmini.tail.ts.net.",
                        "OS": "macOS",
                        "Online": True,
                        "TailscaleIPs": ["100.64.237.46"],
                    },
                    "k3": {
                        "ID": "peer-3",
                        "DNSName": "sleeping-box.tail.ts.net.",
                        "OS": "linux",
                        "Online": False,
                        "TailscaleIPs": ["100.64.0.9"],
                    },
                    "k4": {
                        "ID": "peer-4",
                        "DNSName": "my-iphone.tail.ts.net.",
                        "OS": "iOS",
                        "Online": True,
                        "TailscaleIPs": ["100.64.0.10"],
                    },
                    "k5": {
                        "ID": "peer-5",
                        "DNSName": "friend-box.tail.ts.net.",
                        "OS": "linux",
                        "Online": True,
                        "ShareeNode": True,
                        "TailscaleIPs": ["100.64.0.11"],
                    },
                },
            }
            ts_file = tmp_path / "ts.json"
            ts_file.write_text(json.dumps(ts_payload), encoding="utf-8")
            _write_exe(tmp_path / "tailscale", f"#!/bin/sh\ncat '{ts_file}'\n")

            remote_payload = {
                "services": [
                    {
                        "id": "claude",
                        "name": "Anthropic",
                        "harness": "Claude Code",
                        "bars": [{"window": "Current week (all models)", "short": "1w", "percent": 75.0, "hours": 168.0, "specific": 0, "reset": None, "reset_epoch": None}],
                        "read": "2026-12-21T19:00:00-05:00",
                        "read_epoch": 1797898200.0,
                        "error": None,
                        "meta": {"plan": "max 20x"},
                        "account": quota_fetch._build_account_info("claude", acct_id="org-shared", email="shared@gmail.com"),
                    },
                    {
                        "id": "openai",
                        "name": "OpenAI",
                        "harness": "Codex",
                        "bars": [{"window": "7-day window", "short": "1w", "percent": 92.0, "hours": 168.0, "specific": 0, "reset": None, "reset_epoch": None}],
                        "read": "2026-12-21T19:00:00-05:00",
                        "read_epoch": 1797898200.0,
                        "error": None,
                        "meta": {"plan": "pro"},
                        "account": quota_fetch._build_account_info("openai", acct_id="acct-personal", user_id="u-pers", email="personal@gmail.com"),
                    },
                    {
                        "id": "gemini",
                        "name": "Google Gemini",
                        "harness": "Antigravity",
                        "bars": [{"window": "weekly", "short": "1w", "percent": 97.0, "hours": 168.0, "specific": 0, "reset": None, "reset_epoch": None}],
                        "read": "2026-12-21T19:00:00-05:00",
                        "read_epoch": 1797898200.0,
                        "error": None,
                        "account": quota_fetch._build_account_info("gemini", email="shared.g@gmail.com"),
                    },
                ]
            }
            remote_file = tmp_path / "remote.json"
            remote_file.write_text(json.dumps(remote_payload), encoding="utf-8")

            _write_exe(
                tmp_path / "ssh",
                f"""#!/bin/sh
cat >/dev/null
for arg in "$@"; do
  case "$arg" in
    desktop-ser5) cat '{remote_file}'; exit 0 ;;
    desktop-macmini) echo 'ssh: connect to host desktop-macmini port 22: Connection refused' >&2; exit 255 ;;
  esac
done
exit 255
""",
            )

            with patch.object(quota_fetch, "_build_env", return_value={"PATH": f"{tmp}:/usr/bin:/bin"}):
                snap = quota_fetch.refresh_and_save(cache, config_path=config)

            by_id = {s["id"]: s for s in snap["services"]}
            # Claude and Gemini should deduplicate into 1 account across both hosts.
            self.assertEqual(len(by_id["claude"]["accounts"]), 1)
            self.assertEqual(by_id["claude"]["accounts"][0]["hosts"], ["laptop-xps", "desktop-ser5"])
            self.assertEqual(len(by_id["gemini"]["accounts"]), 1)
            self.assertEqual(by_id["gemini"]["accounts"][0]["hosts"], ["laptop-xps", "desktop-ser5"])

            # OpenAI should have 2 distinct accounts: local first, desktop-ser5 second.
            openai_accts = by_id["openai"]["accounts"]
            self.assertEqual(len(openai_accts), 2)
            self.assertEqual(openai_accts[0]["account"]["email"], "me@jhu.edu")
            self.assertEqual(openai_accts[0]["hosts"], ["laptop-xps"])
            self.assertTrue(openai_accts[0]["is_local"])
            self.assertEqual(openai_accts[1]["account"]["email"], "personal@gmail.com")
            self.assertEqual(openai_accts[1]["hosts"], ["desktop-ser5"])
            self.assertFalse(openai_accts[1]["is_local"])
            self.assertEqual(openai_accts[1]["bars"][0]["percent"], 92.0)

            self.assertEqual(snap["tailnet"]["hosts_ok"], ["laptop-xps", "desktop-ser5"])
            failed_hosts = {f["host"]: f["error"] for f in snap["tailnet"]["peers_failed"]}
            self.assertEqual(failed_hosts["desktop-macmini"], "connection refused")
            self.assertEqual(failed_hosts["sleeping-box"], "offline")
            self.assertNotIn("my-iphone", failed_hosts)
            self.assertNotIn("friend-box", failed_hosts)

            # Peer goes offline -> cached remote-only account is preserved with an error.
            ts_payload["Peer"]["k1"]["Online"] = False
            ts_file.write_text(json.dumps(ts_payload), encoding="utf-8")
            with patch.object(quota_fetch, "_build_env", return_value={"PATH": f"{tmp}:/usr/bin:/bin"}):
                snap_offline = quota_fetch.refresh_and_save(cache, config_path=config)
            openai_offline = next(s for s in snap_offline["services"] if s["id"] == "openai")["accounts"]
            self.assertEqual(len(openai_offline), 2)
            self.assertEqual(openai_offline[1]["account"]["email"], "personal@gmail.com")
            self.assertIn("offline", openai_offline[1]["error"])

            # Peer returns with CLI uninstalled -> remote-only account is cleared.
            ts_payload["Peer"]["k1"]["Online"] = True
            ts_file.write_text(json.dumps(ts_payload), encoding="utf-8")
            remote_payload["services"][1] = {
                "id": "openai",
                "name": "OpenAI",
                "harness": "Codex",
                "cli_missing": True,
                "error": "codex CLI not found",
            }
            remote_file.write_text(json.dumps(remote_payload), encoding="utf-8")
            with patch.object(quota_fetch, "_build_env", return_value={"PATH": f"{tmp}:/usr/bin:/bin"}):
                snap_removed = quota_fetch.refresh_and_save(cache, config_path=config)
            openai_removed = next(s for s in snap_removed["services"] if s["id"] == "openai")["accounts"]
            self.assertEqual(len(openai_removed), 1)
            self.assertEqual(openai_removed[0]["account"]["email"], "me@jhu.edu")

            # Turning tailnet scan off never carries over remote-only accounts.
            with patch.object(quota_fetch, "_build_env", return_value={"PATH": f"{tmp}:/usr/bin:/bin"}):
                snap_local = quota_fetch.refresh_and_save(cache, tailnet_enabled=False, config_path=config)
            self.assertFalse(snap_local["tailnet"]["enabled"])
            self.assertEqual(len(next(s for s in snap_local["services"] if s["id"] == "openai")["accounts"]), 1)

    def test_remote_account_shown_when_local_cli_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = tmp_path / "snapshot.json"
            # No local claude/codex/agy binaries at all.
            ts_payload = {
                "BackendState": "Running",
                "CurrentTailnet": {"MagicDNSEnabled": True},
                "Self": {"ID": "self-1", "DNSName": "laptop.tail.ts.net.", "OS": "linux", "Online": True},
                "Peer": {
                    "k1": {
                        "ID": "peer-1",
                        "DNSName": "server.tail.ts.net.",
                        "OS": "linux",
                        "Online": True,
                        "TailscaleIPs": ["100.64.0.2"],
                    }
                },
            }
            ts_file = tmp_path / "ts.json"
            ts_file.write_text(json.dumps(ts_payload), encoding="utf-8")
            _write_exe(tmp_path / "tailscale", f"#!/bin/sh\ncat '{ts_file}'\n")

            remote_payload = {
                "services": [
                    {
                        "id": "claude",
                        "name": "Anthropic",
                        "harness": "Claude Code",
                        "bars": [{"window": "Current week (all models)", "short": "1w", "percent": 60.0, "hours": 168.0, "specific": 0, "reset": None, "reset_epoch": None}],
                        "read": "2026-12-21T19:00:00-05:00",
                        "read_epoch": 1797898200.0,
                        "error": None,
                        "account": quota_fetch._build_account_info("claude", acct_id="org-1", email="a@b.com"),
                    }
                ]
            }
            remote_file = tmp_path / "remote.json"
            remote_file.write_text(json.dumps(remote_payload), encoding="utf-8")
            _write_exe(tmp_path / "ssh", f"#!/bin/sh\ncat >/dev/null\ncat '{remote_file}'\n")

            with patch.object(quota_fetch, "_build_env", return_value={"PATH": f"{tmp}:/usr/bin:/bin"}):
                snap = quota_fetch.refresh_and_save(cache, tailnet_enabled=True)

            by_id = {s["id"]: s for s in snap["services"]}
            self.assertFalse(by_id["claude"].get("cli_missing"))
            self.assertEqual(len(by_id["claude"]["accounts"]), 1)
            self.assertEqual(by_id["claude"]["accounts"][0]["hosts"], ["server"])
            self.assertTrue(by_id["openai"]["cli_missing"])

    def test_agy_file_token_fallback_in_desktop_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = tmp_path / "snapshot.json"
            _write_exe(
                tmp_path / "agy",
                """#!/bin/sh
if [ -z "$SSH_CONNECTION" ]; then
  echo 'Error: not signed in' >&2
  exit 1
fi
if [ "$1" = login ]; then
  echo 'Signed in as ssh-user@gmail.com (Google OAuth).'
  exit 0
fi
echo '{"command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":0.88}]}]}}}'
""",
            )
            with patch.object(quota_fetch, "_build_env", return_value={"PATH": tmp}):
                snap = quota_fetch.refresh_and_save(cache, tailnet_enabled=False)
            gemini = next(s for s in snap["services"] if s["id"] == "gemini")
            self.assertEqual(gemini["bars"][0]["percent"], 88.0)
            self.assertEqual(gemini["account"]["email"], "ssh-user@gmail.com")

    def test_claude_limit_reset_grants(self):
        cedar = {
            "eligible": True,
            "grants": [
                {"type": "full", "resets_left": 1, "usable_now": True, "paused": False,
                 "starts_at": "2026-12-21T19:00:00+00:00", "ends_at": "2026-12-25T07:59:00+00:00"},
                {"type": "full", "resets_left": 1, "ends_at": "2026-12-01T00:00:00+00:00"},
                {"type": "five_hour", "resets_left": 0},
                {"type": "full", "resets_left": 2, "paused": True},
            ],
        }
        now = quota_fetch.parse_epoch("2026-12-24T00:00:00+00:00")
        count, details, expires = quota_fetch._parse_claude_reset_grants(cedar, now=now)
        self.assertEqual(count, 1)
        self.assertEqual(expires, quota_fetch.parse_epoch("2026-12-25T07:59:00+00:00"))
        self.assertEqual(len(details), 1)
        self.assertTrue(details[0].startswith("Full reset, use by "))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "cfg").mkdir()
            (tmp_path / "cfg" / ".credentials.json").write_text(
                json.dumps({"claudeAiOauth": {"accessToken": "tok", "expiresAt": 4102444800000}}), encoding="utf-8"
            )
            _write_exe(
                tmp_path / "claude",
                r"""#!/bin/sh
[ "$1" = --version ] && { echo '9.8.7 (Claude Code)'; exit 0; }
[ "$1" = auth ] && { echo '{"loggedIn":true}'; exit 0; }
printf '%s\n' '{"result":"Current session: 10% used"}'
""",
            )
            seen = {}

            def fake_get(url, headers, timeout=15):
                seen.update(url=url, headers=headers)
                return {"cedar_ember": dict(cedar, grants=cedar["grants"][:1])}

            env = {"PATH": tmp, "CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}
            with patch.object(quota_fetch, "_http_get_json", fake_get):
                _, _, meta, err = quota_fetch.asyncio.run(quota_fetch._probe_claude(tmp, env))
            self.assertIsNone(err)
            self.assertEqual(meta["resets_available"], 1)
            self.assertEqual(meta["reset_expires_epoch"], expires)
            self.assertIn("cedar_ember=1", seen["url"])
            self.assertEqual(seen["headers"]["Authorization"], "Bearer tok")
            self.assertEqual(seen["headers"]["User-Agent"], "claude-cli/9.8.7 (external, cli)")
