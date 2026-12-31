import pytest


@pytest.fixture(autouse=True)
def isolate_obs_processes(monkeypatch):
    # A real driver reset while testing the service must never target desktop OBS.
    monkeypatch.setattr("autoclip.gpu_watchdog.open_obs", lambda stamp: None)
