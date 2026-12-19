from __future__ import annotations

from collections.abc import Callable

FetchRefspecsError = Callable[[str, list[str]], str | None]
UnfetchedBranchMessage = Callable[[str, list[str]], str | None]
