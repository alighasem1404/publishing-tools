import pytest

from asset_migrator.config import (Config, ConfigError, LimitConfig, config_from_dict, load_config,
                                   save_config)
from asset_migrator.validator import ValidationError, validate_image
from conftest import image

LIMITS = LimitConfig()


@pytest.mark.parametrize("fmt,ext", [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp"), ("GIF", "gif")])
def test_supported_formats(fmt, ext):
    info = validate_image(image(fmt=fmt), LIMITS)
    assert (info.format, info.ext, info.width) == (fmt, ext, 8)


@pytest.mark.parametrize("data,why", [
    (b"", "empty"), (b"<!DOCTYPE html><html>", "web page"), (b"<svg xmlns='x'/>", "SVG"), (b"BM1234", "Not a"),
    (image()[:60], "damaged"), (image("red", "JPEG", (400, 400))[:400], "damaged"),
    (b"\x89PNG\r\n\x1a\n" + b"junk" * 9, "damaged")])
def test_rejected_bytes(data, why):
    with pytest.raises(ValidationError, match=why):
        validate_image(data, LIMITS)


def test_mime_mismatch_and_limits():
    with pytest.raises(ValidationError, match="labelled"):
        validate_image(image(), LIMITS, "image/jpeg")
    with pytest.raises(ValidationError, match="labelled"):
        validate_image(image(), LIMITS, "text/html; charset=utf-8")
    assert validate_image(image(), LIMITS, "application/octet-stream")
    with pytest.raises(ValidationError, match="too large"):
        validate_image(image(size=(50, 50)), LimitConfig(max_pixels=100))
    with pytest.raises(ValidationError, match="larger"):
        validate_image(image(), LimitConfig(max_image_bytes=10))


def test_config_round_trip(tmp_path, cfg):
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    assert load_config(path) == cfg
    assert cfg.problems() == []


def test_empty_config_asks_for_everything():
    problems = " ".join(Config().problems())
    for word in ("local_clone", "base_branch", "assets_dir", "urls.mode", "naming.strategy"):
        assert word in problems


def test_example_config_loads():
    from pathlib import Path

    cfg = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert cfg.naming.strategy is None and not cfg.repository.push_enabled


@pytest.mark.parametrize("section,key,value,word", [
    ("repository", "assets_dir", "../x", "inside"), ("repository", "assets_dir", "a/.git/b", "inside"),
    ("repository", "assets_dir", "C:/x", "relative"), ("repository", "work_branch", "main", "separate"),
    ("repository", "work_branch", "--force", "valid branch"),
    ("repository", "branch_mode", "direct", "same name"), ("repository", "branch_mode", "x", "dedicated"),
    ("sources", "allowed_hosts", ["https://x.com/"], "host name"),
    ("sources", "direct_download_hosts", ["other.com"], "allowed host")])
def test_unsafe_settings(cfg, section, key, value, word):
    setattr(getattr(cfg, section), key, value)
    assert any(word in p for p in cfg.problems())


@pytest.mark.parametrize("base,word", [
    ("http://x.com/i", "https"), ("https://github.com/o/r/blob/main/a", "not image"), ("https://[bad", "https"),
    ("https://cdn.midjourney.com/x", "source host"), ("https://x.com/?a=1", "query")])
def test_unsafe_public_base(cfg, base, word):
    cfg.urls.mode, cfg.urls.public_base, cfg.urls.public_base_maps_to = "public_base", base, "repo_root"
    assert any(word in p for p in cfg.problems())


@pytest.mark.parametrize("remote", ["ext::sh -c x", "-u", "http://x.com/r", "https://u:p@github.com/o/r",
                                    "https://token@github.com/o/r"])
def test_unsafe_remote(cfg, remote):
    cfg.repository.local_clone, cfg.repository.remote = None, remote
    assert any("repository.remote " in p for p in cfg.problems())


@pytest.mark.parametrize("data", [{"typo": 1}, {"naming": {"padding": "3"}}, {"naming": {"lowercase": "yes"}},
                                  {"sources": {"allowed_hosts": "x"}}, {"naming": {"padding": True}}, []])
def test_schema_errors(data):
    if data == []:
        data = {"naming": [1]}
    with pytest.raises(ConfigError):
        config_from_dict(data)
