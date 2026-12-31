"""只解析合成环境，不接触实际服务。"""

import pytest

from home_service.webdav import WebDAV


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv("HOME_WEBDAV_URL", "https://storage.example.org/private/")
    monkeypatch.setenv("HOME_WEBDAV_USER", "example-user")
    monkeypatch.setenv("HOME_WEBDAV_PASSWORD", "example-password")
    monkeypatch.setenv("HOME_WEBDAV_ROOT", "/private space/audio/")


def test_dav_escapes_each_path_segment_and_hides_configuration(config):
    dav = WebDAV.load()
    assert dav.path("a/b c#.wav") == "https://storage.example.org/private/private%20space/audio/a/b%20c%23.wav"
    assert "example" not in repr(dav)


@pytest.mark.parametrize("key,invalid", [
    ("URL", ""), ("USER", ""), ("PASSWORD", " "), ("USER", "a:b"),
    ("URL", "https://a:b@example.org"), ("URL", "https://example.org/a?token=x"),
    ("URL", "https://example.org/a#x"), ("URL", "http://example.org"),
    ("URL", "http://169.254.169.254"), ("URL", "http://192.168.1.1@example.org"),
    ("ROOT", "../unsafe"), ("ROOT", "a//b"), ("ROOT", "a\\b"),
])
def test_invalid_config_fails_closed_without_echoing_values(config, monkeypatch, key, invalid):
    monkeypatch.setenv("HOME_WEBDAV_" + key, invalid)
    with pytest.raises(ValueError, match="^Invalid WebDAV configuration$"):
        WebDAV.load()


def test_local_default_and_private_network_compatibility(config, monkeypatch):
    monkeypatch.setenv("HOME_WEBDAV_URL", "http://192.168.0.1/dav")
    monkeypatch.delenv("HOME_WEBDAV_ROOT")
    assert WebDAV.load().root == "录音原件"
    for key in ("URL", "USER", "PASSWORD"):
        monkeypatch.delenv("HOME_WEBDAV_" + key)
    assert WebDAV.load() is None
