from __future__ import annotations

import subprocess
import json
import sys

import pytest

from bin import memorybox, project_memory, storage
from bin.ports import ProjectMemoryConflict


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    )


def _repository(path):
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "config", "user.name", "Memory Test")
    _git(path, "config", "user.email", "memory-test@example.invalid")
    (path / "tracked.txt").write_text("fixture")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "--quiet", "-m", "fixture")


class TestProjectIdentity:
    def test_git_command_failure_is_reported_as_missing_identity(self, tmp_path, monkeypatch):
        def fail(*args, **kwargs):
            raise OSError("git unavailable")

        monkeypatch.setattr(memorybox.subprocess, "run", fail)

        with pytest.raises(memorybox.ProjectIdentityError, match="cannot identify"):
            memorybox.resolve_project(tmp_path)

    def test_a_subdirectory_resolves_to_the_repository_identity(self, tmp_path):
        root = tmp_path / "repo"
        _repository(root)
        nested = root / "src" / "module"
        nested.mkdir(parents=True)

        from_root = memorybox.resolve_project(root)
        from_nested = memorybox.resolve_project(nested)

        assert from_root.project_id == from_nested.project_id
        assert from_root.name == from_nested.name == "repo"

    def test_worktrees_share_the_git_common_directory_identity(self, tmp_path):
        root = tmp_path / "repo"
        worktree = tmp_path / "repo-worktree"
        _repository(root)
        _git(root, "worktree", "add", "--quiet", "--detach", str(worktree))

        assert memorybox.resolve_project(root).project_id == (
            memorybox.resolve_project(worktree).project_id
        )

    def test_non_git_directory_requires_an_explicit_valid_project_id(self, tmp_path):
        with pytest.raises(memorybox.ProjectIdentityError, match="--project-id"):
            memorybox.resolve_project(tmp_path)

        identity = memorybox.resolve_project(tmp_path, project_id="docs-site")

        assert identity.project_id == "docs-site"

    @pytest.mark.parametrize("project_id", ["../repo", "", "UpperCase", "bad id", "x" * 65])
    def test_explicit_project_id_is_allowlisted(self, tmp_path, project_id):
        with pytest.raises(memorybox.ProjectIdentityError, match="project id"):
            memorybox.resolve_project(tmp_path, project_id=project_id)


@pytest.fixture
def memory_store(tmp_data_dir):
    store = storage.SqliteProjectMemoryStore.open(
        tmp_data_dir / "interagents.sqlite3",
    )
    yield store
    store.close()


