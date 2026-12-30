"""Editable Python and linked npm installs of this checkout."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest

import bloodbox

ROOT = Path(__file__).resolve().parents[1]


class Packaging(unittest.TestCase):
    def test_versions_agree(self):
        package = json.loads((ROOT / "package.json").read_text())
        self.assertEqual(package["version"], bloodbox.__version__)
        self.assertTrue(package["private"])
        self.assertIn(f"bloodbox {bloodbox.__version__} ", (ROOT / "host/main.blood").read_text())
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        for name in project["tool"]["setuptools"]["packages"]:
            self.assertTrue((ROOT / name / "__init__.py").is_file())
        self.assertTrue(re.fullmatch(r"bloodbox:(\w+)", project["project"]["scripts"]["bloodbox"]))
        self.assertTrue(callable(bloodbox._launch))

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_linked_module_and_command(self):
        with tempfile.TemporaryDirectory() as temp:
            modules = Path(temp, "node_modules")
            (modules / ".bin").mkdir(parents=True)
            (modules / "bloodbox").symlink_to(ROOT)
            (modules / ".bin/bloodbox").symlink_to("../bloodbox/bloodbox")
            Path(temp, "use.mjs").write_text(
                'import {Box} from "bloodbox"\nconst v = await Box.open("alpine")\n'
                'console.log((await v.exec("printf ok")).stdout)\nawait v.close()\n')
            result = subprocess.run(["node", "use.mjs"], cwd=temp, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.stdout, "ok\n", result.stderr)
            result = subprocess.run([modules / ".bin/bloodbox", "run", "alpine", "printf ok"], cwd=temp,
                                    capture_output=True, text=True, timeout=30, env=dict(os.environ))
            self.assertEqual(result.stdout, "ok", result.stderr)


if __name__ == "__main__":
    unittest.main()
