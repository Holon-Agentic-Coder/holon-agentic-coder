import os
import subprocess
from collections.abc import Callable

PS_TIMEOUT_SECONDS = 5.0
# why: a huge argv in a live-child or background-command warning must not flood the log.
COMMAND_DISPLAY_CHARS = 200

# why: rows are (ppid, pgid, own CPU, reaped-children CPU); ps cannot report reaped-children CPU, so it is 0.0 on macOS.
ProcessTable = dict[int, tuple[int, int, float, float]]
ToolSampler = Callable[[int], dict[int, float] | None]
ChildLister = Callable[[int], dict[int, str] | None]


def _proc_table(proc_root: str = "/proc") -> ProcessTable | None:
    if not os.path.isdir(proc_root):
        return None
    try:
        ticks = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        ticks = 100.0
    table: ProcessTable = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, entry, "stat"), encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
        except OSError:
            continue
        # why: the command name (field 2) is parenthesised and may contain spaces or ')'.
        fields = stat[stat.rfind(")") + 2 :].split()
        try:
            # why: fields 14-17 of stat(5) are utime, stime, cutime and cstime.
            own = (int(fields[11]) + int(fields[12])) / ticks
            reaped = (int(fields[13]) + int(fields[14])) / ticks
            table[int(entry)] = (int(fields[1]), int(fields[2]), own, reaped)
        except (IndexError, ValueError):
            continue
    return table or None


def _parse_cpu_time(text: str) -> float:
    days = 0.0
    if "-" in text:
        day_text, text = text.split("-", 1)
        days = float(day_text)
    seconds = 0.0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return days * 86400 + seconds


def _parse_ps_table(output: str) -> ProcessTable:
    table: ProcessTable = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), _parse_cpu_time(parts[3]), 0.0)
        except ValueError:
            continue
    return table


def _ps_table() -> ProcessTable | None:
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,time="],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _parse_ps_table(result.stdout) or None


def process_table() -> ProcessTable | None:
    table = _proc_table()
    return table if table is not None else _ps_table()


def _children_of(table: ProcessTable) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _pgid, _cpu, _reaped) in table.items():
        children.setdefault(ppid, []).append(pid)
    return children


def _descendant_members(table: ProcessTable, root_pid: int) -> set[int]:
    children = _children_of(table)
    members = {root_pid} | {pid for pid, (_ppid, pgid, _cpu, _reaped) in table.items() if pgid == root_pid}
    stack = list(members)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in members:
                members.add(child)
                stack.append(child)
    return members


def _agent_pids(
    table: ProcessTable, root_pid: int, name_of: Callable[[int], str | None], agent_names: frozenset[str]
) -> set[int]:
    agent_pids = {root_pid}
    if agent_names:
        agent_pids |= {pid for pid in _children_of(table).get(root_pid, ()) if name_of(pid) in agent_names}
    return agent_pids


def process_command(pid: int, proc_root: str = "/proc") -> str | None:
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as handle:
            raw = handle.read()
    except OSError:
        raw = None
    if raw is not None:
        command = " ".join(part for part in raw.decode("utf-8", errors="replace").split("\0") if part).strip()
    elif os.path.isdir(proc_root):
        return None
    else:
        command = _ps_command(pid)
    return command[:COMMAND_DISPLAY_CHARS] or None


def _ps_command(pid: int) -> str:
    try:
        result = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""
