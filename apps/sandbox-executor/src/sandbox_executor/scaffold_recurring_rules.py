PLANNER_RECURRING_RULES = """- Recurring review findings to avoid up front:
  - Never grow a file over 1,000 lines; put new code and new tests in a new focused module.
  - Check inputs a repository controls against an allow-list, never a deny-list.
  - Reuse an existing helper; never copy one.
  - Documentation that lists code items (keys, modules, commands) is generated or drift-tested, never hand-maintained.
  - When the intent asks for a stated outcome (a cause, a seed, a measurement), the pull request description states
    it.
  - Run lint and the tests of the touched area before ending the turn.

"""

EXECUTOR_RECURRING_RULES = """8. Recurring review findings to avoid up front:
    - Never grow a file over 1,000 lines; put new code and new tests in a new focused module.
    - Check inputs a repository controls against an allow-list, never a deny-list.
    - Reuse an existing helper; never copy one.
    - Documentation that lists code items (keys, modules, commands) is generated or drift-tested, never hand-maintained.
    - When the intent asks for a stated outcome (a cause, a seed, a measurement), the pull request description states
      it.
    - Run lint and the tests of the touched area before ending the turn.

"""
