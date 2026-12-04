"""The Jenkins pipeline's own logic: the build guard, the GitOps tag bump and the post-deploy check.

A bug in the guard either loops CI forever (bot commit triggers a build that commits again) or
silently skips real changes, so its rules are tested against a real git repository.
"""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path

import pytest

from scripts import bump_image_tag, ci_guard, verify_deploy

REPO = Path(__file__).resolve().parent.parent
ENV_LOCAL = REPO / "deploy" / "env" / "local" / "values.yaml"

# ---- ci_guard.decide ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("author", "message", "files", "build"),
    [
        ("dev", "feat: x", ["loopserve/api.py"], True),
        ("loopserve-bot", "deploy: api 1a2b3c4 [skip ci]", ["deploy/env/local/values.yaml"], False),
        ("loopserve-bot", "anything", ["loopserve/api.py"], False),  # the bot never triggers a build
        ("dev", "chore: tidy [skip ci]", ["loopserve/api.py"], False),
        ("dev", "chore: tidy [CI SKIP]", ["loopserve/api.py"], False),
        # Regression: a body that only mentions the marker must still build (first real pipeline run).
        ("dev", "feat(ci): add the Jenkinsfile\n\nThe bot commits with [skip ci].", ["Jenkinsfile"], True),
        ("dev", "", ["loopserve/api.py"], True),
        ("dev", "docs: x", ["docs/DESIGN.md"], False),
        ("dev", "docs: x", ["README.md", "CLAUDE.md"], False),
        ("dev", "deploy: pin adapter", ["deploy/env/local/values.yaml"], False),
        ("dev", "mixed", ["docs/DESIGN.md", "Dockerfile"], True),
        ("dev", "chart change", ["deploy/charts/loopserve/values.yaml", "tests/test_chart.py"], True),
        ("dev", "nested md is code", ["train/README.md"], True),
        ("dev", "first build", None, True),
        ("dev", "rebuild", [], True),
    ],
)
def test_decide(author, message, files, build):
    assert ci_guard.decide(author, message, files)[0] is build


def test_decide_explains_itself():
    assert "loopserve-bot" in ci_guard.decide("loopserve-bot", "x", [])[1]
    assert "Dockerfile" in ci_guard.decide("dev", "x", ["docs/a.md", "Dockerfile"])[1]


# ---- ci_guard against a real repository --------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "dev")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    (tmp_path / "app.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def _commit(repo: Path, path: str, message: str, author: str = "dev") -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f.read_text() + "#\n" if f.exists() else "x\n")
    _git(repo, "add", path)
    _git(repo, "-c", f"user.name={author}", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _guard(repo: Path, base: str, capsys) -> str:
    assert ci_guard.main(["--from", base, "--to", "HEAD", "--repo", str(repo)]) == 0
    return capsys.readouterr().out.strip()


def test_cli_builds_code_changes(repo, capsys):
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "app.py", "feat: change")
    assert _guard(repo, base, capsys).startswith("build:")


def test_cli_skips_the_bots_deploy_commit(repo, capsys):
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "deploy/env/local/values.yaml", "deploy: api abc [skip ci]", author="loopserve-bot")
    assert _guard(repo, base, capsys).startswith("skip:")


def test_cli_looks_at_the_whole_range_not_just_head(repo, capsys):
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "app.py", "feat: code")
    _commit(repo, "docs/notes.md", "docs: notes")
    assert _guard(repo, base, capsys).startswith("build:")


def test_cli_builds_when_history_was_rewritten(repo, capsys):
    _commit(repo, "docs/notes.md", "docs: notes")
    assert _guard(repo, "0" * 40, capsys).startswith("build:")


def test_cli_builds_without_a_previous_build(repo, capsys):
    _commit(repo, "docs/notes.md", "docs: notes")
    assert _guard(repo, "", capsys).startswith("build:")


# ---- bump_image_tag ----------------------------------------------------------------------------

VALUES = """\
# header comment
image:
  repository: codetuscan/loopserve-api
  tag: "pending"  # bumped by the bot
  pullPolicy: IfNotPresent

llm:
  tag: keep-me

adapter:
  version: base
"""


def test_bump_changes_only_the_image_tag_line():
    new, old = bump_image_tag.bump(VALUES, "1a2b3c4")
    assert old == "pending"
    diff = [(a, b) for a, b in zip(VALUES.splitlines(), new.splitlines(), strict=True) if a != b]
    assert diff == [('  tag: "pending"  # bumped by the bot', '  tag: "1a2b3c4"  # bumped by the bot')]


@pytest.mark.parametrize("line", ["  tag: abc", "  tag: 'abc'", '  tag: "abc"', "  tag:", '  tag: ""'])
def test_bump_handles_quoting_styles(line):
    new, _ = bump_image_tag.bump(f"image:\n{line}\n", "def5678")
    assert new == 'image:\n  tag: "def5678"\n'


