from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from typing import Any

from sandbox_executor.orchestration.card_moves import CardMoveError
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

PROJECT_NUMBER = 2
STATUS_FIELD = "Status"
BOARD_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $project: Int!, $status: String!) {"
    " repository(owner: $owner, name: $name) {"
    " issue(number: $number) { projectItems(first: 50) { nodes { id project { number } } } }"
    " owner { ... on Organization { projectV2(number: $project) { id"
    " field(name: $status) { ... on ProjectV2SingleSelectField { id options { id name } } } } } } } }"
)
SET_STATUS_MUTATION = (
    "mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {"
    " updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,"
    " value: {singleSelectOptionId: $option}}) { projectV2Item { id } } }"
)


class GhProjectCardMover:
    def __init__(self, gh: GhRunner, project_number: int = PROJECT_NUMBER) -> None:
        self.gh = gh
        self.project_number = project_number

    def move(self, card_id: str, column: str) -> None:
        if not (card_id.isascii() and card_id.isdigit()):
            raise CardMoveError(f"card {card_id} is not an issue number")
        owner, name = self._repository()
        board = self._board(owner, name, card_id)
        project = _nested(board, "data", "repository", "owner", "projectV2")
        project_id = _required_string(project, ("id",), f"project {self.project_number} is not readable")
        item_id = _project_item_id(board, self.project_number)
        field_id, options = _status_field(project)
        self._set_status(project_id, item_id, field_id, _option_id(options, column))

    def _repository(self) -> tuple[str, str]:
        repository = _gh_json(self.gh, ["repo", "view", "--json", "owner,name"])
        owner = _required_string(repository, ("owner", "login"), "repository owner is missing")
        name = _required_string(repository, ("name",), "repository name is missing")
        return owner, name

    def _board(self, owner: str, name: str, card_id: str) -> Any:
        # why: -f keeps owner and name strings, while -F would coerce a numeric-looking repository name to a number
        return _gh_json(
            self.gh,
            [
                "api",
                "graphql",
                "-f",
                f"query={BOARD_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={card_id}",
                "-F",
                f"project={self.project_number}",
                "-f",
                f"status={STATUS_FIELD}",
            ],
        )

    def _set_status(self, project_id: str, item_id: str, field_id: str, option_id: str) -> None:
        _gh_json(
            self.gh,
            [
                "api",
                "graphql",
                "-f",
                f"query={SET_STATUS_MUTATION}",
                "-f",
                f"project={project_id}",
                "-f",
                f"item={item_id}",
                "-f",
                f"field={field_id}",
                "-f",
                f"option={option_id}",
            ],
        )


def _gh_json(gh: GhRunner, args: Sequence[str]) -> Any:
    command = " ".join(args[:2])
    completed = gh(args)
    _require_success(completed, command)
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise CardMoveError(f"gh {command} printed invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("errors"):
        raise CardMoveError(f"gh {command} returned GraphQL errors")
    return payload


def _require_success(completed: subprocess.CompletedProcess[str], command: str) -> None:
    if completed.returncode == 0:
        return
    stderr_lines = (completed.stderr or "").strip().splitlines()
    first_line = stderr_lines[0].strip() if stderr_lines else f"exit {completed.returncode}"
    raise CardMoveError(f"gh {command} failed: {first_line}")


def _nested(payload: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    return payload


def _required_string(payload: Any, keys: tuple[str, ...], missing: str) -> str:
    value = _nested(payload, *keys)
    if not isinstance(value, str) or not value:
        raise CardMoveError(missing)
    return value


def _project_item_id(board: Any, project_number: int) -> str:
    nodes = _nested(board, "data", "repository", "issue", "projectItems", "nodes")
    for node in nodes if isinstance(nodes, list) else []:
        item_id = _nested(node, "id")
        if _nested(node, "project", "number") == project_number and isinstance(item_id, str) and item_id:
            return item_id
    raise CardMoveError(f"card has no item on project {project_number}")


def _status_field(project: Any) -> tuple[str, list[Any]]:
    field = _nested(project, "field")
    field_id = _required_string(field, ("id",), f"project has no single-select {STATUS_FIELD} field")
    options = _nested(field, "options")
    return field_id, options if isinstance(options, list) else []


def _option_id(options: list[Any], column: str) -> str:
    for option in options:
        option_id = _nested(option, "id")
        if _nested(option, "name") == column and isinstance(option_id, str) and option_id:
            return option_id
    raise CardMoveError(f"{STATUS_FIELD} field has no option named {column}")
