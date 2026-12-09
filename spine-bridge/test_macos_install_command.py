#!/usr/bin/env python3
"""Regression tests for the macOS one-click installer entrypoint."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class MacInstallerEntryPointTests(unittest.TestCase):
    def _run_installer(self, app_relative_path):
        source = Path(__file__).with_name("INSTALL.command")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = root / "INSTALL.command"
            shutil.copy2(source, command)
            executable = root / app_relative_path / "Contents/MacOS/SpineMaskInstaller"
            executable.parent.mkdir(parents=True)
            executable.write_text(
                '#!/bin/sh\nprintf "installer-started" > "$SPINE_MASK_TEST_MARKER"\n',
                encoding="utf-8",
            )
            # GitHub artifact transport can normalize executables to 0644.
            executable.chmod(0o644)
            marker = root / "launched.txt"
            environment = dict(os.environ, SPINE_MASK_TEST_MARKER=str(marker))
            result = subprocess.run(
                ["bash", str(command)],
                capture_output=True,
                text=True,
                env=environment,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(executable.stat().st_mode & 0o111)
            self.assertEqual(marker.read_text(encoding="utf-8"), "installer-started")

    def test_root_app_is_the_one_click_installer(self):
        self._run_installer(Path("SpineMaskInstaller.app"))

    def test_previous_nested_zip_layout_remains_supported(self):
        self._run_installer(Path("macos/SpineMaskInstaller.app"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
