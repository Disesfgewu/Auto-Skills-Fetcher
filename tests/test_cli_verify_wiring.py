import contextlib
import io
import os
import subprocess
import tempfile
import unittest

from auto_skills_fetcher import cli


class CliVerifyWiringTest(unittest.TestCase):
    def test_verify_subcommand_registered(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            cli.main(["verify", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("gate", out.getvalue())

    def test_verify_status_json_in_fresh_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            prev = os.getcwd()
            try:
                os.chdir(tmp)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = cli.main(["verify", "status", "--json"])
            finally:
                os.chdir(prev)
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue().strip(), "[]")


if __name__ == "__main__":
    unittest.main()
