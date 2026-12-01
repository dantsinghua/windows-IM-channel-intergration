"""Install and verify the WinAgent package in an offline embedded Python tree."""

import argparse
import importlib
import shutil
import sys
import tempfile
from pathlib import Path, PureWindowsPath


PACKAGE = "qtrade_winagent"
SOURCE = Path(__file__).resolve().parents[1] / "src" / PACKAGE
REQUIRED = {"__init__.py", "main_svc.py", "main_user.py", "schema_winagent.sql"}


def inventory(root):
    return {path.relative_to(root).as_posix(): path for path in root.rglob("*") if path.is_file()}


def expected_sources():
    sources = {name: path for name, path in inventory(SOURCE).items()
               if "__pycache__" not in path.parts and path.suffix in {".py", ".sql"}}
    if not REQUIRED <= sources.keys() or any(path.is_symlink() for path in sources.values()):
        raise ValueError("The WinAgent build source is incomplete or linked")
    return sources


def runtime_package(runtime):
    if not (runtime / "python.exe").is_file():
        raise ValueError("Embedded Python executable is missing")
    paths = (runtime / "python312._pth").read_text(encoding="ascii").splitlines()
    paths = [PureWindowsPath(line.strip()) for line in paths
             if line.strip() and not line.lstrip().startswith("#") and line.strip() != "import site"]
    if (PureWindowsPath("site-packages") not in paths
            or any(path.anchor or ".." in path.parts or not runtime.joinpath(*path.parts).exists()
                   for path in paths)):
        raise ValueError("Embedded Python search paths must exist within the runtime")
    return runtime / "site-packages" / PACKAGE


def verify_files(package, expected):
    actual = inventory(package)
    if actual.keys() != expected.keys():
        raise ValueError("Embedded WinAgent files do not match the build source inventory")
    for name, source in expected.items():
        if actual[name].is_symlink() or actual[name].read_bytes() != source.read_bytes():
            raise ValueError(f"Embedded WinAgent source differs: {name}")


def install(package, expected):
    if package.exists():
        verify_files(package, expected)
        return
    with tempfile.TemporaryDirectory(prefix="qtrade-winagent-", dir=package.parent) as temporary:
        prepared = Path(temporary) / PACKAGE
        for name, source in expected.items():
            target = prepared / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        verify_files(prepared, expected)
        prepared.rename(package)


def check_imports(runtime, package):
    if Path(sys.executable).resolve() != (runtime / "python.exe").resolve() or sys.version_info[:2] != (3, 12):
        raise ValueError("Run the import check with the packaged Python 3.12 executable")
    for module in (PACKAGE, f"{PACKAGE}.main_svc", f"{PACKAGE}.main_user"):
        __import__(module)
        if Path(sys.modules[module].__file__).resolve().parent != package.resolve():
            raise ValueError(f"WinAgent resolved outside the embedded runtime: {module}")
    database = importlib.import_module(f"{PACKAGE}.db")
    if Path(database.SCHEMA_PATH).resolve() != (package / "schema_winagent.sql").resolve():
        raise ValueError("WinAgent schema resolved outside the embedded runtime")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "check"))
    parser.add_argument("runtime", type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve()
    try:
        package = runtime_package(runtime)
        expected = expected_sources()
        if args.action == "prepare":
            install(package, expected)
        else:
            verify_files(package, expected)
            check_imports(runtime, package)
    except (OSError, ValueError, ImportError) as exc:
        parser.exit(1, f"Embedded WinAgent {args.action} failed: {exc}\n")
    print(f"Embedded WinAgent {args.action} passed ({len(expected)} source files)")


if __name__ == "__main__":
    main()
