from dataclasses import replace

import pytest

from asset_migrator.config import NamingConfig
from asset_migrator.naming import (SAMPLE, STRATEGIES, NamingError, example, naming_problems,
                                   parse_midjourney, slugify, template_problem, unique_name, url_stem,
                                   validate_manual_name)

JOB = "a1b2c3d4-1111-4222-8333-444455556666"


def name(strategy, ctx=SAMPLE, taken=(), **options):
    return unique_name(ctx, NamingConfig(strategy=strategy, **options), set(taken))[0]


@pytest.mark.parametrize("strategy,expected,options", [
    ("original", "mountain-banner.png", {}),
    ("midjourney_id", f"{JOB}-0_1.png", {}),
    ("document_sequence", "home-001.png", {}),
    ("alt_text", "sunset-over-mountains.png", {}),
    ("prefix_sequence", "hero-010.png", {"prefix": "Hero", "start_index": 10}),
    ("content_hash", "b794f625a42c.png", {}),
    ("uuid", "550e8400-e29b-41d4-a716-446655440000.png", {}),
    ("template", "home-hero-001-b794f625.png", {"template": "{document}-hero-{index}-{hash8}.{ext}"}),
])
def test_every_strategy(strategy, expected, options):
    assert name(strategy, **options) == expected
    assert example(NamingConfig(strategy=strategy, **options)) == expected


def test_manual_needs_a_name():
    with pytest.raises(NamingError):
        name("manual")
    assert unique_name(SAMPLE, NamingConfig(strategy="manual"), set(), "cover.jpg")[0] == "cover.png"
    assert set(STRATEGIES) >= {"manual"}


def test_strategy_is_required():
    assert "choose" in naming_problems(NamingConfig())[0]
    assert naming_problems(NamingConfig(strategy="prefix_sequence"))
    assert naming_problems(NamingConfig(strategy="template", template="{bad}"))


def test_missing_information_uses_the_selected_fallback():
    bare = replace(SAMPLE, alt="", job_id="", variant="")
    assert name("alt_text", bare) == "home-001.png"
    assert name("midjourney_id", bare, missing_fallback="content_hash") == "b794f625a42c.png"
    with pytest.raises(NamingError):
        name("alt_text", bare, missing_fallback="error")
    final, notes = unique_name(bare, NamingConfig(strategy="template", template="{document}-{alt}-{index}"), set())
    assert final == "home-001.png" and "alt" in notes[0]


def test_collisions_never_share_a_name():
    taken = {"home-001.png"}
    assert name("document_sequence", taken=taken) == "home-001-b794f625.png"
    assert name("document_sequence", taken=taken, collision_policy="next_number") == "home-002.png"
    with pytest.raises(NamingError):
        name("document_sequence", taken=taken, collision_policy="manual")
    with pytest.raises(NamingError):
        unique_name(SAMPLE, NamingConfig(strategy="original"), {"cover.png"}, "Cover")


@pytest.mark.parametrize("raw,expected", [
    ("../../etc/passwd", "etc-passwd"), ("C:\\Windows\\x", "c-windows-x"), ("CON", "con-image"),
    ("shell.php.png", "shell-php"), ("a\x00b", "a-b"), ("  .hidden ", "hidden"), ("Crème brûlée", "creme-brulee"),
    ("日本", ""), ("a___b---c", "a_b-c"), ("x" * 300, "x" * 100), ("it's", "its")])
def test_slugs_are_safe(raw, expected):
    assert slugify(raw, NamingConfig()) == expected


def test_unicode_keep():
    cfg = NamingConfig(unicode="keep")
    assert slugify("Cafe\u0301 日本", cfg) == "café-日本"
    assert len(slugify("日" * 150, cfg).encode()) <= 200


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a\\b", "con", "x.php", ".x", "a b", "x" * 101, "a:b", "-x"])
def test_manual_names_are_validated(bad):
    with pytest.raises(NamingError):
        validate_manual_name(bad, "png", NamingConfig())


@pytest.mark.parametrize("bad", [
    None, "", "{unknown}", "{index.__class__}", "../{index}", "{index}/{alt}", "{index}.php", "{ext}-{index}",
    "static", "{index!r}", "{index", "$(whoami){index}", "{index}.{ext}.{ext}"])
def test_bad_templates(bad):
    assert template_problem(bad)


def test_midjourney_parsing():
    assert parse_midjourney(f"/{JOB}/0_1.png").variant == "0_1"
    assert parse_midjourney(f"/{JOB}/0_3_384_N.webp").variant == "0_3"
    assert parse_midjourney(f"/{JOB}/grid_0.png").variant == "grid_0"
    assert parse_midjourney(f"/u/{JOB[::-1].replace('-', '-')}/{JOB}/0_0.png").job_id == JOB
    export = parse_midjourney(f"me_a_castle_{JOB}_2.png")
    assert (export.variant, export.loose_index) == ("", "2")
    assert parse_midjourney("/plain/0_1.png") is None


def test_url_stem_ignores_query():
    assert url_stem("https://x.com/a/My%20Pic.png?x=/evil.png#f") == "My Pic"
