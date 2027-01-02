"""Step environment for user-level installs, and the notice for dependency files that
nothing installs (the runner no longer does)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import step_env  # noqa: E402


class UserInstallEnvTests(unittest.TestCase):
    def test_user_bin_dirs_lead_path(self):
        env = step_env.user_install_env({"HOME": "/home/runner", "PATH": "/usr/bin:/bin"})
        self.assertEqual(
            env["PATH"], "/home/runner/.local/bin:/home/runner/.npm-global/bin:/usr/bin:/bin")
        self.assertEqual(env["NPM_CONFIG_PREFIX"], "/home/runner/.npm-global")
        self.assertEqual(env["UV_LINK_MODE"], "copy")

    def test_operator_values_are_kept(self):
        env = step_env.user_install_env({
            "HOME": "/h", "PATH": "/h/.local/bin:/bin", "NPM_CONFIG_PREFIX": "/opt/npm",
            "UV_LINK_MODE": "hardlink",
        })
        self.assertEqual(env["PATH"], "/opt/npm/bin:/h/.local/bin:/bin")
        self.assertEqual(env["NPM_CONFIG_PREFIX"], "/opt/npm")
        self.assertEqual(env["UV_LINK_MODE"], "hardlink")

    def test_no_home_no_changes(self):
        self.assertEqual(step_env.user_install_env({"PATH": "/bin"}), {})


class DependencyNoticeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, text):
        Path(self.dir, name).write_text(text)

    def test_requirements_nothing_installs(self):
        self.write("requirements.txt", "requests==2.32.5\n")
        (notice,) = step_env.uninstalled_dependency_notices(
            self.dir, [{"run": "python main.py"}])
        self.assertIn("requirements.txt is not installed automatically", notice)

    def test_a_step_that_installs_it(self):
        self.write("requirements.txt", "requests==2.32.5\n")
        steps = [{"run": "uv pip install -r requirements.txt"}]
        self.assertEqual(step_env.uninstalled_dependency_notices(self.dir, steps), [])

    def test_comment_only_requirements(self):
        self.write("requirements.txt", "# one per line\n")
        self.assertEqual(
            step_env.uninstalled_dependency_notices(self.dir, [{"run": "x"}]), [])

    def test_package_json(self):
        self.write("package.json", "{}")
        steps = [{"run": "node main.js"}, {"module": {"name": "a"}}, "junk"]
        (notice,) = step_env.uninstalled_dependency_notices(self.dir, steps)
        self.assertIn("package.json", notice)
        self.assertEqual(
            step_env.uninstalled_dependency_notices(self.dir, [{"run": "npm ci"}]), [])

    def test_no_files(self):
        self.assertEqual(step_env.uninstalled_dependency_notices(self.dir, [{"run": "x"}]), [])


@unittest.skipUnless(shutil.which("uv"), "uv is not installed")
class UvInAStepTests(unittest.TestCase):
    """A step makes its own environment with uv, with no network: an empty requirements
    file and whatever Python uv finds."""

    def test_venv_and_install(self):
        work = tempfile.mkdtemp()
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        self.addCleanup(shutil.rmtree, home, True)
        Path(work, "requirements.txt").write_text("# nothing\n")
        env = {"HOME": home, "PATH": os.environ["PATH"], "UV_PYTHON_DOWNLOADS": "never"}
        env.update(step_env.user_install_env(env))
        script = (
            "uv venv --quiet && uv pip install --quiet -r requirements.txt && "
            ".venv/bin/python -c 'import sys; print(sys.prefix)'"
        )
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            cwd=work, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.path.realpath(done.stdout.strip()),
                         os.path.realpath(os.path.join(work, ".venv")))


if __name__ == "__main__":
    unittest.main()
