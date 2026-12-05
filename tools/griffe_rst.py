"""A Griffe extension for the API reference: the docstrings' reStructuredText as Markdown.

The docstrings use Sphinx roles (``:class:`Strategy` ``), double backticks for
code and ``::`` before code blocks, which read well in an editor. MkDocs
renders Markdown, so this rewrites them when the docs are built; the source
stays as it is.
"""

from __future__ import annotations

import re
from typing import Any

import griffe

_ROLE = re.compile(r":(?:attr|class|data|exc|func|meth|mod|obj):`~?\.?([^`]+)`")
_CODE = re.compile(r"``(.+?)``")
_BLOCK = re.compile(r"(\S)::$", re.MULTILINE)
_RULE = re.compile(r"^( *)=+(?: +=+)+ *$")


def to_markdown(text: str) -> str:
    text = _tables(text)  # first: its columns are character positions
    text = _ROLE.sub(r"`\1`", text)
    text = _CODE.sub(r"`\1`", text)
    return _BLOCK.sub(r"\1:", text)


def _tables(text: str) -> str:
    """Simple reStructuredText tables (``===  ===`` rules) as Markdown tables."""
    lines, out, i = text.splitlines(), [], 0
    while i < len(lines):
        rule = _RULE.match(lines[i])
        end = next((j for j in range(i + 3, len(lines)) if _RULE.match(lines[j])), None)
        if not rule or end is None or not _RULE.match(lines[i + 2]):
            out.append(lines[i])
            i += 1
            continue
        starts = [m.start() for m in re.finditer(r"=+", lines[i])]
        rows: list[list[str]] = []
        for line in lines[i + 1 : end]:
            if _RULE.match(line):
                continue
            cells = [line[a:b].strip() for a, b in zip(starts, [*starts[1:], None], strict=True)]
            if rows and not cells[0]:  # a continuation line of the previous row
                rows[-1] = [f"{p} {c}".strip() for p, c in zip(rows[-1], cells, strict=True)]
            else:
                rows.append(cells)
        indent = rule[1]
        out.append(indent + "| " + " | ".join(rows[0]) + " |")
        out.append(indent + "|" + "---|" * len(rows[0]))
        out += [indent + "| " + " | ".join(r) + " |" for r in rows[1:]]
        i = end + 1
    return "\n".join(out)


class RstToMarkdown(griffe.Extension):
    def on_instance(self, *, obj: griffe.Object, **_: Any) -> None:
        if obj.docstring is not None:
            obj.docstring.value = to_markdown(obj.docstring.value)
