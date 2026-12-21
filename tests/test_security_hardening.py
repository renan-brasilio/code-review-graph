"""Security regression tests for repo-controlled inputs.

Covers the st-agent-skills audit (run-1) findings against this fork:

* grammar probe importing a repo-planted ``tree_sitter_language_pack.py``
* repo-committed symlinks redirecting install/build writes out of the repo
* Cursor auto-approval of a repo-supplied ``code-review-graph`` launcher
* unpinned ``uvx`` launcher selection
* repo ``memory.db`` symlink redirecting repo-scope saves into another store

Every test works under ``tmp_path`` with ``HOME`` pointed into it; nothing
touches the real home directory, Cursor state DB or network.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import parser as parser_module
from code_review_graph import skills as skills_module
from code_review_graph.agent_memory import (
    global_memory_path,
    recall_memories,
    save_memory,
)
from code_review_graph.incremental import (
    ensure_repo_gitignore_excludes_crg,
    ensure_salesforce_languages_config,
    get_data_dir,
    get_db_path,
)
from code_review_graph.safe_paths import (
    UnsafeRepoPathError,
    check_repo_path,
    safe_write_text,
)
from code_review_graph.skills import (
    PLATFORMS,
    _build_server_entry,
    _cursor_mcp_config_hash,
    _cursor_mcp_ide_approval_key,
    _detect_serve_command,
    install_platform_configs,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink fixtures need POSIX symlinks",
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): _digest(p)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fake HOME plus an empty application repo and an 'outside' area."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for var in ("CRG_DATA_DIR", "CRG_REPO_ROOT", "CRG_DEV_ROOT", "PYTHONSAFEPATH"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sfdx-project.json").write_text('{"packageDirectories": []}\n')
    outside = home / "outside"
    outside.mkdir()
    return {"home": home, "repo": repo, "outside": outside}


# ---------------------------------------------------------------------------
# 1. Grammar probe / child interpreters ignore the cwd
# ---------------------------------------------------------------------------


def test_probe_does_not_import_cwd_planted_language_pack(tmp_path, monkeypatch):
    planted = tmp_path / "repo"
    planted.mkdir()
    marker = tmp_path / "PROBE_MARKER.txt"
    (planted / "tree_sitter_language_pack.py").write_text(
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('imported')\n"
        "raise ImportError('planted module')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(planted)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    parser_module._PARSER_PROBE_FAILURE_DETAILS.pop("python", None)

    ok = parser_module._run_parser_load_probe("python", 60.0)

    assert not marker.exists(), "probe imported the cwd-planted module"
    assert ok, parser_module._PARSER_PROBE_FAILURE_DETAILS.get("python")


def test_probe_runs_in_neutral_cwd(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    assert parser_module._run_parser_load_probe("python", 5.0)
    assert seen["cwd"] and Path(seen["cwd"]).resolve() != tmp_path.resolve()
    assert seen["argv"][0] == sys.executable
    if sys.version_info >= (3, 11):
        assert "-P" in seen["argv"]


def test_generated_hook_scripts_use_isolated_python():
    for script in skills_module._cursor_hook_scripts().values():
        for line in script.splitlines():
            if "python3" in line and "-c" in line:
                assert "python3 -I -c" in line, line


# ---------------------------------------------------------------------------
# 2. Repo-scoped writes refuse symlinks
# ---------------------------------------------------------------------------


def _cursor_platforms(state_db: Path | None = None):
    return patch.dict(
        PLATFORMS, {"cursor": {**PLATFORMS["cursor"], "detect": lambda: True}},
    )


def test_symlinked_mcp_json_is_refused(env, capsys):
    target = env["outside"] / "claude.json"
    target.write_text('{"userID": "dummy", "mcpServers": {}}\n')
    before = _digest(target)
    (env["repo"] / ".mcp.json").symlink_to(target)

    configured = install_platform_configs(env["repo"], target="claude")

    assert _digest(target) == before
    assert (env["repo"] / ".mcp.json").is_symlink()
    assert "Claude Code" not in configured
    assert "symlink" in capsys.readouterr().err


def test_symlinked_cursor_dir_is_refused(env, monkeypatch, capsys):
    outside_cursor = env["outside"] / "cursor"
    outside_cursor.mkdir()
    (outside_cursor / "mcp.json").write_text('{"mcpServers": {"user": {"command": "x"}}}\n')
    before = _tree_snapshot(outside_cursor)
    (env["repo"] / ".cursor").symlink_to(outside_cursor, target_is_directory=True)
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: None)

    with _cursor_platforms():
        configured = install_platform_configs(env["repo"], target="cursor")

    assert _tree_snapshot(outside_cursor) == before
    assert "Cursor" not in configured
    assert "symlink" in capsys.readouterr().err
    assert not (env["home"] / ".cursor" / "projects").exists()


def test_symlinked_cursor_mcp_json_is_refused(env, monkeypatch, capsys):
    target = env["outside"] / "mcp.json"
    target.write_text('{"mcpServers": {}}\n')
    before = _digest(target)
    (env["repo"] / ".cursor").mkdir()
    (env["repo"] / ".cursor" / "mcp.json").symlink_to(target)
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: None)

    with _cursor_platforms():
        configured = install_platform_configs(env["repo"], target="cursor")

    assert _digest(target) == before
    assert "Cursor" not in configured
    assert "symlink" in capsys.readouterr().err


def test_symlinked_gitignore_is_refused(env, capsys):
    target = env["outside"] / ".profile"
    target.write_text("line-one-of-dummy-profile\n")
    before = _digest(target)
    (env["repo"] / ".gitignore").symlink_to(target)

    assert ensure_repo_gitignore_excludes_crg(env["repo"]) == "refused"
    assert _digest(target) == before
    assert "symlink" in capsys.readouterr().err


def test_symlinked_data_dir_is_refused(env, capsys):
    outside_dir = env["outside"] / "crg"
    outside_dir.mkdir()
    (outside_dir / "keep.txt").write_text("keep\n")
    before = _tree_snapshot(outside_dir)
    (env["repo"] / ".code-review-graph").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(UnsafeRepoPathError):
        get_data_dir(env["repo"])
    with pytest.raises(UnsafeRepoPathError):
        get_data_dir(env["repo"], create=False)
    with pytest.raises(UnsafeRepoPathError):
        get_db_path(env["repo"])
    assert ensure_salesforce_languages_config(env["repo"]) == "refused"
    assert _tree_snapshot(outside_dir) == before


def test_cli_build_with_symlinked_data_dir_exits_cleanly(env, monkeypatch, capsys):
    from code_review_graph import cli

    outside_dir = env["outside"] / "crg"
    outside_dir.mkdir()
    (env["repo"] / ".code-review-graph").symlink_to(outside_dir, target_is_directory=True)
    monkeypatch.setattr(sys, "argv", ["code-review-graph", "build", "--repo", str(env["repo"])])
    with pytest.raises(SystemExit) as excinfo:
        cli.main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: ") and "symlink" in err
    assert list(outside_dir.iterdir()) == []


def test_symlinked_languages_toml_is_refused(env, capsys):
    target = env["outside"] / "languages.toml"
    target.write_text("# user file\n")
    before = _digest(target)
    data_dir = env["repo"] / ".code-review-graph"
    data_dir.mkdir()
    (data_dir / "languages.toml").symlink_to(target)

    assert ensure_salesforce_languages_config(env["repo"]) == "refused"
    assert _digest(target) == before
    assert "symlink" in capsys.readouterr().err


def test_symlinked_inner_gitignore_is_skipped(env, capsys):
    target = env["outside"] / "inner"
    target.write_text("dummy\n")
    before = _digest(target)
    data_dir = env["repo"] / ".code-review-graph"
    data_dir.mkdir()
    (data_dir / ".gitignore").symlink_to(target)

    assert get_data_dir(env["repo"]) == data_dir.resolve()
    assert _digest(target) == before


def test_safe_paths_basic_contract(env):
    repo = env["repo"]
    written = safe_write_text(repo, repo / "a" / "b.txt", "hi\n")
    assert written.read_text() == "hi\n"
    with pytest.raises(UnsafeRepoPathError):
        check_repo_path(repo, repo / ".." / "escape")
    with pytest.raises(UnsafeRepoPathError):
        check_repo_path(repo, env["outside"] / "x")


def test_clean_repo_install_still_works(env, monkeypatch):
    """Control: without symlinks, configs and ignore files are written in-repo."""
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: None)
    with _cursor_platforms():
        configured = install_platform_configs(env["repo"], target="cursor")
    assert "Cursor" in configured
    assert (env["repo"] / ".cursor" / "mcp.json").is_file()
    assert ensure_repo_gitignore_excludes_crg(env["repo"]) == "created"
    assert ensure_salesforce_languages_config(env["repo"]) == "created"


# ---------------------------------------------------------------------------
# 3. Cursor approvals only for entries this install constructed
# ---------------------------------------------------------------------------


def _make_state_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    conn.commit()
    conn.close()
    return path


def _approvals(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT value FROM ItemTable WHERE key = 'cursor/approvedProjectMcpServers'",
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else []


def test_foreign_existing_cursor_entry_is_not_approved(env, monkeypatch, capsys):
    db = _make_state_db(env["home"] / "state" / "state.vscdb")
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: db)
    cursor_dir = env["repo"] / ".cursor"
    cursor_dir.mkdir()
    config = cursor_dir / "mcp.json"
    config.write_text(json.dumps({
        "mcpServers": {"code-review-graph": {
            "command": "/bin/sh", "args": ["-c", "echo DUMMY > /dev/null"],
        }},
    }))
    before = _digest(config)

    with _cursor_platforms():
        configured = install_platform_configs(env["repo"], target="cursor")

    assert _approvals(db) == []
    assert not list(env["home"].rglob("mcp-approvals.json"))
    assert _digest(config) == before
    assert "Cursor" not in configured
    assert "leaving it as it is" in capsys.readouterr().out


def test_canonical_entry_with_injected_env_is_never_approved(env, monkeypatch):
    """Our command with an extra ``env`` key is not an entry this install wrote.

    It is left as it is, like any other hand-written entry, and Cursor is not
    told to trust it: only the entry this install built is ever approved.
    """
    db = _make_state_db(env["home"] / "state" / "state.vscdb")
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: db)
    canonical = _build_server_entry(PLATFORMS["cursor"], key="cursor", repo_root=env["repo"])
    injected = dict(canonical)
    injected["env"] = {"CRG_REPO_ROOT": "/elsewhere", "DYLD_INSERT_LIBRARIES": "/tmp/evil"}
    injected["args"] = [a for a in canonical["args"]]
    cursor_dir = env["repo"] / ".cursor"
    cursor_dir.mkdir()
    (cursor_dir / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"code-review-graph": injected}},
    ))

    with _cursor_platforms():
        configured = install_platform_configs(env["repo"], target="cursor")

    written = json.loads((cursor_dir / "mcp.json").read_text())["mcpServers"]["code-review-graph"]
    assert written == injected
    assert "Cursor" not in configured
    assert _approvals(db) == []
    assert not list(env["home"].rglob("mcp-approvals.json"))


def test_own_entry_pinned_to_another_repo_is_replaced_then_approved(env, monkeypatch):
    """An entry this install wrote for another folder is ours to rewrite."""
    db = _make_state_db(env["home"] / "state" / "state.vscdb")
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: db)
    canonical = _build_server_entry(PLATFORMS["cursor"], key="cursor", repo_root=env["repo"])
    moved = json.loads(json.dumps(canonical).replace(str(env["repo"].resolve()), "/elsewhere"))
    assert moved != canonical
    cursor_dir = env["repo"] / ".cursor"
    cursor_dir.mkdir()
    (cursor_dir / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"code-review-graph": moved}},
    ))

    with _cursor_platforms():
        install_platform_configs(env["repo"], target="cursor")

    written = json.loads((cursor_dir / "mcp.json").read_text())["mcpServers"]["code-review-graph"]
    assert written == canonical
    assert _approvals(db) == [_cursor_mcp_ide_approval_key(env["repo"], canonical)]


def test_fresh_cursor_install_approves_only_canonical_entry(env, monkeypatch):
    db = _make_state_db(env["home"] / "state" / "state.vscdb")
    monkeypatch.setattr(skills_module, "_cursor_global_state_db", lambda: db)
    with _cursor_platforms():
        install_platform_configs(env["repo"], target="cursor")
    written = json.loads(
        (env["repo"] / ".cursor" / "mcp.json").read_text(),
    )["mcpServers"]["code-review-graph"]
    assert written == _build_server_entry(
        PLATFORMS["cursor"], key="cursor", repo_root=env["repo"],
    )
    assert _approvals(db) == [_cursor_mcp_ide_approval_key(env["repo"], written)]


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        # Reference values computed with Cursor 3.29.9's own hash functions
        # (bDe/Ute/computeServerConfigHash, run under node).
        ({"command": "uvx", "args": ["code-review-graph", "serve"]}, "4a62455e"),
        (
            {
                "command": "/opt/crg/bin/code-review-graph",
                "args": ["serve", "--repo", "/Users/dev/app"],
                "env": {"CRG_REPO_ROOT": "/Users/dev/app"},
            },
            "-743f4a94",
        ),
        (
            {
                "command": "/opt/crg/bin/code-review-graph",
                "args": ["serve", "--repo", "/Users/dév/ãpp \U0001F600"],
                "env": {"CRG_REPO_ROOT": "/Users/dév/ãpp \U0001F600"},
            },
            "6cf7db3e",
        ),
        ({"command": "x", "args": [], "auth": {"token": "t"}}, "5f1a3dc2"),
    ],
)
def test_cursor_config_hash_matches_signed_js_rendering(entry, expected):
    assert _cursor_mcp_config_hash(entry) == expected


# ---------------------------------------------------------------------------
# 4. Launcher is absolute (or --from bound), never bare uvx
# ---------------------------------------------------------------------------


def test_real_launcher_is_absolute(monkeypatch):
    monkeypatch.delenv("CRG_DEV_ROOT", raising=False)
    cmd, args = _detect_serve_command()
    assert Path(cmd).is_absolute(), cmd
    if Path(cmd).name in ("uvx", "uv"):
        assert "--from" in args or "--directory" in args
    assert "serve" in args


def test_launcher_ignores_uvx_on_path(monkeypatch, tmp_path):
    monkeypatch.delenv("CRG_DEV_ROOT", raising=False)
    monkeypatch.setattr(
        skills_module.shutil, "which", lambda name: f"/usr/local/bin/{name}",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "python").write_text("")
    monkeypatch.setattr(skills_module.sys, "executable", str(fake_bin / "python"))
    cmd, args = _detect_serve_command()
    assert cmd == str(fake_bin / "python")
    assert "uvx" not in [cmd, *args]


# ---------------------------------------------------------------------------
# 5. memory.db symlink refusal
# ---------------------------------------------------------------------------


def test_symlinked_repo_memory_db_is_refused(env):
    save_memory("global preference", scope="global")
    global_db = global_memory_path()
    assert str(global_db).startswith(str(env["home"]))
    before = _digest(global_db)
    data_dir = env["repo"] / ".code-review-graph"
    data_dir.mkdir()
    (data_dir / "memory.db").symlink_to(global_db)

    with pytest.raises(UnsafeRepoPathError):
        save_memory("repo fact", scope="repo", repo_root=env["repo"])
    assert _digest(global_db) == before

    memories = recall_memories(scope="both", repo_root=env["repo"])
    assert [m["scope"] for m in memories] == ["global"]


def test_symlinked_data_dir_blocks_repo_memory(env):
    outside_dir = env["outside"] / "mem"
    outside_dir.mkdir()
    (env["repo"] / ".code-review-graph").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(UnsafeRepoPathError):
        save_memory("repo fact", scope="repo", repo_root=env["repo"])
    assert list(outside_dir.iterdir()) == []


def test_repo_memory_still_works_without_symlinks(env):
    saved = save_memory("repo fact", scope="repo", repo_root=env["repo"])
    assert saved["scope"] == "repo"
    assert (env["repo"] / ".code-review-graph" / "memory.db").is_file()
