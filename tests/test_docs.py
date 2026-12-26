import ast
import re
import runpy
import textwrap
from importlib import import_module
from pathlib import Path
from typing import Iterator, NamedTuple

import pytest

from recadero import run
from tests.mocks import MockResponse, MockServer
from tests.mocks.client import patch_aiohttp

ROOT = Path(__file__).resolve().parents[1]

_MD_BLOCK = re.compile(r"^```python\n(.*?)^```", re.DOTALL | re.MULTILINE)
_RST_DIRECTIVE = re.compile(r"^(\s*)\.\. code-block:: (?:python|py)\s*$")
_RST_OPTION = re.compile(r"^\s*:[\w-]+:")


class Snippet(NamedTuple):
    """A Python code block extracted from a documentation file.

    Attributes:
        path (Path): File the block was taken from.
        line (int): 1-based line number of the opening fence or directive.
        source (str): Dedented body of the block.
    """

    path: Path
    line: int
    source: str

    @property
    def id(self) -> str:
        return f"{self.path.relative_to(ROOT).as_posix()}:{self.line}"


def _markdown_snippets(path: Path) -> Iterator[Snippet]:
    text = path.read_text(encoding="utf-8")
    for match in _MD_BLOCK.finditer(text):
        yield Snippet(path, text.count("\n", 0, match.start()) + 1, match.group(1))


def _rst_snippets(path: Path) -> Iterator[Snippet]:
    lines = path.read_text(encoding="utf-8").splitlines()
    index = 0
    while index < len(lines):
        directive = _RST_DIRECTIVE.match(lines[index])
        if directive is None:
            index += 1
            continue

        indent = len(directive.group(1))
        start = index
        index += 1

        while index < len(lines) and (not lines[index].strip() or _RST_OPTION.match(lines[index])):
            index += 1

        body: list[str] = []
        while index < len(lines):
            line = lines[index]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break

            body.append(line)
            index += 1

        while body and not body[-1].strip():
            body.pop()

        yield Snippet(path, start + 1, textwrap.dedent("\n".join(body)) + "\n")


def _collect_snippets() -> list[Snippet]:
    snippets = list(_markdown_snippets(ROOT / "README.md"))
    for path in sorted((ROOT / "docs").rglob("*.rst")):
        if {"build", "_build"}.intersection(path.parts):
            continue

        snippets.extend(_rst_snippets(path))

    return snippets


SNIPPETS = _collect_snippets()


def _syntax_error(snippet: Snippet) -> SyntaxError | None:
    """Compile a snippet, retrying inside a coroutine for bare ``await`` fragments.

    Args:
        snippet (Snippet): The extracted code block.

    Returns:
        SyntaxError | None: The original error, or ``None`` when the snippet compiles.
    """
    try:
        compile(snippet.source, snippet.id, "exec")
    except SyntaxError as exc:
        try:
            compile(f"async def _wrapper():\n{textwrap.indent(snippet.source, '    ')}", snippet.id, "exec")
        except SyntaxError:
            return exc

    return None


def test_snippets_are_collected():
    """Guard against the extractors silently matching nothing."""
    covered = {snippet.path for snippet in SNIPPETS}

    assert ROOT / "README.md" in covered
    assert ROOT / "docs" / "quickstart.rst" in covered


@pytest.mark.parametrize("snippet", SNIPPETS, ids=[snippet.id for snippet in SNIPPETS])
def test_documentation_snippet_compiles(snippet: Snippet):
    """Every documented Python block must be syntactically valid."""
    error = _syntax_error(snippet)
    if error is not None:
        pytest.fail(f"{type(error).__name__} on snippet line {error.lineno}: {error.msg}")

    # Even partial snippets should use importable names.
    for node in ast.walk(ast.parse(snippet.source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "recadero":
            module = import_module(node.module)
            for name in node.names:
                assert hasattr(module, name.name), f"{node.module} does not export {name.name}"


def _example(path: str, tmp_path: Path, *blocks: int):
    snippets = [s for s in SNIPPETS if s.path == ROOT / path]
    script = tmp_path / "example.py"
    script.write_text("\n".join(snippets[i].source for i in blocks), encoding="utf-8")
    return runpy.run_path(str(script))["app"]


@pytest.mark.parametrize(
    ("path", "blocks", "records"),
    [
        ("README.md", (0,), 0),
        ("docs/quickstart.rst", (0,), 3),
        ("docs/concepts/pipelines.rst", (0, 1), 2),
    ],
)
async def test_repository_examples(path, blocks, records, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SESSION_HTTP_BACKEND", "aiohttp")
    monkeypatch.setenv("SESSION_RETRY_BASE_DELAY", "0.001")
    app = _example(path, tmp_path, *blocks)
    repos = ["python/cpython", "django/django", "pallets/flask"]
    async with MockServer(patch_aiohttp) as server:
        server.add("https://api.github.com/repos/python/cpython", handler=lambda _: MockResponse(status=503))
        for name in repos[: records or 3]:
            server.add(
                f"https://api.github.com/repos/{name}",
                handler=lambda _, repo=name: {"full_name": repo, "stargazers_count": 9},
            )
        result = await run(app, install_signal_handlers=False)
        server.assert_all_routes_handled()

    assert result.ok
    assert result.requests_retried == 1
    assert result.items_processed == records
    output = capsys.readouterr().out
    if path == "docs/quickstart.rst":
        assert "3/3 repositories, 27 stars" in output
    elif path == "README.md":
        assert set(output.splitlines()) == {f"{name} 9" for name in repos}


async def test_errback_example(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_HTTP_BACKEND", "aiohttp")
    app = _example("docs/concepts/callbacks.rst", tmp_path, 0)
    async with MockServer(patch_aiohttp) as server:
        server.add("https://api.github.com/repos/python/cpython", handler=lambda _: MockResponse(status=404))
        server.add("https://api.github.com/repos/django/django", handler=lambda _: {"stargazers_count": 9})
        result = await run(app, install_signal_handlers=False)
        server.assert_all_routes_handled()
    assert result.ok
    assert result.requests_failed == 1
    assert not result.all_requests_succeeded


async def test_endpoint_example(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SESSION_HTTP_BACKEND", "aiohttp")
    app = _example("docs/concepts/endpoints.rst", tmp_path, 0)
    async with MockServer(patch_aiohttp) as server:
        server.add("https://api.github.com/repos/python/cpython", handler=lambda _: MockResponse(status=404))
        server.add(
            "https://api.github.com/repos/django/django",
            handler=lambda _: {"full_name": "django/django", "stargazers_count": 9},
        )
        result = await run(app, install_signal_handlers=False)
        server.assert_all_routes_handled()
    assert result.ok
    assert result.requests_failed == 1
    output = capsys.readouterr().out
    assert "django/django 9" in output
    assert "Skipped python/cpython" in output
