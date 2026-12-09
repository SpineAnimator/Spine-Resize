#!/usr/bin/env python3
"""Regression test for the macOS one-click installer entrypoint."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class MacInstallerEntryPointTests(unittest.TestCase):
    def test_install_command_repairs_lost_executable_mode_and_launches_app(self):
        source = Path(__file__).with_name("INSTALL.command")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = root / "INSTALL.command"
            shutil.copy2(source, command)
            executable = root / "macos/SpineMaskInstaller.app/Contents/MacOS/SpineMaskInstaller"
            executable.parent.mkdir(parents=True)
            executable.write_text(
                '#!/bin/sh\nprintf "installer-started" > "$SPINE_MASK_TEST_MARKER"\n',
                encoding="utf-8",
            )
            # GitHub Actions artifact transport can normalize executable files to 0644.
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
