from monitor.collectors.probes import NetworkProber
from monitor.config import ConfigManager


def test_gemini_web_is_added_to_preexisting_overseas_targets(tmp_path):
    cfg = ConfigManager(data_dir=tmp_path).get()
    configured_ids = [target.id for target in cfg.probes.endpoints]
    resolved = NetworkProber()._resolve_endpoints(cfg)

    assert "google_gemini" in configured_ids
    assert [target.id for target in resolved] == configured_ids + ["google_gemini_web"]
    website = resolved[-1]
    assert website.url == "https://gemini.google.com/app"
    assert 200 in website.expected_statuses
    assert 403 not in website.expected_statuses
    assert 429 not in website.expected_statuses

    cfg.probes.endpoints.append(website)
    assert [target.id for target in NetworkProber()._resolve_endpoints(cfg)].count("google_gemini_web") == 1


def test_domestic_relay_mode_uses_its_own_probe_targets(tmp_path):
    cfg = ConfigManager(data_dir=tmp_path).update({"network_mode": "domestic_relay"})

    targets = NetworkProber()._resolve_endpoints(cfg)

    assert [target.id for target in targets] == ["cn_baseline"]
