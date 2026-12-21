"""Salesforce metadata nodes stay in the graph across an incremental update.

Field, Flow and Object nodes come from metadata XML, which has no parser
language, so their files are never in the parseable inventory. Since
``GraphStore.get_all_files`` lists every path that holds a node, stale-file
reconciliation saw those paths as deleted files and dropped their nodes on
every update, and the metadata indexer then wrote them all again.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    _reconcile_stale_files,
    full_build,
    get_db_path,
    incremental_update,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture
def sf_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    default = repo / "force-app" / "main" / "default"
    (default / "classes").mkdir(parents=True)
    shutil.copytree(FIXTURES / "salesforce" / "flows", default / "flows")
    shutil.copytree(FIXTURES / "salesforce" / "objects", default / "objects")
    for source in (FIXTURES / "apex" / "acceptance_package_fixture").glob("*.cls"):
        shutil.copy(source, default / "classes" / source.name)
    (repo / "sfdx-project.json").write_text(
        '{"packageDirectories": [{"path": "force-app", "default": true}]}\n',
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _metadata_rows(store: GraphStore) -> set[tuple[str, str]]:
    return {
        (node.kind, node.qualified_name)
        for node in store.get_nodes_by_language("salesforce_metadata")
    }


def test_an_update_leaves_metadata_nodes_in_place(sf_repo: Path) -> None:
    store = GraphStore(get_db_path(sf_repo))
    try:
        full_build(sf_repo, store)
        before = _metadata_rows(store)
        assert {kind for kind, _ in before} >= {"Field", "SalesforceFlow", "Object"}

        changed = next((sf_repo / "force-app").rglob("*Utility.cls"))
        changed.write_text(changed.read_text(encoding="utf-8") + "\n// touched\n", "utf-8")
        result = incremental_update(sf_repo, store)

        assert result["stale_files_removed"] == 0, result
        assert _metadata_rows(store) == before
    finally:
        store.close()


def test_reconciliation_does_not_list_metadata_files_as_stale(sf_repo: Path) -> None:
    store = GraphStore(get_db_path(sf_repo))
    try:
        full_build(sf_repo, store)
        owned = set(store.get_file_paths_for_language("salesforce_metadata"))
        assert owned

        stale = _reconcile_stale_files(sf_repo, store, remove=False)

        assert not owned & set(stale), stale
    finally:
        store.close()
