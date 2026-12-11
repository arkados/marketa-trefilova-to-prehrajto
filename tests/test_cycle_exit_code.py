import pytest

from marketa_sync.cli import cycle_exit_code


def counts(planned, uploaded, processing, failed):
    return {"planned": planned, "uploaded": uploaded, "processing": processing, "failed": failed}


@pytest.mark.parametrize("value", [
    counts(0, 0, 0, 0),          # empty queue
    counts(1898, 12, 1782, 104),    # deferred items next to successful uploads (regression)
    counts(10, 1, 0, 9),
    counts(10, 0, 3, 7),         # prepared items are progress
])
def test_deferred_items_do_not_fail_the_cycle(value):
    assert cycle_exit_code(value) == 0


@pytest.mark.parametrize("value", [counts(5, 0, 0, 5), counts(1, 0, 0, 1)])
def test_cycle_without_any_progress_fails(value):
    assert cycle_exit_code(value) == 1
