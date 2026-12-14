import subprocess
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class MakeResult:
    returncode: int
    stdout: str
    stderr: str


class SharedMakeRuns:
    def __init__(self, env_kind: str, run: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> None:
        self.env_kind = env_kind
        self._run = run
        self._results: dict[tuple[str, ...], MakeResult] = {}

    def __call__(self, args: list[str]) -> MakeResult:
        key = tuple(args)
        if key not in self._results:
            completed = self._run(list(key))
            self._results[key] = MakeResult(completed.returncode, completed.stdout, completed.stderr)
        return self._results[key]
