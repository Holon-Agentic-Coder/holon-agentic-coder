import io
import json
import os
import pathlib
import sys

import pytest
from sandbox_executor.cli import main
from sandbox_executor.scaffold import (
    GENERIC_GITIGNORE,
    PYTHON_GITIGNORE,
    init_project,
)


class TestHolonInit:
    @pytest.fixture(autouse=True)
    def _setup_target_dir(self, tmp_path: pathlib.Path) -> None:
        self.target_dir = str(tmp_path)

    def test_init_scaffolds_default_python_directories_and_files(self) -> None:
        ret = init_project(target_dir=self.target_dir, template="python", force=False)
        assert ret == 0

        expected_config_files = [
            "holon-config/world/ruleset.md",
            "holon-config/world/constraints.md",
            "holon-config/metrics/README.md",
            "holon-config/metrics/entropy_config.json",
            "holon-config/metrics/ev_config.json",
            "holon-config/metrics/system_entropy_config.json",
            "holon-config/prompts/planner.template.md",
            "holon-config/prompts/executor.template.md",
            "holon-config/prompts/review_loop.template.md",
        ]
        for rel_path in expected_config_files:
            full_path = os.path.join(self.target_dir, rel_path)
            assert os.path.exists(full_path), f"Expected file {rel_path} was not created"

        with open(os.path.join(self.target_dir, "holon-config/world/ruleset.md"), encoding="utf-8") as f:
            content = f.read()
            assert "Python Runtime:" in content
            assert "uv run pytest" in content

        for json_file in ["entropy_config.json", "ev_config.json", "system_entropy_config.json"]:
            full_path = os.path.join(self.target_dir, "holon-config/metrics", json_file)
            with open(full_path, encoding="utf-8") as f:
                data = json.load(f)
                assert isinstance(data, dict)

        expected_knowledge_files = [
            "holon-knowledge/ledger/intents.jsonl",
            "holon-knowledge/ledger/plans.jsonl",
            "holon-knowledge/ledger/executions.jsonl",
            "holon-knowledge/ledger/.gitkeep",
            "holon-knowledge/plans/.gitkeep",
            "holon-knowledge/kb/.gitkeep",
            "intents/.gitkeep",
        ]
        for rel_path in expected_knowledge_files:
            full_path = os.path.join(self.target_dir, rel_path)
            assert os.path.exists(full_path), f"Expected file {rel_path} was not created"

        assert os.path.isdir(os.path.join(self.target_dir, "intents"))

        gitignore_path = os.path.join(self.target_dir, ".gitignore")
        assert os.path.exists(gitignore_path)
        with open(gitignore_path, encoding="utf-8") as f:
            raw_content = f.read()
            assert not raw_content.startswith("\n"), "New .gitignore must not start with a leading newline"
            assert raw_content.startswith("# Holon\n")
            lines = [line.strip() for line in raw_content.splitlines()]
            for item in PYTHON_GITIGNORE:
                assert item in lines

    def test_init_generic_template_writes_generic_ruleset_and_ignores(self) -> None:
        ret = init_project(target_dir=self.target_dir, template="generic", force=False)
        assert ret == 0

        with open(os.path.join(self.target_dir, "holon-config/world/ruleset.md"), encoding="utf-8") as f:
            content = f.read()
            assert "Project Management:" in content
            assert "Python Runtime:" not in content

        gitignore_path = os.path.join(self.target_dir, ".gitignore")
        with open(gitignore_path, encoding="utf-8") as f:
            lines = [line.strip() for line in f.readlines()]
            for item in GENERIC_GITIGNORE:
                assert item in lines
            assert ".pytest_cache/" not in lines

    def test_idempotency_invariant_never_truncates_ledgers(self) -> None:
        init_project(target_dir=self.target_dir, template="python")

        intents_path = os.path.join(self.target_dir, "holon-knowledge/ledger/intents.jsonl")
        plans_path = os.path.join(self.target_dir, "holon-knowledge/ledger/plans.jsonl")
        execs_path = os.path.join(self.target_dir, "holon-knowledge/ledger/executions.jsonl")

        intent_data = '{"slug": "test-intent", "branch": "I-123-test"}\n'
        plan_data = '{"plan_id": "P-123", "status": "proposed"}\n'
        exec_data = '{"execution_id": "E-123", "status": "success"}\n'

        with open(intents_path, "w", encoding="utf-8") as f:
            f.write(intent_data)
        with open(plans_path, "w", encoding="utf-8") as f:
            f.write(plan_data)
        with open(execs_path, "w", encoding="utf-8") as f:
            f.write(exec_data)

        ret1 = init_project(target_dir=self.target_dir, template="python", force=False)
        assert ret1 == 0
        with open(intents_path, encoding="utf-8") as f:
            assert f.read() == intent_data
        with open(plans_path, encoding="utf-8") as f:
            assert f.read() == plan_data
        with open(execs_path, encoding="utf-8") as f:
            assert f.read() == exec_data
        assert os.path.exists(os.path.join(self.target_dir, "holon-knowledge/ledger/.gitkeep"))
        assert os.path.exists(os.path.join(self.target_dir, "intents/.gitkeep"))

        # why: ledgers are append-only, so even --force must never overwrite or truncate existing rows
        ret2 = init_project(target_dir=self.target_dir, template="python", force=True)
        assert ret2 == 0
        with open(intents_path, encoding="utf-8") as f:
            assert f.read() == intent_data
        with open(plans_path, encoding="utf-8") as f:
            assert f.read() == plan_data
        with open(execs_path, encoding="utf-8") as f:
            assert f.read() == exec_data
        assert os.path.exists(os.path.join(self.target_dir, "holon-knowledge/ledger/.gitkeep"))
        assert os.path.exists(os.path.join(self.target_dir, "intents/.gitkeep"))

    def test_force_overwrites_config_files(self) -> None:
        ruleset_path = os.path.join(self.target_dir, "holon-config/world/ruleset.md")
        os.makedirs(os.path.dirname(ruleset_path), exist_ok=True)
        with open(ruleset_path, "w", encoding="utf-8") as f:
            f.write("CUSTOM USER RULESET")

        init_project(target_dir=self.target_dir, template="python", force=False)
        with open(ruleset_path, encoding="utf-8") as f:
            assert f.read() == "CUSTOM USER RULESET"

        init_project(target_dir=self.target_dir, template="python", force=True)
        with open(ruleset_path, encoding="utf-8") as f:
            content = f.read()
            assert content != "CUSTOM USER RULESET"
            assert "Holon World Ruleset" in content

    def test_gitignore_appends_without_duplication(self) -> None:
        gitignore_path = os.path.join(self.target_dir, ".gitignore")
        initial_content = "# Pre-existing ignores\nnode_modules/\n.venv/\n"
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write(initial_content)

        init_project(target_dir=self.target_dir, template="python")

        with open(gitignore_path, encoding="utf-8") as f:
            content = f.read()
            lines = [line.strip() for line in content.splitlines() if line.strip()]

        assert "node_modules/" in lines
        assert lines.count(".venv/") == 1
        assert ".holon-cache/" in lines
        assert "__pycache__/" in lines
        assert ".pytest_cache/" in lines

        init_project(target_dir=self.target_dir, template="python")
        with open(gitignore_path, encoding="utf-8") as f:
            content2 = f.read()
            lines2 = [line.strip() for line in content2.splitlines() if line.strip()]
        assert lines == lines2

    def test_cli_main_parses_and_dispatches_init_subcommand(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[dict[str, object]] = []

        def fake_init_project(*, target_dir: str = ".", template: str = "python", force: bool = False) -> int:
            calls.append({"target_dir": target_dir, "template": template, "force": force})
            return 0

        monkeypatch.setattr("sandbox_executor.cli.init_project", fake_init_project)

        monkeypatch.setattr(sys, "argv", ["holon", "init", "/custom/path", "--template", "generic", "--force"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert calls == [{"target_dir": "/custom/path", "template": "generic", "force": True}]

        calls.clear()
        monkeypatch.setattr(sys, "argv", ["holon", "init"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert calls == [{"target_dir": ".", "template": "python", "force": False}]

    def test_init_oserror_reports_to_stderr_and_returns_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail_makedirs(*_args: object, **_kwargs: object) -> None:
            raise OSError("Permission denied")

        stderr = io.StringIO()
        monkeypatch.setattr(os, "makedirs", fail_makedirs)
        monkeypatch.setattr(sys, "stderr", stderr)
        ret = init_project(target_dir=self.target_dir)
        assert ret == 1
        assert stderr.getvalue()
