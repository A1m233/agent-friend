"""Check explicit local reference definitions in docs/architecture without importing the app."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path


def definitions(source: bytes) -> dict[str, ast.AST]:
    tree = ast.parse(source)
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    names: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (*functions, ast.ClassDef)):
            names[node.name] = node
        if isinstance(node, ast.ClassDef):
            names.update(
                (f"{node.name}.{member.name}", member)
                for member in node.body
                if isinstance(member, functions)
            )
    return names


@dataclass
class Page:
    path: Path
    declared: dict[str, tuple[str, Path, int]] = field(default_factory=dict)
    used: dict[str, int] = field(default_factory=dict)
    diagrams: list[tuple[int, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def links(self) -> Iterator[tuple[str, Path]]:
        for key, (label, target, _) in self.declared.items():
            if key in self.used:
                yield label, target


def read_pages(root: Path) -> Iterator[Page]:
    """Read the repository's explicit [text][label] and single-line definition format."""
    for path in sorted((root / "docs/architecture").rglob("*.md")):
        page = Page(path.relative_to(root))
        fence = ""
        diagram: int | None = None
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, raw in enumerate(lines, 1):
            line = raw.strip()
            if fence:
                if line.startswith(fence) and not line.strip(fence[0]):
                    if diagram is not None:
                        page.diagrams.append((diagram, "\n".join(lines[diagram : number - 1])))
                        diagram = None
                    fence = ""
                continue
            if line.startswith(("```", "~~~")):
                fence = line[: len(line) - len(line.lstrip(line[0]))]
                if line[len(fence) :].strip().lower() == "mermaid":
                    diagram = number
                continue

            # A code span (e.g. matrix[i][j]) cannot link another page.
            line = "".join(line.split("`")[::2])
            label, separator, dest = line.partition("]:")
            if not (separator and label.startswith("[") and "]" not in label):
                for fragment in line.split("][")[1:]:
                    key, end, _ = fragment.partition("]")
                    if end and key and " " not in key:
                        page.used.setdefault(key.casefold(), number)
                continue

            label = label[1:]
            key = label.casefold()
            where = f"{page.path.as_posix()}:{number}"
            if key in page.declared:
                page.errors.append(f"{where}: duplicate reference [{label}]")
            target = (path.parent / dest.strip()).resolve()
            if not target.is_relative_to(root):
                page.errors.append(f"{where}: outside repository: {dest.strip()}")
                continue
            page.declared[key] = (label, target.relative_to(root), number)

        if diagram is not None:
            page.errors.append(f"{page.path.as_posix()}:{diagram}: unclosed Mermaid block")
        for key, number in page.used.items():
            if key not in page.declared:
                page.errors.append(
                    f"{page.path.as_posix()}:{number}: missing reference definition [{key}]"
                )
        yield page


def check_references(root: Path, pages: list[Page] | None = None) -> list[str]:
    root = root.resolve()
    index = Path("docs/architecture/README.md")
    if not (root / index).is_file():
        return ["docs/architecture/README.md: missing architecture index"]

    errors: list[str] = []
    symbols: dict[Path, set[str]] = {}
    navigation: dict[Path, set[Path]] = {}
    for page in read_pages(root) if pages is None else pages:
        errors.extend(page.errors)
        navigation[page.path] = {target for _, target in page.links()}
        for label, target, number in page.declared.values():
            where = f"{page.path.as_posix()}:{number}"
            if not (root / target).is_file():
                errors.append(f"{where}: missing local file for [{label}]: {target.as_posix()}")
                continue
            if not label.startswith("py:"):
                continue
            if target.suffix != ".py":
                errors.append(f"{where}: [{label}] needs a Python source file")
                continue
            if target not in symbols:
                try:
                    symbols[target] = set(definitions((root / target).read_bytes()))
                except SyntaxError as exc:
                    errors.append(f"{where}: cannot parse {target.as_posix()}: {exc}")
                    continue
            if label[3:] not in symbols[target]:
                errors.append(f"{where}: [{label}] not defined in {target.as_posix()}")

    reachable: set[Path] = set()
    pending = [index]
    while pending:
        path = pending.pop()
        if path in reachable:
            continue
        reachable.add(path)
        pending.extend(navigation.get(path, set()) & navigation.keys())
    for path in sorted(navigation.keys() - reachable):
        errors.append(f"{path.as_posix()}: not reachable from {index.as_posix()} via [text][label]")
    return errors