class TestProjectMemory:
    def test_additive_memory_schema_does_not_advance_database_version(self, tmp_data_dir):
        connection = storage.connect(tmp_data_dir / "schema.sqlite3")
        try:
            version = connection.execute("pragma user_version").fetchone()[0]
            tables = {row[0] for row in connection.execute(
                "select name from sqlite_master where type = 'table'",
            )}
        finally:
            connection.close()

        assert version == storage.SCHEMA_VERSION
        assert "project_memory" in tables

    def test_sections_are_saved_and_read_as_separate_revisioned_entries(self, memory_store):
        overview = memorybox.save(
            memory_store, project_id="git-example", section="overview",
            content="A local collaboration bus.", author="codex-main",
            expected_revision=0, changed_at="2026-12-04T10:00:00+00:00",
        )
        rules = memorybox.save(
            memory_store, project_id="git-example", section="rules",
            content="Keep the protocol agent-neutral.", author="claude-main",
            expected_revision=0, changed_at="2026-12-04T10:01:00+00:00",
        )

        assert (overview.revision, overview.author) == (1, "codex-main")
        assert (rules.revision, rules.author) == (1, "claude-main")
        assert memorybox.current(memory_store, "git-example", "overview") == overview
        assert memorybox.current(memory_store, "git-example", "rules") == rules
        assert memorybox.current(memory_store, "git-example", "handoff") is None
        assert memory_store.sections("git-example") == [overview, rules]

    def test_stale_writer_cannot_overwrite_a_newer_revision(self, memory_store):
        first = memorybox.save(
            memory_store, project_id="repo", section="handoff", content="first",
            author="codex", expected_revision=0, changed_at="2026-12-04T10:00:00+00:00",
        )
        memorybox.save(
            memory_store, project_id="repo", section="handoff", content="second",
            author="claude", expected_revision=1, changed_at="2026-12-04T10:01:00+00:00",
        )

        with pytest.raises(ProjectMemoryConflict) as error:
            memorybox.save(
                memory_store, project_id="repo", section="handoff", content="stale",
                author="kiro", expected_revision=first.revision,
                changed_at="2026-12-04T10:02:00+00:00",
            )

        assert error.value.actual_revision == 2
        assert memorybox.current(memory_store, "repo", "handoff").content == "second"
        assert [row.content for row in memorybox.history(
            memory_store, "repo", "handoff", limit=10,
        )] == ["second", "first"]

    @pytest.mark.parametrize("section", ["", "prompt", "Rules"])
    def test_unknown_section_is_rejected(self, memory_store, section):
        with pytest.raises(memorybox.ProjectMemoryError, match="section"):
            memorybox.current(memory_store, "repo", section)

    @pytest.mark.parametrize("content", ["", " \n ", "x\x00y", "x" * (memorybox.MAX_CONTENT_CHARS + 1)])
    def test_empty_nul_or_oversized_content_is_rejected(self, memory_store, content):
        with pytest.raises(memorybox.ProjectMemoryError, match="content"):
            memorybox.save(
                memory_store, project_id="repo", section="overview", content=content,
                author="codex", expected_revision=0,
                changed_at="2026-12-04T10:00:00+00:00",
            )

    @pytest.mark.parametrize("expected_revision", [-1, True, "0"])
    def test_revision_must_be_a_nonnegative_integer(self, memory_store, expected_revision):
        with pytest.raises(memorybox.ProjectMemoryError, match="revision"):
            memorybox.save(
                memory_store, project_id="repo", section="overview", content="valid",
                author="codex", expected_revision=expected_revision,
                changed_at="2026-12-04T10:00:00+00:00",
            )

    def test_invalid_author_and_timestamp_are_rejected(self, memory_store):
        with pytest.raises(memorybox.ProjectMemoryError, match="author"):
            memorybox.save(
                memory_store, project_id="repo", section="overview", content="valid",
                author="contains\nnewline", expected_revision=0, changed_at="T",
            )
        with pytest.raises(memorybox.ProjectMemoryError, match="changed_at"):
            memorybox.save(
                memory_store, project_id="repo", section="overview", content="valid",
                author="codex", expected_revision=0, changed_at=" ",
            )

    def test_history_limits_and_project_ids_are_validated(self, memory_store):
        for limit in (0, True, 1001):
            with pytest.raises(memorybox.ProjectMemoryError, match="history limit"):
                memorybox.history(memory_store, "repo", "overview", limit=limit)
        with pytest.raises(memorybox.ProjectMemoryError, match="project id"):
            memorybox.sections(memory_store, "../unsafe")


