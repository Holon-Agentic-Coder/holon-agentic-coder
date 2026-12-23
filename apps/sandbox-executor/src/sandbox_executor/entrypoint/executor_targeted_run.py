from __future__ import annotations


def execute_tests_are_targeted(args: object) -> bool:
    # why: a run built without the switch reads as a full-suite run, and only an exact True opts in.
    return getattr(args, "targeted_execute_tests", False) is True
