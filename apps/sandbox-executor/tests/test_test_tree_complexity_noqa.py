from pathlib import Path

from tests.test_complexity_gate import scan_complexity_noqa_in_files

TESTS_DIR = Path(__file__).resolve().parent

NESTED_HELPER_WITH_ESCAPE = "\n".join(
    [
        "class Harness:",
        "    def run(self, a, b, c, d, e, f):  # noqa: PLR0913",
        "        return a",
        "",
    ]
)


def test_test_tree_carries_no_complexity_noqa():
    scan = scan_complexity_noqa_in_files(sorted(TESTS_DIR.rglob("*.py")))
    assert scan["total_rule_count"] == 0, scan["records"]


def test_scan_reports_nested_helper_noqa(tmp_path):
    nested_helper = tmp_path / "pkg" / "nested" / "helpers.py"
    nested_helper.parent.mkdir(parents=True)
    nested_helper.write_text(NESTED_HELPER_WITH_ESCAPE, encoding="utf-8")

    scan = scan_complexity_noqa_in_files(sorted(tmp_path.rglob("*.py")))

    assert [(record["file"], record["rules"]) for record in scan["records"]] == [(str(nested_helper), ["PLR0913"])]