class TestProjectMemoryCli:
    def test_cli_reads_missing_memory_and_sets_then_refuses_stale_revision(
        self, tmp_path, monkeypatch, capsys,
    ):
        root = tmp_path / "repo"
        _repository(root)
        monkeypatch.chdir(root)
        monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "data"))

        monkeypatch.setattr(sys, "argv", ["project-memory", "show"])
        assert project_memory.main() == 0
        empty = json.loads(capsys.readouterr().out)
        assert empty["sections"] == []
        assert "untrusted context" in empty["warning"]

        monkeypatch.setattr(sys, "argv", [
            "project-memory", "set", "overview", "--text", "Project overview",
            "--expected-revision", "0",
        ])
        assert project_memory.main() == 0
        saved = json.loads(capsys.readouterr().out)
        assert saved["saved"]["revision"] == 1

        monkeypatch.setattr(sys, "argv", [
            "project-memory", "set", "overview", "--text", "stale update",
            "--expected-revision", "0",
        ])
        assert project_memory.main() == 3
        assert "expected 0, current 1" in capsys.readouterr().err

        store = storage.SqliteProjectMemoryStore.open(tmp_path / "data" / "interagents.sqlite3")
        try:
            current_entry = store.current(memorybox.resolve_project(root).project_id, "overview")
        finally:
            store.close()
        assert current_entry.content == "Project overview"

    def test_cli_accepts_stdin_and_requires_explicit_id_outside_git(
        self, tmp_path, monkeypatch, capsys,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(sys, "argv", [
            "project-memory", "set", "rules", "--project-id", "sample",
            "--stdin", "--expected-revision", "0",
        ])
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("No secrets in logs."))

        assert project_memory.main() == 0
        assert json.loads(capsys.readouterr().out)["saved"]["content"] == "No secrets in logs."

        monkeypatch.setattr(sys, "argv", ["project-memory", "show"])
        assert project_memory.main() == 2
        assert "explicit --project-id" in capsys.readouterr().err

    def test_cli_reads_one_section_and_history(self, tmp_path, monkeypatch, capsys):
        root = tmp_path / "repo"
        _repository(root)
        monkeypatch.chdir(root)
        monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "data"))
        store = storage.SqliteProjectMemoryStore.open(tmp_path / "data" / "interagents.sqlite3")
        try:
            memorybox.save(
                store, project_id=memorybox.resolve_project(root).project_id,
                section="handoff", content="Next: docs", author="codex",
                expected_revision=0, changed_at="T",
            )
        finally:
            store.close()

        monkeypatch.setattr(sys, "argv", ["project-memory", "get", "handoff"])
        assert project_memory.main() == 0
        assert json.loads(capsys.readouterr().out)["entry"]["content"] == "Next: docs"

        monkeypatch.setattr(sys, "argv", ["project-memory", "history", "handoff"])
        assert project_memory.main() == 0
        assert len(json.loads(capsys.readouterr().out)["revisions"]) == 1

        monkeypatch.setattr(sys, "argv", [
            "project-memory", "show", "--section", "handoff",
        ])
        assert project_memory.main() == 0
        assert [row["section"] for row in json.loads(capsys.readouterr().out)["sections"]] == ["handoff"]

    def test_cli_reports_invalid_history_limit(self, tmp_path, monkeypatch, capsys):
        root = tmp_path / "repo"
        _repository(root)
        monkeypatch.chdir(root)
        monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "missing-data"))
        monkeypatch.setattr(sys, "argv", [
            "project-memory", "history", "overview", "--limit", "0",
        ])

        assert project_memory.main() == 2
        assert "history limit" in capsys.readouterr().err

    def test_cli_reports_store_unavailability_without_exposing_error(self, monkeypatch, capsys):
        monkeypatch.setattr(project_memory, "_project", lambda project_id: memorybox.ProjectIdentity("repo", "repo"))
        monkeypatch.setattr(project_memory, "_open_store", lambda *, create=False: None)
        monkeypatch.setattr(sys, "argv", [
            "project-memory", "set", "rules", "--text", "content", "--expected-revision", "0",
        ])

        assert project_memory.main() == 1
        assert "project memory failed: RuntimeError" in capsys.readouterr().err

    def test_cli_reports_internal_error_by_type_only(self, monkeypatch, capsys):
        def fail(project_id):
            raise RuntimeError("private detail")

        monkeypatch.setattr(project_memory, "_project", fail)
        monkeypatch.setattr(sys, "argv", ["project-memory", "show"])

        assert project_memory.main() == 1
        error = capsys.readouterr().err
        assert "RuntimeError" in error
        assert "private detail" not in error

    def test_module_bootstrap_adds_its_skill_directory_to_import_path(self, monkeypatch):
        import importlib

        monkeypatch.setattr(
            sys, "path", [entry for entry in sys.path if entry != str(project_memory._SKILL_DIR)],
        )

        importlib.reload(project_memory)

        assert sys.path[0] == str(project_memory._SKILL_DIR)

    def test_running_cli_module_as_script_exits_with_its_result(self, tmp_path, monkeypatch):
        import runpy

        root = tmp_path / "repo"
        _repository(root)
        monkeypatch.chdir(root)
        monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(sys, "argv", [str(project_memory.Path(project_memory.__file__)), "show"])

        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(project_memory.__file__, run_name="__main__")

        assert stopped.value.code == 0
