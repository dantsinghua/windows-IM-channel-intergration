"""Resolve source inputs that participate in the installer entry point."""
import re
from pathlib import Path, PureWindowsPath

ENGINE = Path(__file__).resolve().parents[1] / "engine"
INNO = ENGINE / "qtrade-setup-engine.iss"

def read_engine_source(path, **options):
    if path.absolute() != INNO or path.resolve() != INNO:
        raise ValueError("expected the checked-in Inno entry point")
    return _inno(INNO, options, ())

def _inno(path, options, parents):
    if path in parents:
        raise ValueError(f"recursive Inno include: {path.name}")
    result = []
    depth = 0
    for line in path.read_text(**options).splitlines(keepends=True):
        directive = re.match(r"^\s*#\s*(\w+)\b", line)
        token = directive[1].lower() if directive else ""
        if token == "include":
            include = re.fullmatch(r'\s*#include\s+"([^"]+)"\s*', line, re.I)
            if depth or not include:
                raise ValueError("unsupported conditional or computed Inno include")
            name = PureWindowsPath(include[1])
            if name.anchor or ".." in name.parts or name.suffix.lower() != ".inc":
                raise ValueError("invalid Inno include")
            child = path.parent.joinpath(*name.parts).resolve()
            if not child.is_relative_to(ENGINE):
                raise ValueError("Inno include escapes engine directory")
            part = _inno(child, options, (*parents, path))
            result.append(part if not part or part.endswith("\n") else part + "\n")
        else:
            result.append(line)
        if token in {"if", "ifdef", "ifndef", "ifexist", "ifnexist"}:
            depth += 1
        elif token == "endif":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced Inno condition")
    if depth:
        raise ValueError("unbalanced Inno condition")
    return "".join(result)
