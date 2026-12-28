"""Hourly low, middle and high cloud, stored with the weather."""
import pytest
import weather


@pytest.fixture
def service(monkeypatch, tmp_path):
    asked = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"hourly": {"time": [0, 3600, 7200, 10800], "cloud_cover_low": [1, 2, None, 4], "cloud_cover_mid": [0, 0, 0, 0], "cloud_cover_high": [90, 91, 92, 93]}}
    monkeypatch.setattr(weather, "LAYERS_FILE", tmp_path / "layers.json")
    monkeypatch.setattr(weather.requests, "get", lambda url, params, timeout: asked.append(params) or Reply())
    return asked


def test_layers_fill_in_the_past_once_then_refresh_each_hour(service):
    wrote = []
    log = lambda now: weather.log_cloud_layers("net-a", 10.2349, -20.1106, now=now, write=wrote.append)
    assert log(8000) == 2                                                    # not the hour without a figure, nor the one still to come
    assert service[0]["past_days"] == 92 and (service[0]["latitude"], service[0]["longitude"]) == (10.23, -20.11)      # rounded before it leaves
    assert "network_id=net-a low_pct=2.0,mid_pct=0.0,high_pct=91.0 3600000000000" in wrote[0]
    assert log(9000) == 0 and len(service) == 1
    assert log(11000) == 3 and service[1]["past_days"] == 2
    log(11000 + 10 * 86400)
    assert service[2]["past_days"] == 12                                     # a gap is filled in


def test_a_failed_write_is_tried_again(service):
    def fail(body):
        raise OSError("down")
    with pytest.raises(OSError):
        weather.log_cloud_layers("net-a", 10.0, 20.0, now=8000, write=fail)
    assert weather.log_cloud_layers("net-a", 10.0, 20.0, now=8001, write=lambda body: None) == 2 and service[1]["past_days"] == 92
