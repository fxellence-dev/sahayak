import pytest

from mailagent import gcal


@pytest.fixture(autouse=True)
def no_real_google_calendar(monkeypatch):
    # Tests must never write to the real calendar when the user has connected it.
    monkeypatch.setattr(gcal, "can_write", lambda: False)
