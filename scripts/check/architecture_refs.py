"""Check explicit local reference definitions in docs/architecture without importing the app."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path


def _definitions(path: Path) -> set[str]:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    names = set()
    for node in tree.body:
        if isinstance(node, (*functions, ast.ClassDef)):
            names.add(node.name)
        if isinstance(node, ast.ClassDef):
            names.update(
                f"{node.name}.{member.name}"
                for member in node.body
                if isinstance(member, functions)
            )
    return names


def _lines(page: Path) -> Iterator[tuple[int, str]]:
    """The local convention uses single-line definitions outside fenced examples."""
    fence = ""
    for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
        elif line.startswith(("```", "~~~")):
            fence = line[: len(line) - len(line.lstrip(line[0]))]
        else:
            # Inline examples may contain adjacent brackets, e.g. Python indexing.
            yield number, "".join(line.split("`")[::2])


def check_references(root: Path) -> list[str]:
    root = root.resolve()
    directory = root / "docs/architecture"
    if not (directory / "README.md").is_file():
        return ["docs/architecture/README.md: missing architecture index"]

    errors: list[str] = []
    definitions: dict[Path, set[str]] = {}
    for page in sorted(directory.rglob("*.md")):
        declared: set[str] = set()
        used: dict[str, str] = {}
        for number, line in _lines(page):
            where = f"{page.relative_to(root).as_posix()}:{number}"
            label, separator, dest = line.partition("]:")
            if not (separator and label.startswith("[") and "]" not in label):
                # Only the explicit [text][label] form is in scope.
                for fragment in line.split("][")[1:]:
                    key, end, _ = fragment.partition("]")
                    if end and key and " " not in key:
                        used.setdefault(key.casefold(), where)
                continue

            label = label[1:]
            if label.casefold() in declared:
                errors.append(f"{where}: duplicate reference [{label}]")
            declared.add(label.casefold())
            target = (page.parent / dest.strip()).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                errors.append(f"{where}: missing local file for [{label}]: {dest.strip()}")
                continue
            if not label.startswith("py:"):
                continue
            if target.suffix != ".py":
                errors.append(f"{where}: [{label}] needs a Python source file")
                continue
            if target not in definitions:
                try:
                    definitions[target] = _definitions(target)
                except SyntaxError as exc:
                    errors.append(f"{where}: cannot parse {dest.strip()}: {exc}")
                    continue
            if label[3:] not in definitions[target]:
                errors.append(f"{where}: [{label}] not defined in {dest.strip()}")
        for key, where in used.items():
            if key not in declared:
                errors.append(f"{where}: missing reference definition [{key}]")
    return errors
