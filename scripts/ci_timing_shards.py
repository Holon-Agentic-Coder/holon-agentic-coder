#!/usr/bin/env python3
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

UBUNTU_SHARDS = 4


def junit_counts(path: str | Path) -> tuple[int, int, int, int]:
    root = ET.parse(path).getroot()
    tests_run = 0
    failures = 0
    errors = 0
    skipped = 0
    for case in root.iter("testcase"):
        tests_run += 1
        if case.find("failure") is not None:
            failures += 1
        if case.find("error") is not None:
            errors += 1
        if case.find("skipped") is not None:
            skipped += 1
    return tests_run, failures, errors, skipped
