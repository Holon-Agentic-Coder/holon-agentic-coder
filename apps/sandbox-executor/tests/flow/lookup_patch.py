from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any

import pytest

_UNSET = object()


def _is_exception(value: Any) -> bool:
    return isinstance(value, BaseException) or (isinstance(value, type) and issubclass(value, BaseException))


def _raise_if_exception(value: Any) -> Any:
    if isinstance(value, BaseException):
        raise value
    if isinstance(value, type) and issubclass(value, BaseException):
        raise value()
    return value


class _CallSpy:
    def __init__(self, *, return_value: Any = None, side_effect: Any = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.call_args_list: list[SimpleNamespace] = []
        self._iter_source: Any = None
        self._iter: Iterator[Any] | None = None

    @property
    def called(self) -> bool:
        return bool(self.call_args_list)

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    @property
    def call_args(self) -> SimpleNamespace | None:
        return self.call_args_list[-1] if self.call_args_list else None

    def assert_called_once(self) -> None:
        assert self.call_count == 1, f"expected 1 call, got {self.call_count}"

    def assert_not_called(self) -> None:
        assert self.call_count == 0, f"expected 0 calls, got {self.call_count}"

    def _invoke_side_effect(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        effect = self.side_effect
        if _is_exception(effect):
            _raise_if_exception(effect)
        if callable(effect):
            return effect(*args, **kwargs)
        if isinstance(effect, Iterable):
            if self._iter_source is not effect or self._iter is None:
                self._iter_source = effect
                self._iter = iter(effect)
            return _raise_if_exception(next(self._iter))
        return effect

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args_list.append(SimpleNamespace(args=args, kwargs=kwargs))
        if self.side_effect is None:
            return self.return_value
        return self._invoke_side_effect(args, kwargs)


# why: patching a flow re-export intercepts nothing; one mock shared by every lookup site keeps call counts meaningful.
class LookupSitesPatch:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        targets = [arg for arg in args if isinstance(arg, str)]
        rest = args[len(targets) :]
        if not targets or len(rest) > 1 or any(isinstance(arg, str) for arg in rest):
            raise TypeError("patch_lookup_sites(target, ..., [new], **kwargs)")
        self._targets = targets
        self._new = rest[0] if rest else kwargs.pop("new", _UNSET)
        self._kwargs = kwargs
        self._stack: ExitStack | None = None

    def start(self) -> Any:
        self._stack = ExitStack()
        mp = self._stack.enter_context(pytest.MonkeyPatch.context())
        shared = _CallSpy(**self._kwargs) if self._new is _UNSET else self._new
        for target in self._targets:
            mp.setattr(target, shared)
        return shared

    def stop(self) -> None:
        if self._stack is not None:
            self._stack.close()
            self._stack = None

    def __enter__(self) -> Any:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def patch_lookup_sites(*args: Any, **kwargs: Any) -> LookupSitesPatch:
    return LookupSitesPatch(*args, **kwargs)
