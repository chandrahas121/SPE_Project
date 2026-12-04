"""Decide whether a pushed commit needs a CI build (the Jenkins "Guard" stage).

    python3 -m scripts.ci_guard --to HEAD [--from <last successful commit>]

Prints ``build: <reason>`` or ``skip: <reason>``. Skipping is what keeps CI and GitOps from
triggering each other forever: Jenkins' own deploy commit (author loopserve-bot, message with
``[skip ci]``, touching only deploy/) arrives through the same webhook as a developer's push.

Rules, in order:
  1. HEAD was committed by loopserve-bot             -> skip
  2. HEAD's subject line contains [skip ci] / [ci skip] -> skip
  3. every file changed since the last successful build is under deploy/ or docs/,
     or is a top-level Markdown file                  -> skip
  4. otherwise                                        -> build

If the range can't be computed (first build, rewritten history), it builds: failing open costs one
extra build, failing closed could hide a real change.

Standard library only: it runs in the Jenkins container, before anything is installed.
"""

from __future__ import annotations

import argparse
import subprocess
from collections.abc import Sequence

BOT_AUTHOR = "loopserve-bot"
SKIP_MARKERS = ("[skip ci]", "[ci skip]")
NO_BUILD_DIRS = ("deploy/", "docs/")


def is_docs_or_deploy(path: str) -> bool:
    return path.startswith(NO_BUILD_DIRS) or ("/" not in path and path.lower().endswith(".md"))


def decide(author: str, message: str, changed_files: Sequence[str] | None) -> tuple[bool, str]:
    """Return (should_build, reason). ``changed_files=None`` means the range is unknown."""
    if author.strip() == BOT_AUTHOR:
        return False, f"commit by {BOT_AUTHOR} (GitOps deploy bump)"
    # Only the subject line counts: a commit body that merely mentions "[skip ci]" (for example one
    # explaining how the bot's commits are skipped) must still build.
    subject = message.strip().splitlines()[0].lower() if message.strip() else ""
    if any(marker in subject for marker in SKIP_MARKERS):
        return False, "[skip ci] in the commit message"
    if changed_files is None:
        return True, "no previous successful build to compare with"
    if not changed_files:
        return True, "no file changes since the last successful build (rebuild)"
    if all(is_docs_or_deploy(f) for f in changed_files):
        return False, "only deploy/ or documentation changed"
    code = [f for f in changed_files if not is_docs_or_deploy(f)]
    return True, f"{len(code)} code file(s) changed, e.g. {code[0]}"


def _git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def changed_files(base: str | None, head: str, cwd: str | None = None) -> list[str] | None:
    if not base:
        return None
    try:
        out = _git("diff", "--name-only", f"{base}..{head}", cwd=cwd)
    except subprocess.CalledProcessError:
        return None  # base no longer exists (force push) or isn't an ancestor
    return [line for line in out.splitlines() if line]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--from", dest="base", default="", help="last successfully built commit (may be empty)")
    p.add_argument("--to", dest="head", default="HEAD")
    p.add_argument("--repo", default=None, help="repository path (default: current directory)")
    args = p.parse_args(argv)

    author = _git("log", "-1", "--format=%an", args.head, cwd=args.repo).strip()
    message = _git("log", "-1", "--format=%B", args.head, cwd=args.repo)
    build, reason = decide(author, message, changed_files(args.base, args.head, cwd=args.repo))
    print(f"{'build' if build else 'skip'}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
