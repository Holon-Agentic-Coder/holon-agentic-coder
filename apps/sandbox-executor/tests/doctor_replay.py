import argparse
import contextlib
import io
import os
import pickle
import sys
from collections.abc import Iterator
from typing import Any, TextIO

import pytest
from sandbox_executor import config_env, local_llm, local_llm_health
from sandbox_executor.cli import doctor as cli_doctor
from sandbox_executor.cli import doctor_env


@contextlib.contextmanager
def replayed_configuration_section() -> Iterator[None]:
    real = cli_doctor._configuration_section
    store: dict[tuple[Any, ...], bytes] = {}

    def replaying(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
        if config_env.current() is not None:
            return real(args)
        key = (tuple(sorted(os.environ.items())), getattr(args, "agent", None), getattr(args, "model", None))
        if key not in store:
            store[key] = pickle.dumps(real(args))
        return pickle.loads(store[key])

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli_doctor, "_configuration_section", replaying)
        yield


@contextlib.contextmanager
def replayed_environment_report() -> Iterator[None]:
    real = cli_doctor.report_budgets_and_envelope
    store: dict[tuple[Any, ...], tuple[str, int]] = {}

    def replaying(fetch: local_llm_health.Fetcher | None = None, out: TextIO | None = None) -> int:
        if out is None:
            return real(fetch=fetch)
        key = (tuple(sorted(os.environ.items())), local_llm.host_models_json, doctor_env.read_quota, fetch)
        if key not in store:
            written = io.StringIO()
            code = real(fetch=fetch, out=written)
            store[key] = (written.getvalue(), code)
        text, code = store[key]
        out.write(text)
        return code

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli_doctor, "report_budgets_and_envelope", replaying)
        yield


@contextlib.contextmanager
def replayed_direct_report() -> Iterator[None]:
    report = cli_doctor.report_budgets_and_envelope

    def on_a_stream(fetch: local_llm_health.Fetcher | None = None, out: TextIO | None = None) -> int:
        if out is not None:
            return report(fetch=fetch, out=out)
        written = io.StringIO()
        code = report(fetch=fetch, out=written)
        sys.stdout.write(written.getvalue())
        return code

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli_doctor, "report_budgets_and_envelope", on_a_stream)
        yield
