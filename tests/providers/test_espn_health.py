"""The banner follows the host circuit, including recovery, independently of run metrics."""

from teamarr.api.routes.health import health_check
from teamarr.providers import base_client


def test_banner_only_follows_sustained_denials_and_backoff_resets(monkeypatch):
    now = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: now)
    gate = base_client._espn_forbidden["site.api.espn.com"]
    for status in [403, 200] * 10 + [403] * 4:
        gate.finish(gate.admit(), status)
        assert not health_check()["espn_recent_403"]
    gate.finish(gate.admit(), 403)
    for delay in (60, 120, 240, 480, 600, 600):
        now += delay - 1
        assert health_check()["espn_recent_403"] and gate.blocked()
        now += 1
        probe = gate.admit()
        assert probe is base_client._Admission.PROBE
        gate.finish(probe, 403)
    now += 600
    gate.finish(gate.admit(), 200)
    assert health_check()["espn_recent_403"]
    now += 60
    assert not health_check()["espn_recent_403"]
    for _ in range(5):
        gate.finish(gate.admit(), 403)
    now += 60
    assert gate.admit() is base_client._Admission.PROBE
