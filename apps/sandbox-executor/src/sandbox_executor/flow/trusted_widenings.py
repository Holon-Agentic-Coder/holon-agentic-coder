from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import logging
import os
import stat
import tempfile
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.git import run_git
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import url_value_userinfo

_logger = logging.getLogger(__name__)

_STATE_VERSION = 1
# why: no role container mounts ~/.holon/flow-trust; the launcher mounts only the tmp, sessions and certs siblings.
_TRUSTED_STATE_DIR = "~/.holon/flow-trust"
_MOUNTED_HOLON_DIRS = ("tmp", "sessions", "certs")
_LOCK_NAME = ".lock"
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_LOOSE_MODE_BITS = stat.S_IRWXG | stat.S_IRWXO
# why: a rerun compares the amended intent with the withdrawn entries, so a rollback must restore both together
_AMENDMENT_KEYS = ("widenings", "amended_intent")


class _TrustedStateLocationError(RuntimeError):
    pass


@dataclass(frozen=True)
class _PlanRecord:
    accepted: tuple[Any, ...] | None
    widened: tuple[str, ...]


def _git_output(repo_dir: str, args: list[str]) -> str:
    res = run_git(args, cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""


def _git_common_dir(repo_dir: str) -> str:
    common = _git_output(repo_dir, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    return os.path.realpath(common) if common else ""


def _credential_free_url(url: str) -> str:
    userinfo = url_value_userinfo(url)
    return url if userinfo is None else url[: userinfo[0]] + url[userinfo[1] + 1 :]


def _repository_key(repo_dir: str) -> str:
    origin = _git_output(repo_dir, ["remote", "get-url", "origin"])
    identity = f"origin:{_credential_free_url(origin)}" if origin else f"git-common-dir:{_git_common_dir(repo_dir)}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _mounted_roots(repo_dir: str) -> tuple[str, ...]:
    holon_home = os.path.expanduser("~/.holon")
    roots = [os.path.realpath(repo_dir), _git_common_dir(repo_dir)]
    roots.extend(os.path.realpath(os.path.join(holon_home, name)) for name in _MOUNTED_HOLON_DIRS)
    return tuple(dict.fromkeys(root for root in roots if root))


def _refuse_mounted_location(state_dir: str, roots: Sequence[str]) -> None:
    resolved = os.path.realpath(state_dir)
    for root in roots:
        if resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep):
            raise _TrustedStateLocationError(f"trusted widening state {resolved} lies in the mounted path {root}")


def _trusted_state_dir(repo_dir: str) -> str:
    state_dir = os.path.expanduser(_TRUSTED_STATE_DIR)
    _refuse_mounted_location(state_dir, _mounted_roots(repo_dir))
    return state_dir


def _state_file(repo_dir: str) -> str:
    state_dir = _trusted_state_dir(repo_dir)
    return os.path.join(state_dir, f"{_repository_key(repo_dir)}.json")


def _owner_only_state_dir(repo_dir: str) -> str:
    state_dir = _trusted_state_dir(repo_dir)
    os.makedirs(state_dir, mode=_DIR_MODE, exist_ok=True)
    if stat.S_IMODE(os.stat(state_dir).st_mode) != _DIR_MODE:
        os.chmod(state_dir, _DIR_MODE)
    if stat.S_IMODE(os.stat(state_dir).st_mode) != _DIR_MODE:
        raise _TrustedStateLocationError(f"trusted widening state {state_dir} cannot be made owner-only")
    return state_dir


def _empty_state(repo_dir: str) -> dict[str, Any]:
    return {"version": _STATE_VERSION, "repository": _repository_key(repo_dir), "plans": {}}


def _loaded_state(path: str) -> dict[str, Any] | None:
    if not os.path.exists(path):
        return None
    if any(os.stat(checked).st_mode & _LOOSE_MODE_BITS for checked in (os.path.dirname(path), path)):
        _logger.warning("Ignoring the trusted widening state: group or other bits are set")
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        _logger.warning("Ignoring the unreadable trusted widening state")
        return None
    if not isinstance(data, dict) or data.get("version") != _STATE_VERSION or not isinstance(data.get("plans"), dict):
        _logger.warning("Ignoring the malformed trusted widening state")
        return None
    return data


def _write_atomically(path: str, data: dict[str, Any]) -> None:
    descriptor, temp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".state-", suffix=".tmp")
    try:
        os.fchmod(descriptor, _FILE_MODE)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp_path)
        raise


