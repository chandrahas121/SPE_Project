"""Set ``image.tag`` in a Helm values file (the Jenkins "Deploy" stage).

    python3 -m scripts.bump_image_tag deploy/env/local/values.yaml 1a2b3c4

Edits the one line in place, so comments and the rest of the file stay byte-for-byte the same and
the bot's GitOps commit is a one-line diff. Standard library only (runs in the Jenkins container).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# Docker's tag grammar: up to 128 chars of [A-Za-z0-9_.-], not starting with '.' or '-'.
TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_TOP_LEVEL_KEY = re.compile(r"^[A-Za-z_][\w-]*:")
_TAG_LINE = re.compile(r"^(?P<indent>[ \t]+)tag:[ \t]*(?P<value>\"[^\"]*\"|'[^']*'|[^\s#]*)(?P<rest>.*)$")


class BumpError(ValueError):
    pass


def bump(text: str, tag: str) -> tuple[str, str]:
    """Return (new_text, old_tag). Only the ``tag:`` directly under the top-level ``image:`` changes."""
    if not TAG_RE.fullmatch(tag):
        raise BumpError(f"not a valid image tag: {tag!r}")
    lines = text.splitlines(keepends=True)
    in_image = False
    for i, line in enumerate(lines):
        if _TOP_LEVEL_KEY.match(line):
            in_image = line.split(":", 1)[0] == "image"
            continue
        if not in_image:
            continue
        m = _TAG_LINE.match(line.rstrip("\r\n"))
        if m:
            old = m.group("value").strip("\"'")
            newline = line[len(line.rstrip("\r\n")) :]
            lines[i] = f'{m.group("indent")}tag: "{tag}"{m.group("rest")}{newline}'
            return "".join(lines), old
    raise BumpError("no image.tag key found")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("values_file", type=Path)
    p.add_argument("tag")
    args = p.parse_args(argv)
    try:
        new_text, old = bump(args.values_file.read_text(encoding="utf-8"), args.tag)
    except BumpError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if old == args.tag:
        print(f"image.tag already {args.tag}; unchanged")
        return 0
    args.values_file.write_text(new_text, encoding="utf-8")
    print(f"image.tag: {old} -> {args.tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
