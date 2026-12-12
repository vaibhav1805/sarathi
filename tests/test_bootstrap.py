"""`sarathi init` / `refresh`: crossdep install, workspace scan, config, Claude Code entry. No network, no model."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from sarathi import bootstrap
from sarathi.bootstrap import SetupError, Step
from sarathi.config import Config, fetch, repo_state, workspace_lag

FAKE = Path(__file__).parent / "fakes" / "crossdep_setup"


def _git_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True)
    for name, text in (files or {"README.md": "x\n"}).items():
        (path / name).write_text(text)
    run = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return path


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text("y\n")
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", name)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "state"
    monkeypatch.setenv("SARATHI_HOME", str(h))
    monkeypatch.setenv("FAKE_CROSSDEP_LOG", str(tmp_path / "scans.log"))
    monkeypatch.delenv("CROSSDEP_DB", raising=False)
    real_which = shutil.which
    monkeypatch.setattr(bootstrap.shutil, "which", lambda n, *a, **k: None if n == "crossdep" else real_which(n, *a, **k))
    monkeypatch.setattr(bootstrap, "check_claude", lambda: [Step("Claude Code", "ok", "fake")])
    return h


@pytest.fixture
def workspace(tmp_path) -> Path:
    ws = tmp_path / "code"
    _git_repo(ws / "payments")
    _git_repo(ws / "web")
    _git_repo(ws / "team" / "loadgen")
    (ws / "node_modules" / "dep").mkdir(parents=True)
    (ws / "notes").mkdir()
    return ws


def _scans(tmp_path) -> list[list[str]]:
    p = tmp_path / "scans.log"
    return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


# ----------------------------------------------------------------------------- repos


def test_find_repos_under_a_parent_folder(workspace):
    names = [p.name for p in bootstrap.find_repos(workspace)]
    assert names == ["payments", "loadgen", "web"]
    assert [p.name for p in bootstrap.find_repos(workspace, depth=1)] == ["payments", "web"]


def test_find_repos_on_a_single_repo(workspace):
    assert bootstrap.find_repos(workspace / "web") == [(workspace / "web").resolve()]


def test_find_repos_leaves_out_a_sarathi_clone_and_excluded_repos(workspace):
    # issue #6: the quick start clones Sarathi next to your code
    _git_repo(workspace / "sarathi", {"pyproject.toml": '[project]\nname = "sarathi-agent"\n'})
    skipped: list[Path] = []
    names = [p.name for p in bootstrap.find_repos(workspace, skipped=skipped)]
    assert names == ["payments", "loadgen", "web"] and [p.name for p in skipped] == ["sarathi"]
    skipped = []
    names = [p.name for p in bootstrap.find_repos(workspace, exclude=["web", "team/loadgen/"], skipped=skipped)]
    assert names == ["payments"] and sorted(p.name for p in skipped) == ["loadgen", "sarathi", "web"]
    # pointed straight at a Sarathi clone (working on Sarathi itself): it is the repo
    assert bootstrap.find_repos(workspace / "sarathi") == [(workspace / "sarathi").resolve()]


# ----------------------------------------------------------------------------- download


def test_asset_names_follow_goreleaser():
    assert bootstrap.asset_name("0.2.2", "Linux", "x86_64") == "crossdep_0.2.2_linux_amd64.tar.gz"
    assert bootstrap.asset_name("0.2.2", "Darwin", "arm64") == "crossdep_0.2.2_darwin_arm64.tar.gz"
    assert bootstrap.asset_name("0.2.2", "Windows", "AMD64") == "crossdep_0.2.2_windows_amd64.zip"


def _release(version="0.2.2", payload: bytes | None = None, tamper=False):
    data = payload if payload is not None else FAKE.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, blob in (("LICENSE", b"license"), ("crossdep", data)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(blob), 0o755
            t.addfile(info, io.BytesIO(blob))
    archive = buf.getvalue()
    asset = bootstrap.asset_name(version)
    digest = hashlib.sha256(archive).hexdigest()
    if tamper:
        digest = "0" * 64
    files = {
        f"https://example.invalid/v{version}/checksums.txt": f"{digest}  {asset}\nabc  other.tar.gz\n".encode(),
        f"https://example.invalid/v{version}/{asset}": archive,
    }
    seen: list[str] = []

    def fetch(url):
        seen.append(url)
        if url not in files:
            raise OSError(f"404 {url}")
        return files[url]

    return fetch, seen


def test_download_checks_the_checksum_and_takes_only_the_binary(tmp_path):
    fetch, seen = _release()
    out = bootstrap.download_crossdep("0.2.2", tmp_path / "bin", base_url="https://example.invalid", fetch=fetch)
    assert out == tmp_path / "bin" / "crossdep"
    assert out.read_bytes() == FAKE.read_bytes()
    assert not (tmp_path / "bin" / "LICENSE").exists()
    assert seen[0].endswith("checksums.txt")


def test_download_refuses_a_checksum_mismatch(tmp_path):
    fetch, _ = _release(tamper=True)
    with pytest.raises(SetupError, match="checksum mismatch"):
        bootstrap.download_crossdep("0.2.2", tmp_path / "bin", base_url="https://example.invalid", fetch=fetch)
    assert not (tmp_path / "bin" / "crossdep").exists()


def test_download_reports_a_missing_release(tmp_path):
    fetch, _ = _release()
    with pytest.raises(SetupError, match="download of crossdep 9.9.9 failed"):
        bootstrap.download_crossdep("9.9.9", tmp_path / "bin", base_url="https://example.invalid", fetch=fetch)


def test_ensure_crossdep_order(home, tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_CROSSDEP_RELEASES", "https://example.invalid")
    monkeypatch.setenv("FAKE_CROSSDEP_VERSION", f"crossdep {bootstrap.CROSSDEP_VERSION}")
    fetch, seen = _release(bootstrap.CROSSDEP_VERSION)
    cfg = Config.load()
    # nothing installed: download the pinned release
    binary, text, how = bootstrap.ensure_crossdep(cfg, fetch=fetch)
    assert binary == str((home / "bin" / "crossdep").resolve()) and "checksum verified" in how
    assert f"release v{bootstrap.CROSSDEP_VERSION}" in how and text == f"crossdep {bootstrap.CROSSDEP_VERSION}"
    # second time: reuse it, no network
    seen.clear()
    _, _, how = bootstrap.ensure_crossdep(cfg, fetch=fetch)
    assert how == "downloaded earlier" and seen == []
    # an explicit binary wins
    _, _, how = bootstrap.ensure_crossdep(cfg, explicit=str(FAKE), fetch=fetch)
    assert how == "given with --crossdep"


def test_ensure_crossdep_refuses_an_old_explicit_binary(home, monkeypatch):
    monkeypatch.setenv("FAKE_CROSSDEP_VERSION", "crossdep 0.1.0")
    with pytest.raises(SetupError, match="older than 0.2.0"):
        bootstrap.ensure_crossdep(Config.load(), explicit=str(FAKE), download=False)


def test_ensure_crossdep_offline_without_a_binary(home):
    with pytest.raises(SetupError, match="--no-download"):
        bootstrap.ensure_crossdep(Config.load(), download=False)


# ----------------------------------------------------------------------------- init


def test_init_on_a_parent_folder(home, workspace, tmp_path):
    lines: list[str] = []
    rep = bootstrap.init(workspace, crossdep=str(FAKE), echo=lines.append)
    assert rep.ok, rep.to_dict()
    cfg = Config.load()
    ws = cfg.workspace_for(workspace / "web")
    assert ws is not None and ws.root == str(workspace.resolve())
    assert sorted(Path(r).name for r in ws.repos) == ["loadgen", "payments", "web"]
    # the database lives in Sarathi's state folder, never inside a repo
    assert Path(ws.crossdep_db).exists() and home in Path(ws.crossdep_db).parents
    scans = _scans(tmp_path)
    assert len(scans) == 1 and len([a for a in scans[0] if a.startswith(str(workspace.resolve()))]) == 3
    # project-scoped MCP entry at the workspace root
    mcp = json.loads((workspace / ".mcp.json").read_text())
    assert mcp["mcpServers"]["sarathi"]["args"][-1] == "mcp"
    # the offline path says what it skipped
    assert any("model pass" in ln and "offline" in ln for ln in lines)


def test_init_exclude_is_reported_and_kept_for_refresh(home, workspace, tmp_path):
    _git_repo(workspace / "sarathi", {"pyproject.toml": '[project]\nname = "sarathi-agent"\n'})
    lines: list[str] = []
    rep = bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", exclude=["web"], echo=lines.append)
    assert rep.ok
    assert any("left out: sarathi (Sarathi itself), web (--exclude)" in ln for ln in lines)
    ws = Config.load().workspaces[0]
    assert sorted(Path(r).name for r in ws.repos) == ["loadgen", "payments"] and ws.exclude == ["web"]
    # refresh and a plain rerun keep the exclusion
    rep = bootstrap.refresh(workspace, echo=lambda m: None)
    assert rep.ok and sorted(Path(r).name for r in Config.load().workspaces[0].repos) == ["loadgen", "payments"]
    assert bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None).ok
    assert "web" not in {Path(r).name for r in Config.load().workspaces[0].repos}
    assert all(str((workspace / "sarathi").resolve()) not in a for s in _scans(tmp_path) for a in s)


def test_init_is_safe_to_rerun_and_keeps_other_mcp_servers(home, workspace):
    (workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    assert bootstrap.init(workspace, crossdep=str(FAKE), echo=lambda m: None).ok
    assert bootstrap.init(workspace, crossdep=str(FAKE), echo=lambda m: None).ok
    servers = json.loads((workspace / ".mcp.json").read_text())["mcpServers"]
    assert set(servers) == {"other", "sarathi"}
    assert len(Config.load().workspaces) == 1


def test_init_reports_an_empty_folder(home, tmp_path):
    (tmp_path / "empty").mkdir()
    rep = bootstrap.init(tmp_path / "empty", crossdep=str(FAKE), echo=lambda m: None)
    assert not rep.ok and "no git repos" in rep.steps[-1].detail


def test_user_and_plugin_entries_ask_first(home, workspace, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        bootstrap.subprocess, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
    )
    monkeypatch.setattr(bootstrap, "claude_cli", lambda: "claude")
    monkeypatch.setattr(bootstrap.shutil, "which", lambda n, *a, **k: f"/usr/local/bin/{n}")
    asked: list[str] = []

    def no(q):
        asked.append(q)
        return False

    st = bootstrap.register_user(no)
    assert st.status == "skipped" and asked and calls == []
    st = bootstrap.install_plugin(no)
    assert st.status == "skipped" and len(asked) == 2 and calls == []
    st = bootstrap.install_plugin(lambda q: True)
    assert st.status == "ok" and calls[-1][:3] == ["claude", "plugin", "install"]


def test_plugin_needs_sarathi_on_path(home, monkeypatch):
    # issue #7: the plugin's MCP server and hook run a bare `sarathi`
    calls: list[list[str]] = []
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    monkeypatch.setattr(bootstrap, "claude_cli", lambda: "claude")
    monkeypatch.setattr(bootstrap.shutil, "which", lambda n, *a, **k: None)
    asked: list[str] = []
    st = bootstrap.install_plugin(lambda q: asked.append(q) or True)
    assert st.status == "failed" and "pipx install sarathi-agent" in st.detail and "--claude-code project" in st.detail
    assert asked == [] and calls == []
    # the project entry still works from an unactivated virtualenv: it uses this interpreter's full path
    cmd = bootstrap.mcp_command()
    assert cmd[1:] == ["-m", "sarathi", "mcp"] and Path(cmd[0]).is_absolute()


# ----------------------------------------------------------------------------- refresh


def test_refresh_rescans_when_code_moved_and_picks_up_new_repos(home, workspace, tmp_path):
    assert bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None).ok
    assert len(_scans(tmp_path)) == 1
    # nothing changed: crossdep_for uses the database as is
    db, binary = bootstrap.crossdep_for(workspace / "web", echo=lambda m: None)
    assert len(_scans(tmp_path)) == 1 and binary == str(FAKE.resolve())
    # new commit: rescan before the run
    _commit(workspace / "web", "new.txt")
    bootstrap.crossdep_for(workspace / "web", echo=lambda m: None)
    assert len(_scans(tmp_path)) == 2
    # a new repo appears under the workspace
    _git_repo(workspace / "billing")
    rep = bootstrap.refresh(workspace, echo=lambda m: None)
    assert rep.ok and any("billing" in s.detail for s in rep.steps)
    assert "billing" in {Path(r).name for r in Config.load().workspaces[0].repos}


def test_crossdep_for_outside_any_workspace(home, tmp_path):
    assert bootstrap.crossdep_for(tmp_path, echo=lambda m: None) is None


def test_init_warns_about_same_named_services_across_repos(home, workspace, monkeypatch):
    from sarathi import impact

    monkeypatch.setattr(impact.CrossdepGraph, "name_collisions", lambda self: {"user": ["sock-shop"]})
    rep = bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None)
    warn = [s.detail for s in rep.steps if s.status == "warn"]
    assert any("user (also in sock-shop)" in w and "--exclude" in w for w in warn)


def test_init_lists_names_crossdep_keeps_apart(home, workspace, monkeypatch):
    # crossdep 0.2.3+ qualifies the ids, so there is nothing to warn about, only to list
    from sarathi import impact

    monkeypatch.setattr(impact.CrossdepGraph, "qualified_names", lambda self: {"user": ["robot-shop/user", "sock-shop/user"]})
    monkeypatch.setattr(impact.CrossdepGraph, "name_collisions", lambda self: {"user": ["sock-shop"]})
    rep = bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None)
    ok = [s.detail for s in rep.steps if s.status == "ok" and s.name == "crossdep scan"]
    assert any("1 name(s)" in d and "robot-shop/user and sock-shop/user" in d and d.endswith(": user") for d in ok)
    assert not any("same service names" in s.detail for s in rep.steps if s.status == "warn")


def test_split_names_notice_counts_and_names_every_one(home, workspace, monkeypatch):
    # sarathi#13: the count and the list agree, however many names there are
    from sarathi import impact

    names = [f"svc{i:02d}" for i in range(9)]
    split = {n: [f"robot-shop/{n}", f"sock-shop/{n}"] for n in names}
    monkeypatch.setattr(impact.CrossdepGraph, "qualified_names", lambda self: split)
    rep = bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None)
    line = next(s.detail for s in rep.steps if s.name == "crossdep scan" and "kept apart" in s.detail)
    assert line.startswith("9 name(s)") and all(n in line for n in names) and line.endswith("svc08")

    monkeypatch.setattr(bootstrap, "SPLIT_NAMES_SHOWN", 4)
    rep = bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", echo=lambda m: None)
    line = next(s.detail for s in rep.steps if s.name == "crossdep scan" and "kept apart" in s.detail)
    assert line.startswith("9 name(s)") and line.endswith("svc03 and 5 more")


def test_init_on_one_repo_keeps_its_mcp_json_out_of_git(home, tmp_path):
    repo = _git_repo(tmp_path / "solo")
    rep = bootstrap.init(repo, crossdep=str(FAKE), echo=lambda _: None)
    assert rep.ok, rep.to_dict()
    assert json.loads((repo / ".mcp.json").read_text())["mcpServers"]["sarathi"]
    entry = [st for st in rep.steps if st.name == "Claude Code entry"][0]
    assert "info/exclude" in entry.detail
    # nothing for a run's delivery to commit
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo, capture_output=True, text=True)
    assert status.stdout == ""
    # a rerun doesn't add the line twice
    bootstrap.init(repo, crossdep=str(FAKE), echo=lambda _: None)
    assert (repo / ".git" / "info" / "exclude").read_text().count("/.mcp.json") == 1


def test_init_leaves_a_tracked_mcp_json_alone(home, tmp_path):
    repo = _git_repo(tmp_path / "solo", {".mcp.json": '{"mcpServers": {"team": {"command": "x"}}}\n'})
    before = (repo / ".mcp.json").read_text()
    rep = bootstrap.init(repo, crossdep=str(FAKE), echo=lambda _: None)
    entry = [st for st in rep.steps if st.name == "Claude Code entry"][0]
    assert entry.status == "warn" and "part of the repo" in entry.detail
    assert (repo / ".mcp.json").read_text() == before


# ----------------------------------------------------------------------------- keeping the map current

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init(ws: Path) -> None:
    assert bootstrap.init(ws, crossdep=str(FAKE), claude_code="none", echo=lambda m: None).ok


def test_repo_state_counts_uncommitted_edits(tmp_path):
    repo = _git_repo(tmp_path / "r", {"README.md": "x\n", ".gitignore": "build/\n"})
    head = _git(repo, "rev-parse", "HEAD")
    assert repo_state(repo) == head
    (repo / "README.md").write_text("changed\n")
    edited = repo_state(repo)
    assert edited.startswith(head + "+edits:")
    (repo / "README.md").write_text("changed again\n")
    assert repo_state(repo) not in (head, edited)
    (repo / "README.md").write_text("x\n")
    assert repo_state(repo) == head
    # an ignored file is not a change; an untracked one is
    (repo / "build").mkdir()
    (repo / "build" / "out.bin").write_text("z")
    assert repo_state(repo) == head
    (repo / "new.py").write_text("print(1)\n")
    assert repo_state(repo) != head
    assert repo_state(tmp_path) == ""  # not a repo


def test_uncommitted_edit_triggers_a_rescan_before_a_run(home, workspace, tmp_path):
    _init(workspace)
    bootstrap.crossdep_for(workspace / "web", echo=lambda m: None)
    assert len(_scans(tmp_path)) == 1
    (workspace / "web" / "README.md").write_text("edited, not committed\n")
    lines: list[str] = []
    bootstrap.crossdep_for(workspace / "web", echo=lines.append)
    assert len(_scans(tmp_path)) == 2 and any("code changed in web" in ln for ln in lines)
    # same edits, nothing new: no second rescan
    bootstrap.crossdep_for(workspace / "web", echo=lambda m: None)
    assert len(_scans(tmp_path)) == 2
    # the auto rescan never fetches
    assert not any("git fetch" in ln for ln in lines)


def test_new_repo_is_picked_up_before_a_run_but_excluded_ones_are_not(home, workspace, tmp_path):
    assert bootstrap.init(workspace, crossdep=str(FAKE), claude_code="none", exclude=["scratch"], echo=lambda m: None).ok
    _git_repo(workspace / "scratch")
    bootstrap.crossdep_for(workspace / "web", echo=lambda m: None)
    assert len(_scans(tmp_path)) == 1  # excluded: nothing to do
    _git_repo(workspace / "billing")
    lines: list[str] = []
    bootstrap.crossdep_for(workspace / "web", echo=lines.append)
    assert len(_scans(tmp_path)) == 2 and any("new repo(s) billing" in ln for ln in lines)
    repos = {Path(r).name for r in Config.load().workspaces[0].repos}
    assert "billing" in repos and "scratch" not in repos


def _with_upstream(tmp_path: Path, workspace: Path) -> tuple[Path, Path]:
    """Give workspace/web an origin, then push a commit to origin from another clone."""
    origin = tmp_path / "origin.git"
    web = workspace / "web"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(web, "remote", "add", "origin", str(origin))
    _git(web, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "teammate"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    _commit(other, "teammate.txt")
    _git(other, "push", "-q", "origin", "main")
    return origin, web


def test_refresh_fetches_and_reports_repos_behind_without_touching_them(home, workspace, tmp_path):
    _init(workspace)
    _, web = _with_upstream(tmp_path, workspace)
    head, branch = _git(web, "rev-parse", "HEAD"), _git(web, "branch", "--show-current")
    (web / "README.md").write_text("my edit\n")
    lines: list[str] = []
    rep = bootstrap.refresh(workspace, echo=lines.append)
    assert rep.ok
    assert any(s.name == "git fetch" and s.status == "ok" for s in rep.steps)
    warn = [s.detail for s in rep.steps if s.name == "upstream" and s.status == "warn"]
    assert warn and "web by 1 commit(s)" in warn[0]
    # nothing in the work tree or the local branch moved
    assert _git(web, "rev-parse", "HEAD") == head and _git(web, "branch", "--show-current") == branch
    assert not (web / "teammate.txt").exists() and (web / "README.md").read_text() == "my edit\n"
    assert _git(web, "rev-parse", "origin/main") != head
    ws = Config.load().workspaces[0]
    assert ws.behind == {str(web.resolve()): 1} and ws.fetched_at
    # a run sees the same, from local refs only
    lag, fetched_at = workspace_lag(web)
    assert lag == {"web": 1} and fetched_at == ws.fetched_at


def test_refresh_fetches_a_repo_on_the_same_run_that_adds_it(home, workspace, tmp_path):
    # sarathi#14: a repo cloned in after init is fetched by the refresh that picks it up
    _init(workspace)
    origin = tmp_path / "billing.git"
    seed = _git_repo(tmp_path / "seed")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "-u", "origin", "main")
    billing = workspace / "billing"
    subprocess.run(["git", "clone", "-q", str(origin), str(billing)], check=True)
    _commit(seed, "later.txt")
    _git(seed, "push", "-q", "origin", "main")  # billing's clone is now one commit behind
    before = len(Config.load().workspaces[0].repos)
    rep = bootstrap.refresh(workspace, echo=lambda m: None)
    assert rep.ok
    fetch = next(s.detail for s in rep.steps if s.name == "git fetch")
    assert fetch.startswith(f"{before + 1} repo(s)")
    ws = Config.load().workspaces[0]
    assert str(billing.resolve()) in ws.repos and ws.behind.get(str(billing.resolve())) == 1


def test_refresh_no_fetch_skips_the_network(home, workspace, tmp_path):
    _init(workspace)
    _with_upstream(tmp_path, workspace)
    rep = bootstrap.refresh(workspace, echo=lambda m: None, fetch_remotes=False)
    assert rep.ok and not any(s.name == "git fetch" for s in rep.steps)
    assert Config.load().workspaces[0].behind == {}  # origin/main was never fetched


def test_a_failing_fetch_warns_and_the_rescan_goes_on(home, workspace, tmp_path):
    _init(workspace)
    _git(workspace / "web", "remote", "add", "origin", str(tmp_path / "no-such-remote.git"))
    rep = bootstrap.refresh(workspace, echo=lambda m: None)
    assert rep.ok
    warn = [s.detail for s in rep.steps if s.name == "git fetch"]
    assert warn and "could not fetch web" in warn[0]
    assert len(_scans(tmp_path)) == 2


def test_fetch_never_prompts_and_hides_credentials(tmp_path):
    repo = _git_repo(tmp_path / "r")
    _git(repo, "remote", "add", "origin", "https://user:s3cret-token@127.0.0.1:9/nope.git")
    why = fetch(repo, timeout=30)
    assert why and "s3cret-token" not in why