@contextlib.contextmanager
def _locked_state(repo_dir: str) -> Generator[tuple[str, dict[str, Any]]]:
    state_dir = _owner_only_state_dir(repo_dir)
    lock_descriptor = os.open(os.path.join(state_dir, _LOCK_NAME), os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
        path = _state_file(repo_dir)
        yield path, _loaded_state(path) or _empty_state(repo_dir)
    finally:
        os.close(lock_descriptor)


def _update_plan(repo_dir: str, plan_id: str, change: Callable[[dict[str, Any]], None]) -> None:
    with _locked_state(repo_dir) as (path, state):
        plan = state["plans"].setdefault(plan_id, {"accepted": None, "widenings": []})
        change(plan)
        _write_atomically(path, state)


def _record_accepted(repo_dir: str, plan_id: str, entries: Sequence[Any], run_id: str) -> None:
    accepted = {"entries": list(entries), "run_id": run_id, "recorded_at": utc_now_z()}
    _update_plan(repo_dir, plan_id, lambda plan: plan.update(accepted=accepted))


def _active_entry_paths(widening: Any) -> list[str] | None:
    if not isinstance(widening, dict):
        return None
    paths = widening.get("paths")
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        return None
    withdrawn = widening.get("withdrawn_paths")
    if withdrawn is not None and (
        not isinstance(withdrawn, list) or not all(isinstance(path, str) for path in withdrawn)
    ):
        return None
    withdrawn_set = set(withdrawn or ())
    return [path for path in paths if path not in withdrawn_set]


def _append_widening(repo_dir: str, plan_id: str, widening: dict[str, Any]) -> None:
    def append_new_widening(plan: dict[str, Any]) -> None:
        widenings = plan.setdefault("widenings", [])
        if not any(
            isinstance(prior, dict)
            and prior.get("origin") == widening.get("origin")
            and _active_entry_paths(prior) == widening["paths"]
            for prior in widenings
        ):
            widenings.append(widening)

    _update_plan(repo_dir, plan_id, append_new_widening)


def _record_widening(repo_dir: str, plan_id: str, paths: Sequence[str], reason: str, run_id: str) -> None:
    widening = {"paths": list(paths), "reason": reason, "run_id": run_id, "recorded_at": utc_now_z()}
    _append_widening(repo_dir, plan_id, widening)


def _record_origin_widening(
    repo_dir: str, plan_id: str, paths: Sequence[str], reason: str, meta: tuple[str, str]
) -> None:
    run_id, origin = meta
    widening: dict[str, Any] = {
        "paths": list(paths),
        "reason": reason,
        "run_id": run_id,
        "origin": origin,
        "recorded_at": utc_now_z(),
    }
    _append_widening(repo_dir, plan_id, widening)


def _withdraw_from_entry(entry: dict[str, Any], targets: set[str]) -> bool:
    entry_paths = entry.get("paths")
    if not isinstance(entry_paths, list):
        return False
    matched = [item for item in entry_paths if item in targets]
    if not matched:
        return False
    existing = entry.get("withdrawn_paths")
    withdrawn = list(existing) if isinstance(existing, list) else []
    updated = list(dict.fromkeys([*withdrawn, *matched]))
    if updated == existing:
        return False
    entry["withdrawn_paths"] = updated
    return True


def _withdraw_widening(repo_dir: str, plan_id: str, paths: Sequence[str], origin: str) -> None:
    targets = set(paths)
    if not targets:
        return
    with _locked_state(repo_dir) as (path, state):
        plan = state["plans"].get(plan_id)
        if not isinstance(plan, dict) or not isinstance(plan.get("widenings"), list):
            return
        changed = False
        for entry in plan["widenings"]:
            if isinstance(entry, dict) and entry.get("origin") == origin and _withdraw_from_entry(entry, targets):
                changed = True
        if changed:
            _write_atomically(path, state)


def _readable_widenings(repo_dir: str, plan_id: str) -> list[tuple[dict[str, Any], list[str]]]:
    try:
        state = _loaded_state(_state_file(repo_dir))
    except (OSError, _TrustedStateLocationError) as exc:
        _logger.warning("Ignoring trusted widening state: %s", exc)
        return []
    plan = state["plans"].get(plan_id) if state is not None else None
    if not isinstance(plan, dict) or not isinstance(plan.get("widenings"), list):
        return []
    return [(entry, active) for entry in plan["widenings"] if (active := _active_entry_paths(entry)) is not None]


def _read_origin_widened_paths(
    repo_dir: str, plan_id: str, origin: str, *, other_origins: bool = False
) -> tuple[str, ...]:
    widenings = _readable_widenings(repo_dir, plan_id)
    selected = [active for entry, active in widenings if (entry.get("origin") == origin) is not other_origins]
    return tuple(dict.fromkeys(path for active in selected for path in active))


def _read_origin_withdrawn_paths(repo_dir: str, plan_id: str, origin: str) -> tuple[str, ...]:
    own = [(entry, active) for entry, active in _readable_widenings(repo_dir, plan_id) if entry.get("origin") == origin]
    still_active = {path for _entry, active in own for path in active}
    withdrawn = dict.fromkeys(path for entry, _active in own for path in entry.get("withdrawn_paths") or ())
    return tuple(path for path in withdrawn if path not in still_active)


def _snapshot_plan_widenings(repo_dir: str, plan_id: str) -> dict[str, Any] | None:
    state = _loaded_state(_state_file(repo_dir))
    plan = state["plans"].get(plan_id) if state is not None else None
    if not isinstance(plan, dict) or not isinstance(plan.get("widenings"), list):
        return None
    return copy.deepcopy({key: plan[key] for key in _AMENDMENT_KEYS if key in plan})


def _restore_plan_widenings(repo_dir: str, plan_id: str, snapshot: dict[str, Any] | None) -> None:
    with _locked_state(repo_dir) as (path, state):
        plan = state["plans"].get(plan_id)
        kept = (
            {key: value for key, value in plan.items() if key not in _AMENDMENT_KEYS} if isinstance(plan, dict) else {}
        )
        if snapshot is None and kept.get("accepted") is None:
            state["plans"].pop(plan_id, None)
        else:
            state["plans"][plan_id] = {"accepted": None, "widenings": [], **kept, **copy.deepcopy(snapshot or {})}
        _write_atomically(path, state)


def _record_amended_intent(repo_dir: str, plan_id: str, fields: Mapping[str, Any]) -> None:
    amended = {**fields, "recorded_at": utc_now_z()}
    _update_plan(repo_dir, plan_id, lambda plan: plan.update(amended_intent=amended))


def _read_amended_intent(repo_dir: str, plan_id: str) -> Mapping[str, Any] | None:
    try:
        state = _loaded_state(_state_file(repo_dir))
    except (OSError, _TrustedStateLocationError) as exc:
        _logger.warning("Ignoring trusted widening state: %s", exc)
        return None
    plan = state["plans"].get(plan_id) if state is not None else None
    amended = plan.get("amended_intent") if isinstance(plan, dict) else None
    return amended if isinstance(amended, dict) else None


def _plan_record_from(plan: Any) -> _PlanRecord | None:
    if not isinstance(plan, dict) or not isinstance(plan.get("widenings", []), list):
        return None
    accepted = plan.get("accepted")
    entries = accepted.get("entries") if isinstance(accepted, dict) else None
    if accepted is not None and not isinstance(entries, list):
        return None
    widened: dict[str, None] = {}
    for widening in plan.get("widenings", []):
        active = _active_entry_paths(widening)
        if active is None:
            return None
        widened.update(dict.fromkeys(active))
    return _PlanRecord(None if entries is None else tuple(entries), tuple(widened))


def _read_plan_record(repo_dir: str, plan_id: str) -> _PlanRecord | None:
    try:
        state = _loaded_state(_state_file(repo_dir))
    except (OSError, _TrustedStateLocationError) as exc:
        _logger.warning("Ignoring trusted widening state: %s", exc)
        return None
    if state is None:
        return None
    record = _plan_record_from(state["plans"].get(plan_id))
    if record is None and plan_id in state["plans"]:
        _logger.warning("Ignoring malformed trusted widening record of %s", plan_id)
    return record
