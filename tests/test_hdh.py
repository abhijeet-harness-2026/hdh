import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class HDHTests(unittest.TestCase):
    def test_current_dashboard_is_valid(self):
        result = subprocess.run([
            sys.executable, str(ROOT / "scripts/validate_dashboard.py"),
            str(ROOT / "index.html"), "--dashboard", "hdh",
        ], check=True, capture_output=True, text=True)
        self.assertIn("ALL CHECKS PASSED", result.stdout)

    def test_build_page_entry_point(self):
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            data = temporary / "data.json"
            output = temporary / "index.html"
            data.write_text(json.dumps({
                "generated_at": "2026-12-29",
                "total_commits": 0,
                "total_contributors": 0,
            }))
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/hdh/build_page.py"),
                "--template", str(ROOT / "hdh-dashboard/page.html"),
                "--data", str(data), "--out", str(output),
            ], check=True, capture_output=True, text=True)
            self.assertIn("wrote", result.stdout)
            text = output.read_text()
            self.assertNotIn("__DATA_JSON__", text)
            self.assertIn('"total_commits": 0', text)


if __name__ == "__main__":
    unittest.main()
