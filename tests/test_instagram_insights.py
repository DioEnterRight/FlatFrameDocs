"""Instagram insights: a refused metric is skipped, but a token that may read NO metric is an error (logged by
analytics), never a silent row of zeros that looks like a video nobody watched."""

import pytest

from flatframe import instagram


class R:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def test_partial_metrics_still_count(monkeypatch):
    monkeypatch.setenv("IG_PAGE_TOKEN", "t")

    def get(url, params, timeout):
        if "," in params["metric"] or params["metric"] == "saved":
            return R({"error": {"message": "metric saved not supported"}})
        return R({"data": [{"name": params["metric"], "values": [{"value": 7}]}]})

    monkeypatch.setattr(instagram.requests, "get", get)
    out = instagram.insights("m1")
    assert out["ig_views"] == 7 and out["ig_likes"] == 7 and out["ig_saves"] == 0


def test_no_readable_metric_is_an_error(monkeypatch):
    monkeypatch.setenv("IG_PAGE_TOKEN", "t")
    monkeypatch.setattr(instagram.requests, "get", lambda url, params, timeout: R({"error": {"message": "(#10) permission missing"}}))
    with pytest.raises(RuntimeError, match="permission missing"):
        instagram.insights("m1")
