from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from auto_skills_fetcher import cli
from auto_skills_fetcher.trends.store import TrendScore, TrendStore

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class TrendsParsingTests(unittest.TestCase):
    def setUp(self):
        self.parser = cli.build_parser()

    def test_scan_defaults_and_options(self):
        a = self.parser.parse_args(["trends", "scan"])
        self.assertIs(a.func, cli._cmd_trends_scan)
        self.assertEqual((a.top_n, a.days, a.json), (40, 30, False))
        a = self.parser.parse_args(["trends", "scan", "--top-n", "5", "--days", "7", "--json"])
        self.assertEqual((a.top_n, a.days, a.json), (5, 7, True))

    def test_db_after_subcommand_overrides_global(self):
        # The launchd plist uses: python -m auto_skills_fetcher.cli trends scan --db <db>
        a = self.parser.parse_args(["trends", "scan", "--db", "/x/plist.sqlite"])
        self.assertEqual(cli._trends_db(a), "/x/plist.sqlite")
        a = self.parser.parse_args(["--db", "/x/global.sqlite", "trends", "scan"])
        self.assertIsNone(a.trends_db)
        self.assertEqual(cli._trends_db(a), "/x/global.sqlite")
        a = self.parser.parse_args(["--db", "/x/global.sqlite", "trends", "top", "--db", "/x/sub.sqlite"])
        self.assertEqual(cli._trends_db(a), "/x/sub.sqlite")

    def test_top_schedule_backtest_parsing(self):
        a = self.parser.parse_args(["trends", "top"])
        self.assertEqual((a.label, a.limit, a.json), (None, 20, False))
        a = self.parser.parse_args(["trends", "top", "--label", "rising", "--limit", "3", "--json"])
        self.assertEqual((a.label, a.limit, a.json), ("rising", 3, True))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["trends", "top", "--label", "bogus"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["trends", "schedule"])  # --daily is required
        a = self.parser.parse_args(["trends", "schedule", "--daily"])
        self.assertFalse(a.yes)
        a = self.parser.parse_args(["trends", "backtest"])
        self.assertEqual((a.days, a.json), (14, False))
        a = self.parser.parse_args(["trends", "backtest", "--days", "7", "--json"])
        self.assertEqual((a.days, a.json), (7, True))

    def test_plist_command_line_parses(self):
        from auto_skills_fetcher.trends import radar
        import plistlib

        doc = plistlib.loads(radar.schedule_plist("/usr/bin/python3", "/x/r.sqlite").encode())
        argv = doc["ProgramArguments"]
        self.assertEqual(argv[1:3], ["-m", "auto_skills_fetcher.cli"])
        a = self.parser.parse_args(argv[3:])
        self.assertIs(a.func, cli._cmd_trends_scan)
        self.assertEqual(cli._trends_db(a), "/x/r.sqlite")


class TrendsCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.db = Path(self.tmp.name) / "registry.sqlite"
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _plist_path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / "com.skillpack.trends.plist"

    def test_schedule_without_yes_writes_nothing(self):
        with mock.patch("platform.system", return_value="Darwin"), mock.patch("subprocess.run") as run:
            code, out, _ = _run(["trends", "schedule", "--daily", "--db", str(self.db)])
        self.assertEqual(code, 0)
        self.assertIn("com.skillpack.trends", out)
        self.assertIn("<plist", out)
        self.assertIn("Dry run", out)
        self.assertFalse(self._plist_path().exists())
        self.assertFalse((self.home / "Library").exists())
        run.assert_not_called()

    def test_schedule_with_yes_writes_and_loads(self):
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("platform.system", return_value="Darwin"), mock.patch("subprocess.run", return_value=ok) as run:
            code, out, _ = _run(["trends", "schedule", "--daily", "--yes", "--db", str(self.db)])
        self.assertEqual(code, 0)
        self.assertTrue(self._plist_path().is_file())
        self.assertIn(str(self.db.resolve()), self._plist_path().read_text())
        run.assert_called_with(["launchctl", "load", str(self._plist_path())], check=False, capture_output=True, text=True)

    def test_schedule_non_macos_prints_cron(self):
        with mock.patch("platform.system", return_value="Linux"), mock.patch("subprocess.run") as run:
            code, out, _ = _run(["trends", "schedule", "--daily", "--yes", "--db", str(self.db)])
        self.assertEqual(code, 0)
        self.assertIn("0 9 * * *", out)
        self.assertIn("trends scan --db", out)
        self.assertFalse(self._plist_path().exists())
        run.assert_not_called()

    def test_scan_wires_radar_without_network(self):
        score = TrendScore(repo="o/r", hot=3.0, rising=1.5, labels=["rising"], reason="理由", scanned_at=NOW)
        fake_http, fake_budget = object(), mock.Mock(spent={})
        with mock.patch.object(cli, "_trend_scan_deps", return_value=(fake_http, fake_budget)), \
                mock.patch("auto_skills_fetcher.trends.radar.scan", return_value=[score]) as scan:
            code, out, _ = _run(["trends", "scan", "--db", str(self.db), "--top-n", "7", "--days", "14", "--json"])
        self.assertEqual(code, 0)
        args, kwargs = scan.call_args
        self.assertEqual(args[0], str(self.db))
        self.assertIs(kwargs["http_get"], fake_http)
        self.assertIs(kwargs["budget"], fake_budget)
        self.assertEqual((kwargs["top_n"], kwargs["days"]), (7, 14))
        data = json.loads(out)
        self.assertEqual(data[0]["repo"], "o/r")
        self.assertEqual(data[0]["labels"], ["rising"])

    def test_top_reads_store(self):
        store = TrendStore(self.db)
        store.upsert_score(TrendScore(repo="a/a", hot=5.0, rising=0.1, labels=["hot"], reason="熱", scanned_at=NOW))
        store.upsert_score(TrendScore(repo="b/b", hot=1.0, rising=2.0, labels=["rising"], reason="升", scanned_at=NOW))
        store.close()
        code, out, _ = _run(["--db", str(self.db), "trends", "top", "--label", "rising", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual([d["repo"] for d in json.loads(out)], ["b/b"])
        code, out, _ = _run(["trends", "top", "--db", str(self.db)])
        self.assertIn("a/a", out)
        self.assertIn("b/b", out)

    def test_top_and_backtest_on_missing_db(self):
        missing = str(Path(self.tmp.name) / "none.sqlite")
        code, out, _ = _run(["trends", "top", "--db", missing, "--json"])
        self.assertEqual((code, json.loads(out)), (0, []))
        code, out, _ = _run(["trends", "backtest", "--db", missing, "--json"])
        self.assertEqual(json.loads(out)["status"], "insufficient")
        self.assertFalse(Path(missing).exists())


class DiscoverUsesIngestTests(unittest.TestCase):
    def test_discover_delegates_to_ingest_repo_skills(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "r.sqlite"
        sources = Path(tmp.name) / "sources.yaml"
        sources.write_text("domain_queries:\n  web:\n    keywords: [react]\n", encoding="utf-8")
        repo_info = {"repo": "o/r", "stars": 10, "velocity_per_day": 1.0, "created_days_ago": 5,
                     "default_branch": "main", "url": "https://github.com/o/r", "days_since_update": 1,
                     "license_spdx": "MIT"}
        crawler = mock.Mock()
        crawler.search_trending_repos.return_value = [repo_info]
        with mock.patch.object(cli, "GitHubCrawler", return_value=crawler), \
                mock.patch.object(cli, "ingest_repo_skills", return_value={"ingested": 2, "blocked": 1}) as ing:
            code, out, _ = _run(["--db", str(db), "--sources-config", str(sources), "discover", "--domain", "web"])
        self.assertEqual(code, 0)
        ing.assert_called_once()
        self.assertEqual(ing.call_args.args[2], repo_info)
        self.assertEqual(ing.call_args.kwargs["domain"], "web")
        self.assertIn("2 safe candidate(s) indexed, 1 quarantined", out)


if __name__ == "__main__":
    unittest.main()
