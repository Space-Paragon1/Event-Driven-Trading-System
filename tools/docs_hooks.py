"""MkDocs hooks: pages generated from the repository, so they cannot drift from it.

- ``<!-- config-reference -->`` becomes tables of every config key, built from
  ``config/default.yaml`` (whose values a test holds equal to the built-in
  defaults, and whose comments describe each key).
- ``<!-- readme -->`` becomes the README.
- Relative links that leave ``docs/`` point to GitHub instead, and links to
  the README to the guide page, so pages work both on GitHub and on the site.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
REPO = "https://github.com/Space-Paragon1/Event-Driven-Trading-System"

_SECTION = re.compile(r"^(\w+):\s*(?:#\s?(.*))?$")
_KEY = re.compile(r"^  (\w+):\s*(.*?)(?:\s+#\s?(.*))?$")
_COMMENT = re.compile(r"^( +)#\s?(.*)$")
_LINK = re.compile(r"(!?\[[^\]]*\])\(([^)\s]+)\)")


@dataclass
class Key:
    name: str
    default: str
    description: str


@dataclass
class Group:
    note: str = ""
    keys: list[Key] = field(default_factory=list)


@dataclass
class Section:
    name: str
    note: str
    groups: list[Group]

    @property
    def keys(self) -> list[Key]:
        return [k for g in self.groups for k in g.keys]


def parse_config(text: str) -> list[Section]:
    """The sections, keys, defaults and comments of a config file laid out like the default."""
    sections: list[Section] = []
    last: Key | None = None
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if m := _SECTION.match(line):
            sections.append(Section(m[1], m[2] or "", [Group()]))
            last = None
        elif m := _KEY.match(line):
            last = Key(m[1], m[2], m[3] or "")
            sections[-1].groups[-1].keys.append(last)
        elif m := _COMMENT.match(line):
            if len(m[1]) == 2:  # a note on the keys that follow
                group = sections[-1].groups[-1]
                if group.keys:
                    sections[-1].groups.append(Group(m[2]))
                else:
                    group.note = f"{group.note} {m[2]}".strip()
            elif last is not None:  # the previous key's comment, continued
                last.description = f"{last.description} {m[2]}".strip()
        else:
            raise ValueError(f"cannot parse config line: {line!r}")
    return sections


def config_reference(text: str) -> str:
    out: list[str] = []
    for section in parse_config(text):
        out += [f"## `{section.name}`", ""]
        if section.note:
            out += [f"Note: {section.note}.", ""]
        for group in section.groups:
            if group.note:
                out += [f"*{group.note}*", ""]
            out += ["| Key | Default | Description |", "|---|---|---|"]
            out += [
                f"| `{section.name}.{k.name}` | `{k.default}` | {_cell(k.description)} |"
                for k in group.keys
            ]
            out.append("")
    return "\n".join(out)


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def readme(text: str) -> str:
    """The README without its title and badges."""
    lines = text.splitlines()
    start = next(
        i for i, line in enumerate(lines) if i and line and not line.startswith(("[!", "!"))
    )
    return "\n".join(lines[start:])


def fix_links(markdown: str, source: Path, page: Path) -> str:
    """Point the relative links of *markdown*, written at *source*, to work from *page*.

    Files in ``docs/`` stay relative, the README becomes the guide page, and
    anything else in the repository links to GitHub.
    """

    def fix(m: re.Match[str]) -> str:
        label, target = m[1], m[2]
        if target.startswith(("http://", "https://", "#", "mailto:")):
            return m[0]
        path, _, anchor = target.partition("#")
        resolved = (source.parent / path).resolve()
        if resolved == ROOT / "README.md":
            resolved = DOCS / "guide.md"
        if resolved.is_relative_to(DOCS):
            link = os.path.relpath(resolved, page.parent).replace(os.sep, "/")
        else:
            kind = "tree" if resolved.is_dir() else "blob"
            link = f"{REPO}/{kind}/main/{resolved.relative_to(ROOT).as_posix()}"
        return f"{label}({link}{'#' + anchor if anchor else ''})"

    return _LINK.sub(fix, markdown)


def on_page_markdown(markdown: str, *, page: Any, **_: Any) -> str:
    here = DOCS / page.file.src_uri
    markdown = fix_links(markdown, here, here)
    if "<!-- config-reference -->" in markdown:
        text = (ROOT / "config" / "default.yaml").read_text(encoding="utf-8")
        markdown = markdown.replace("<!-- config-reference -->", config_reference(text))
    if "<!-- readme -->" in markdown:
        text = readme((ROOT / "README.md").read_text(encoding="utf-8"))
        markdown = markdown.replace("<!-- readme -->", fix_links(text, ROOT / "README.md", here))
    return markdown
