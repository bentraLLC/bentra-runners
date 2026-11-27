"""Image-provided tool versions are linked into a job's own directories."""
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import image_tools  # noqa: E402


class LinkEntriesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.source = self.root / "image"
        for version in ("1.5.5", "1.6.0"):
            (self.source / version).mkdir(parents=True)
            (self.source / version / "terraform").write_text("binary")
        (self.source / ".lock").write_text("")
        self.target = self.root / "home" / "versions"

    def test_links_each_entry_once(self):
        self.assertEqual(image_tools.link_entries(self.source, self.target), 2)
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ["1.5.5", "1.6.0"])
        self.assertFalse((self.target / "1.5.5").is_symlink())
        self.assertEqual(os.readlink(self.target / "1.5.5" / "terraform"),
                         str(self.source / "1.5.5" / "terraform"))
        self.assertEqual(image_tools.link_entries(self.source, self.target), 0)

    def test_an_existing_entry_is_left_alone(self):
        (self.target / "1.5.5").mkdir(parents=True)
        self.assertEqual(image_tools.link_entries(self.source, self.target), 1)
        self.assertEqual(list((self.target / "1.5.5").iterdir()), [])

    def test_missing_source_and_same_directory(self):
        self.assertEqual(image_tools.link_entries(self.root / "nope", self.target), 0)
        self.assertEqual(image_tools.link_entries(self.source, self.source), 0)

    def test_unwritable_target_is_skipped(self):
        blocked = self.root / "file"
        blocked.write_text("")
        self.assertEqual(image_tools.link_entries(self.source, blocked / "versions"), 0)

    def test_pairs_follow_the_environment(self):
        env = {"HOME": "/home/runner", "TFENV_CONFIG_DIR": "/home/runner/.tfenv"}
        self.assertEqual(image_tools._pairs(env), [
            (Path("/opt/tfenv/versions"), Path("/home/runner/.tfenv/versions")),
        ])
        both = {**env, "TOFUENV_CONFIG_DIR": "/home/runner/.tofuenv"}
        self.assertEqual(image_tools.link_image_tools({}), 0)
        self.assertEqual(len(image_tools._pairs(both)), 2)
        self.assertEqual(image_tools._pairs({}), [])


if __name__ == "__main__":
    unittest.main()


class DefaultVersionTests(unittest.TestCase):
    """Plain `terraform` / `tofu` (no version asked for) needs the image's default in the
    job's own config directory, or tfenv reports that no version is selected."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.image = self.root / "image"
        (self.image / "versions" / "1.5.5").mkdir(parents=True)
        (self.image / "version").write_text("1.5.5\n")
        self.config = self.root / "home" / ".tfenv"

    def link(self):
        with unittest.mock.patch.object(image_tools, "IMAGE_TFENV_DIR", str(self.image)), \
                unittest.mock.patch.object(image_tools, "IMAGE_TOFUENV_DIR", "/nonexistent"):
            image_tools.link_image_tools({"TFENV_CONFIG_DIR": str(self.config)})

    def test_the_image_default_is_selected_in_a_fresh_config_directory(self):
        self.link()
        self.assertEqual((self.config / "version").read_text(), "1.5.5\n")
        self.assertTrue((self.config / "versions" / "1.5.5").is_dir())

    def test_a_version_the_job_already_selected_is_kept(self):
        self.config.mkdir(parents=True)
        (self.config / "version").write_text("1.9.8\n")
        self.link()
        self.assertEqual((self.config / "version").read_text(), "1.9.8\n")
