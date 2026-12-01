"""Run the Linux guest-script contracts on their native filesystem from Windows pytest."""
from pathlib import Path
import os
import subprocess
import sys

try:
    import pytest
except ModuleNotFoundError as error:
    fallback = Path.home() / ".venvs/qtrade/bin/python"
    if error.name == "pytest" and __name__ == "__main__" and len(sys.argv) == 2 and fallback.is_file():
        os.execv(fallback, [str(fallback), *sys.argv, "--project-venv"])
    raise

GUEST_MODULES = {"test_firstboot_portability.py", "test_install_selftest_portability.py", "test_rootfs_portability.py"}
ROOTFS_GUEST_CASE = ("test_rootfs_identity_archive.py", "test_archive_docker_bootstrap_uses_its_shipped_python")
ROOTFS_ARCHIVE_ENV = "QTRADE_ROOTFS_ARCHIVE"


class GuestCase(pytest.Item):
    def runtest(self):
        interpreter = os.environ.get("QTRADE_TEST_WSL_PYTHON")
        archive = os.environ.get(ROOTFS_ARCHIVE_ENV) if self.path.name == ROOTFS_GUEST_CASE[0] else None
        env = None
        if archive:
            env = os.environ.copy()
            env[ROOTFS_ARCHIVE_ENV] = str(Path(archive).resolve())
            forwards = [entry for entry in env.get("WSLENV", "").split(":")
                        if entry and entry.partition("/")[0].upper() != ROOTFS_ARCHIVE_ENV]
            env["WSLENV"] = ":".join([*forwards, f"{ROOTFS_ARCHIVE_ENV}/p"])
        driver = Path(__file__).resolve().relative_to(self.config.rootpath).as_posix()
        result = subprocess.run(
            ["wsl.exe", "--cd", str(self.config.rootpath), "--exec", interpreter or "python3",
             driver, self.nodeid, *(["--explicit"] if interpreter else [])],
            capture_output=True, timeout=180, env=env,
        )
        if result.returncode == 80:
            if archive:
                pytest.fail("Guest skipped despite an explicit QTRADE_ROOTFS_ARCHIVE.", pytrace=False)
            pytest.skip("Guest pytest reported this case skipped")
        if result.returncode:
            hint = "WSL needs pytest in python3, ~/.venvs/qtrade, or QTRADE_TEST_WSL_PYTHON."
            pytest.fail(f"Guest pytest exited with status {result.returncode}. {hint}", pytrace=False)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    if os.name == "nt":
        for i, item in enumerate(items):
            if item.path.name in GUEST_MODULES or (item.path.name, item.name) == ROOTFS_GUEST_CASE:
                items[i] = GuestCase.from_parent(item.parent, name=item.name)


if __name__ == "__main__":
    class Outcome:
        passed = skipped = 0

        def pytest_runtest_logreport(self, report):
            if report.when == "call" and report.passed:
                self.passed += 1
            if report.skipped:
                self.skipped += 1

    result = Outcome()
    code = pytest.main(["-q", "--tb=no", sys.argv[1]], plugins=[result])
    sys.exit(code or (0 if result.passed == 1 else 80 if result.skipped == 1 else 81))
