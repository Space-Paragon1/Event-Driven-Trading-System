"""The documentation tooling: generated pages, link rewriting and docstring conversion."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import trading
from trading.config import BacktestConfig

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/Space-Paragon1/Event-Driven-Trading-System"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while it loads
    spec.loader.exec_module(module)
    return module


hooks = _load("docs_hooks")
rst = _load("griffe_rst")
DEFAULT_YAML = (ROOT / "config" / "default.yaml").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- config reference


def test_the_reference_documents_every_config_key() -> None:
    sections = {s.name: s for s in hooks.parse_config(DEFAULT_YAML)}
    expected = BacktestConfig().to_dict()
    assert list(sections) == list(expected)
    for name, values in expected.items():
        keys = sections[name].keys
        assert [k.name for k in keys] == list(values), name
        undocumented = [k.name for k in keys if not k.description]
        assert not undocumented, f"{name}: add a comment to config/default.yaml for {undocumented}"


def test_config_comments_become_notes_and_descriptions() -> None:
    text = """# a header, skipped
first:                         # about the section
  a: 1                         # the first key
                               # ...continued
    # and more
  # a note on what follows
  b: [x, y]                    # one | two
second:
  c: null
"""
    first, second = hooks.parse_config(text)
    assert first.note == "about the section"
    assert [(g.note, [k.name for k in g.keys]) for g in first.groups] == [
        ("", ["a"]),
        ("a note on what follows", ["b"]),
    ]
    assert first.keys[0].description == "the first key ...continued and more"
    assert (first.keys[1].default, second.keys[0].default) == ("[x, y]", "null")
    page = hooks.config_reference(text)
    assert "## `first`\n\nNote: about the section.\n" in page
    assert "| `first.a` | `1` | the first key ...continued and more |" in page
    assert "*a note on what follows*\n\n| Key | Default | Description |" in page
    assert "| `first.b` | `[x, y]` | one \\| two |" in page
    assert "| `second.c` | `null` |  |" in page


def test_a_comment_before_any_key_notes_the_first_group() -> None:
    (section,) = hooks.parse_config("s:\n  # rates in percent\n  # per year\n  r: 1\n")
    assert [(g.note, len(g.keys)) for g in section.groups] == [("rates in percent per year", 1)]


def test_unexpected_config_lines_are_refused() -> None:
    with pytest.raises(ValueError, match="cannot parse config line"):
        hooks.parse_config("s:\n    nested: 1\n")


# --------------------------------------------------------------------------- links


def test_the_readme_loses_its_title_and_badges() -> None:
    text = "# Title\n\n[![CI](x)](y)\n![Python](z)\n\nFirst paragraph.\n\n## Section\n"
    assert hooks.readme(text) == "First paragraph.\n\n## Section"


@pytest.mark.parametrize(
    ("source", "page", "target", "expected"),
    [("README.md", "docs/guide.md", "docs/images/a.png", "images/a.png"),
     ("README.md", "docs/guide.md", "docs/research/README.md#x", "research/README.md#x"),
     ("README.md", "docs/guide.md", "#anchor", "#anchor"),
     ("README.md", "docs/guide.md", "https://example.com/a.md", "https://example.com/a.md"),
     ("README.md", "docs/guide.md", "ROADMAP.md", f"{REPO}/blob/main/ROADMAP.md"),
     ("README.md", "docs/guide.md", "LICENSE", f"{REPO}/blob/main/LICENSE"),
     ("README.md", "docs/guide.md", "examples/", f"{REPO}/tree/main/examples"),
     ("README.md", "docs/guide.md", "src/trading/cli.py", f"{REPO}/blob/main/src/trading/cli.py"),
     ("docs/deployment.md", "docs/deployment.md", "../README.md#running-in-docker",
      "guide.md#running-in-docker"),
     ("docs/deployment.md", "docs/deployment.md", "../config/paper.yaml",
      f"{REPO}/blob/main/config/paper.yaml"),
     ("docs/research/README.md", "docs/research/README.md", "equity.png", "equity.png"),
     ("docs/research/README.md", "docs/research/README.md", "../guide.md", "../guide.md")],
)  # fmt: skip
def test_links_are_rewritten_for_the_site(
    source: str, page: str, target: str, expected: str
) -> None:
    out = hooks.fix_links(f"see [it]({target}) and ![img]({target})", ROOT / source, ROOT / page)
    assert out == f"see [it]({expected}) and ![img]({expected})"


def test_pages_get_their_generated_content() -> None:
    page = SimpleNamespace(file=SimpleNamespace(src_uri="guide.md"))
    out = hooks.on_page_markdown("# Guide\n\n<!-- readme -->\n", page=page)
    assert out.startswith("# Guide\n\nA causal, event-driven backtesting")
    assert "](deployment.md)" in out  # README links into docs/ stay on the site
    assert "](research/README.md)" in out
    assert "](https://raw.githubusercontent.com/" in out  # absolute links are left alone
    assert "<!-- readme -->" not in out
    config = SimpleNamespace(file=SimpleNamespace(src_uri="configuration.md"))
    out = hooks.on_page_markdown("[d](../config/x.yaml)\n<!-- config-reference -->", page=config)
    assert out.startswith(f"[d]({REPO}/blob/main/config/x.yaml)\n## `simulation`")
    assert "| `paper.alert_on` |" in out


# --------------------------------------------------------------------------- docstrings


def test_sphinx_markup_becomes_markdown() -> None:
    text = (
        "Uses :class:`Strategy`, :meth:`~trading.X.run` and ``code``.\n\n"
        "A minimal example::\n\n    x = 1\n\nNot a block: a :: b"
    )
    assert rst.to_markdown(text) == (
        "Uses `Strategy`, `trading.X.run` and `code`.\n\n"
        "A minimal example:\n\n    x = 1\n\nNot a block: a :: b"
    )


def test_simple_tables_become_markdown_tables() -> None:
    text = """Rules:

    ======  ==============
    Order   Fills
    ======  ==============
    ``A``   at the open,
            or later
    B       never
    ======  ==============

After."""
    assert (
        rst.to_markdown(text)
        == """Rules:

    | Order | Fills |
    |---|---|
    | `A` | at the open, or later |
    | B | never |

After."""
    )
    assert rst.to_markdown("====  ====\nno closing rule") == "====  ====\nno closing rule"


def test_the_extension_rewrites_docstrings() -> None:
    griffe = pytest.importorskip("griffe")
    module = griffe.Module("m", docstring=griffe.Docstring("See :class:`X`."))
    rst.RstToMarkdown().on_instance(obj=module, node=None, agent=None)
    assert module.docstring.value == "See `X`."
    bare = griffe.Module("n")
    rst.RstToMarkdown().on_instance(obj=bare, node=None, agent=None)
    assert bare.docstring is None


# --------------------------------------------------------------------------- the API page


def test_the_api_reference_covers_every_top_level_name() -> None:
    page = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    documented = re.findall(r"^::: ([\w.]+)$", page, re.MULTILINE)
    for path in documented:  # each one exists
        module, _, name = path.rpartition(".")
        try:
            importlib.import_module(path)
        except ModuleNotFoundError:
            assert hasattr(importlib.import_module(module), name), path
    for name in set(trading.__all__) - {"__version__"}:
        obj = getattr(trading, name)
        whole_module = getattr(obj, "__module__", None) in documented
        assert whole_module or any(p.endswith(f".{name}") for p in documented), name
