"""Check the cache without contacting providers or using real credentials."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import quota_fetch


class QuotaTest(unittest.TestCase):
    def test_codex_refresh_failure_and_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "snapshot.json"
            cli = Path(tmp) / "codex"
            cli.write_text("""#!/bin/sh
[ "$*" = app-server ] || exit 1
read -r init
read -r ready
read -r request
echo '{"id":2,"result":{"rateLimits":{"primary":{"windowDurationMins":300,"usedPercent":25}}}}'
""")
            cli.chmod(0o755)

            def codex():
                with patch.object(quota_fetch, "_build_env", return_value={"PATH": tmp}):
                    snapshot = quota_fetch.refresh_and_save(cache)
                return next(s for s in snapshot["services"] if s["id"] == "openai")

            reading = codex()
            self.assertEqual(reading["bars"][0]["percent"], 75)
            cli.write_text("#!/bin/sh\nexit 1\n")
            failed = codex()
            self.assertTrue(failed["error"])
            self.assertEqual(failed["bars"], reading["bars"])
            cli.unlink()
            missing = codex()
            self.assertTrue(missing["cli_missing"])
            self.assertFalse(missing.get("bars"))
