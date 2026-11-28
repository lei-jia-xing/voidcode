from voidcode.tui.region import diff_rows


def test_diff_rows_finds_changes_and_additions() -> None:
    prev = ["one", "two", "three"]
    curr = ["one", "MODIFIED", "three", "four"]
    assert diff_rows(prev, curr) == ((1, "MODIFIED"), (3, "four"))
    assert diff_rows(curr, curr) == ()