def test_bump_keeps_crlf_line_endings():
    new, _ = bump_image_tag.bump('image:\r\n  tag: "a"\r\n', "b")
    assert new == 'image:\r\n  tag: "b"\r\n'


@pytest.mark.parametrize("tag", ["", "-abc", ".abc", "has space", "a" * 129, "x;rm -rf /", "tag\nimage: evil"])
def test_bump_rejects_invalid_tags(tag):
    with pytest.raises(bump_image_tag.BumpError):
        bump_image_tag.bump(VALUES, tag)


def test_bump_requires_an_image_tag():
    with pytest.raises(bump_image_tag.BumpError):
        bump_image_tag.bump("llm:\n  tag: x\n", "abc")


def test_bump_works_on_the_real_environment_file():
    new, _ = bump_image_tag.bump(ENV_LOCAL.read_text(), "1a2b3c4")
    assert 'tag: "1a2b3c4"' in new


def test_bump_cli(tmp_path, capsys):
    f = tmp_path / "values.yaml"
    f.write_text(VALUES)
    assert bump_image_tag.main([str(f), "1a2b3c4"]) == 0
    assert "pending -> 1a2b3c4" in capsys.readouterr().out
    assert bump_image_tag.main([str(f), "1a2b3c4"]) == 0
    assert "unchanged" in capsys.readouterr().out
    assert bump_image_tag.main([str(f), "bad tag"]) == 1
    assert 'tag: "1a2b3c4"' in f.read_text()


# ---- verify_deploy ------------------------------------------------------------------------------


class FakeApp:
    """Serves /api/version (switching to the new version after N polls) and /api/query."""

    def __init__(self, switch_after: int, query_status: str = "ok"):
        self.switch_after, self.query_status = switch_after, query_status
        self.version_calls, self.hosts = 0, []
        app = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest output quiet
                pass

            def _send(self, body: dict):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                app.hosts.append(self.headers.get("Host"))
                app.version_calls += 1
                new = app.version_calls > app.switch_after
                self._send({"app_version": "0.1.0-new" if new else "0.1.0-old", "revision": "r"})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self._send({"status": app.query_status, "sql": "SELECT COUNT(*) FROM students", "rows": [[420]]})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake_app(request):
    app = FakeApp(*getattr(request, "param", (2,)))
    yield app
    app.close()


def test_wait_for_version_polls_until_the_new_version_serves(fake_app):
    logs: list[str] = []
    v = verify_deploy.wait_for_version(
        fake_app.url, "loopserve.localhost", "0.1.0-new", timeout_s=60, sleep=lambda s: None, log=logs.append
    )
    assert v["app_version"] == "0.1.0-new"
    assert fake_app.version_calls == 3
    assert set(fake_app.hosts) == {"loopserve.localhost"}  # goes through the ingress host rule
    assert logs == ["serving 0.1.0-old (revision r), waiting for 0.1.0-new"]  # logged once, not per poll


def test_wait_for_version_times_out():
    t = [0.0]
    v = verify_deploy.wait_for_version(
        "http://127.0.0.1:9",  # nothing listens on the discard port
        None,
        "x",
        timeout_s=30,
        interval_s=10,
        clock=lambda: t[0],
        sleep=lambda s: t.__setitem__(0, t[0] + s),
        log=lambda m: None,
    )
    assert v is None and t[0] == 30


@pytest.mark.parametrize("fake_app", [(0, "ok")], indirect=True)
def test_cli_passes_when_deployed_and_answering(fake_app, capsys):
    assert verify_deploy.main(["--url", fake_app.url, "--expect-version", "0.1.0-new", "--interval", "0"]) == 0
    out = capsys.readouterr().out
    assert "deployed: app 0.1.0-new" in out and "smoke query ok" in out


@pytest.mark.parametrize("fake_app", [(0, "model_error")], indirect=True)
def test_cli_fails_when_the_smoke_query_fails(fake_app, capsys):
    assert verify_deploy.main(["--url", fake_app.url, "--expect-version", "0.1.0-new", "--interval", "0"]) == 1
    assert "FAIL: smoke query" in capsys.readouterr().out


@pytest.mark.parametrize("fake_app", [(10**6,)], indirect=True)
def test_cli_fails_when_the_version_never_arrives(fake_app, capsys):
    args = ["--url", fake_app.url, "--expect-version", "0.1.0-new", "--timeout", "0", "--interval", "0"]
    assert verify_deploy.main(args) == 1
    assert "was not serving" in capsys.readouterr().out


def test_smoke_query_reports_unreachable_app():
    ok, detail = verify_deploy.smoke_query("http://127.0.0.1:9", None)
    assert not ok and "query failed" in detail
