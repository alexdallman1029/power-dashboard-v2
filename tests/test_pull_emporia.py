import pytest
import requests

from ingest import pull_emporia


def _flaky(failures):
    calls = []

    def call():
        calls.append(1)
        if len(calls) <= failures:
            raise requests.exceptions.ReadTimeout("slow")
        return "ok"

    return call, calls


def test_retries_after_timeouts(monkeypatch):
    waits = []
    monkeypatch.setattr(pull_emporia.time, "sleep", waits.append)
    call, calls = _flaky(2)
    assert pull_emporia.with_retries(call) == "ok"
    assert len(calls) == 3
    assert waits == [5.0, 10.0]


def test_gives_up_after_four_attempts(monkeypatch):
    monkeypatch.setattr(pull_emporia.time, "sleep", lambda s: None)
    call, calls = _flaky(99)
    with pytest.raises(requests.exceptions.ReadTimeout):
        pull_emporia.with_retries(call)
    assert len(calls) == 4
