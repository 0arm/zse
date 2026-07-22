import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import main


class SyncExcludeTests(unittest.TestCase):
    def args(self, exclude=None):
        return SimpleNamespace(exclude=exclude)

    def test_rsync_uses_generated_and_project_ignore_rules(self):
        excludes = main._rsync_excludes(self.args("fixtures,*.tmp"))

        self.assertIn("--exclude=target/", excludes)
        self.assertIn("--exclude=build/", excludes)
        self.assertIn("--exclude=*.o", excludes)
        self.assertIn("--exclude=*.rlib", excludes)
        self.assertIn("--exclude=fixtures", excludes)
        self.assertIn("--exclude=*.tmp", excludes)
        self.assertEqual("--filter=:- .gitignore", excludes[-1])

    def test_compiled_binary_scan_ignores_binaries_but_keeps_scripts(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            project = Path(temporary_dir)
            (project / "program").write_bytes(b"\x7fELF\x02\x01\x01\x00")
            (project / "run.sh").write_text("#!/bin/sh\necho ok\n")
            (project / "target").mkdir()
            (project / "target" / "debug-program").write_bytes(
                b"\x7fELF\x02\x01\x01\x00"
            )

            excludes = main._compiled_binary_excludes(project)

        self.assertEqual(["--exclude=/program"], excludes)

    @unittest.skipUnless(shutil.which("rsync"), "rsync is not installed")
    def test_rsync_rules_exclude_generated_and_gitignored_files(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            project = root / "project"
            destination = root / "destination"
            project.mkdir()
            destination.mkdir()
            (project / ".gitignore").write_text("ignored-by-project\n")
            (project / "ignored-by-project").write_text("generated\n")
            (project / "answer.c").write_text(
                "int main(void) { return 0; }\n"
            )
            (project / "answer").write_bytes(b"\x7fELF\x02\x01\x01\x00")
            (project / "target").mkdir()
            (project / "target" / "debug-output").write_text("generated\n")

            subprocess.run(
                [
                    "rsync",
                    "-a",
                    *main._rsync_excludes(self.args(), project),
                    f"{project}/",
                    f"{destination}/",
                ],
                check=True,
            )

            self.assertTrue((destination / "answer.c").exists())
            self.assertFalse((destination / "answer").exists())
            self.assertFalse((destination / "ignored-by-project").exists())
            self.assertFalse((destination / "target").exists())

    def test_legacy_ignore_helper_keeps_defaults_with_custom_rules(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            project = Path(temporary_dir)
            source = project / "answer.c"
            source.write_text("int main(void) { return 0; }\n")
            binary = project / "answer"
            binary.write_bytes(b"\xcf\xfa\xed\xfe\x07\x00\x00\x01")

            self.assertTrue(main.should_ignore(project / "target", self.args()))
            self.assertTrue(main.should_ignore(project / "answer.o", self.args()))
            self.assertTrue(main.should_ignore(binary, self.args()))
            self.assertFalse(main.should_ignore(source, self.args()))
            self.assertTrue(
                main.should_ignore(source, self.args(exclude="answer.c"))
            )
            self.assertTrue(
                main.should_ignore(project / "target", self.args(exclude="answer.c"))
            )


if __name__ == "__main__":
    unittest.main()
