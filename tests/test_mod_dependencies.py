"""Dependency resolution with exact fake releases and no downloads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mcpanel.core.mod_dependencies import resolve_required_dependencies


def dependency(project: str, version: str | None = None, kind: str = "required") -> dict:
    return {"project_id": project, "version_id": version, "dependency_type": kind}


def release(project: str, dependencies: list[dict], version: str | None = None) -> dict:
    return {
        "project_id": project, "id": version or f"{project}1",
        "game_versions": ["1.21.1"], "loaders": ["fabric"],
        "files": [{"hashes": {"sha1": f"hash-{project.lower()}"}}],
        "dependencies": dependencies,
    }


@pytest.fixture
def graph() -> SimpleNamespace:
    root = release("A", [dependency("C", "C1")])
    releases = {
        "C1": release("C", [dependency("D", "D1")]),
        "D1": release("D", []),
    }
    projects = {name: {"id": name, "title": name, "server_side": "required"} for name in ("C", "D", "E")}
    provider = SimpleNamespace(
        version=AsyncMock(side_effect=releases.__getitem__),
        versions=AsyncMock(side_effect=lambda project, _mc, _loader: [releases[f"{project}1"]]),
        project=AsyncMock(side_effect=projects.__getitem__),
    )
    return SimpleNamespace(root=root, releases=releases, projects=projects, provider=provider)


def resolve(graph: SimpleNamespace, **kwargs: object) -> tuple:
    options = {
        "installed_projects": set(),
        "reserved_projects": set(),
        "local_hashes": {"hash-c"},
    }
    options.update(kwargs)
    return asyncio.run(resolve_required_dependencies(
        graph.provider, graph.root, "1.21.1", "fabric", **options,
    ))


def test_local_release_still_resolves_pinned_transitive_dependency(graph: SimpleNamespace) -> None:
    resolved, projects, skipped = resolve(graph)
    assert [item["id"] for item in resolved] == ["D1"]
    assert [project["id"] for project in projects] == ["D"]
    assert {"project_id": "C", "version_id": "C1", "reason": "local file present"} in skipped
    assert [call.args for call in graph.provider.version.await_args_list] == [("C1",), ("D1",)]
    graph.provider.versions.assert_not_awaited()


def test_shared_transitive_dependency_is_scheduled_once(graph: SimpleNamespace) -> None:
    graph.root["dependencies"] += [dependency("E"), dependency("D", "D1")]
    graph.releases["E1"] = release("E", [dependency("D", "D1")])
    resolved, _, _ = resolve(graph, local_hashes={"hash-c", "hash-e"})
    assert [item["id"] for item in resolved] == ["D1"]
    assert sum(call.args == ("D1",) for call in graph.provider.version.await_args_list) == 1


def test_local_cycle_is_rejected(graph: SimpleNamespace) -> None:
    graph.releases["D1"]["dependencies"] = [dependency("C", "C1")]
    with pytest.raises(ValueError, match="circular"):
        resolve(graph, local_hashes={"hash-c", "hash-d"})


def test_optional_dependencies_of_local_release_are_ignored(graph: SimpleNamespace) -> None:
    graph.releases["C1"]["dependencies"] += [
        dependency("optional", kind="optional"),
        dependency("incompatible", kind="incompatible"),
    ]
    resolved, _, _ = resolve(graph)
    assert [item["id"] for item in resolved] == ["D1"]
    assert [call.args for call in graph.provider.version.await_args_list] == [("C1",), ("D1",)]
    graph.provider.versions.assert_not_awaited()


@pytest.mark.parametrize("field", ["game_versions", "loaders"])
def test_transitive_compatibility_is_checked(graph: SimpleNamespace, field: str) -> None:
    graph.releases["D1"][field] = ["incompatible"]
    with pytest.raises(ValueError, match="incompatible"):
        resolve(graph)


def test_known_client_only_transitive_dependency_is_rejected(graph: SimpleNamespace) -> None:
    graph.projects["D"]["server_side"] = "unsupported"
    with pytest.raises(ValueError, match="server"):
        resolve(graph)


def test_pinned_transitive_release_conflict_is_rejected(graph: SimpleNamespace) -> None:
    graph.root["dependencies"].append(dependency("D", "D2"))
    graph.releases["D2"] = release("D", [], "D2")
    with pytest.raises(ValueError, match="two different versions"):
        resolve(graph)


@pytest.mark.parametrize("kind", ["installed_projects", "reserved_projects"])
def test_already_satisfied_transitive_dependency_is_not_scheduled(
    graph: SimpleNamespace, kind: str,
) -> None:
    resolved, _, skipped = resolve(graph, **{kind: {"D"}})
    assert resolved == []
    assert any(item["project_id"] == "D" for item in skipped)
    graph.provider.version.assert_awaited_once_with("C1")


def test_installed_transitive_release_conflict_is_rejected(graph: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="already installed"):
        resolve(graph, installed_projects={"D"}, installed_versions={"D": "D2"})


def test_version_only_dependency_and_project_reference_are_deduplicated(graph: SimpleNamespace) -> None:
    graph.releases["C1"]["dependencies"] = [{"version_id": "D1", "dependency_type": "required"}]
    graph.root["dependencies"].append(dependency("D", "D1"))
    resolved, _, _ = resolve(graph)
    assert [item["id"] for item in resolved] == ["D1"]
    assert sum(call.args == ("D1",) for call in graph.provider.version.await_args_list) == 1
