import io
import stat
import zipfile

import httpx
import pytest

from asset_migrator.config import LimitConfig
from asset_migrator.importer import LocalMatcher
from asset_migrator.models import MigratorError
from asset_migrator.providers.http_source import FetchError
from asset_migrator.providers.local_files import ArchiveError, from_bytes, load_path, load_zip
from conftest import JOB, JOB2, MJ, image, needs_symlinks, served

HOSTS = ["cdn.midjourney.com"]


def make_zip(entries) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


# --- downloads ---

def test_download_connects_to_checked_address(web):
    web.pages[MJ] = served(image())
    assert web.fetcher().get(MJ, HOSTS).data == image()


@pytest.mark.parametrize("url", ["http://cdn.midjourney.com/a.png", "https://other.com/a.png",
                                 "https://cdn.midjourney.com:8443/a.png", "https://u:p@cdn.midjourney.com/a.png"])
def test_unapproved_addresses(web, url):
    with pytest.raises(FetchError):
        web.fetcher().get(url, HOSTS)
    assert web.calls == []


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1", "fd00::1",
                                     "::ffff:127.0.0.1", "0.0.0.0", "100.64.0.1", "224.0.0.1", "2002:7f00:1::"])
def test_private_addresses_refused(web, address):
    web.addresses["cdn.midjourney.com"] = ["93.184.216.34", address]
    with pytest.raises(FetchError, match="private"):
        web.fetcher().get(MJ, HOSTS)
    assert web.calls == []


def test_redirects_are_checked(web):
    for target in ("https://evil.com/x.png", "http://cdn.midjourney.com/x.png", "https://127.0.0.1/x"):
        web.pages[MJ] = served(b"", status=302, location=target)
        with pytest.raises(FetchError):
            web.fetcher().get(MJ, HOSTS)
    web.pages[MJ] = served(b"", status=302, location="/ok.png")
    web.pages["https://cdn.midjourney.com/ok.png"] = served(image())
    assert web.fetcher().get(MJ, HOSTS).data == image()
    web.pages[MJ] = served(b"", status=302, location=MJ)
    with pytest.raises(FetchError, match="too many"):
        web.fetcher().get(MJ, HOSTS)


def test_refusals_are_not_retried_or_hammered(web):
    fetcher = web.fetcher()
    for i in range(6):
        url = f"https://cdn.midjourney.com/{i}.png"
        web.pages[url] = served(b"no", status=403)
        with pytest.raises(FetchError) as caught:
            fetcher.get(url, HOSTS)
        assert caught.value.blocked
    assert len(web.calls) == 3


def test_transient_errors_have_bounded_retries(web):
    web.pages[MJ] = [served(b"", status=503), served(image())]
    assert web.fetcher().get(MJ, HOSTS).data
    web.pages[MJ], web.calls = httpx.ConnectTimeout("x"), []
    with pytest.raises(FetchError, match="too long"):
        web.fetcher().get(MJ, HOSTS)
    assert len(web.calls) == 3


def test_oversized_download(web):
    web.pages[MJ] = served(b"x" * 500)
    with pytest.raises(FetchError, match="larger"):
        web.fetcher(LimitConfig(max_image_bytes=100)).get(MJ, HOSTS)


# --- archives and folders ---

def test_zip_and_folder(tmp_path):
    data = make_zip([(f"{JOB}/0_1.png", image()), ("notes.txt", "x"), ("__MACOSX/._a.png", "x")])
    files = load_zip(data, "export.zip", LimitConfig())
    assert [f.file_id for f in files] == [f"export.zip/{JOB}/0_1.png"] and files[0].read() == image()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/a.png").write_bytes(image())
    (tmp_path / "e.zip").write_bytes(data)
    assert [f.file_id for f in load_path(tmp_path, LimitConfig())] == ["sub/a.png"]
    assert len(load_path(tmp_path / "e.zip", LimitConfig())) == 1
    with pytest.raises(MigratorError):
        load_path(tmp_path / "missing", LimitConfig())


@pytest.mark.parametrize("name", ["../a.png", "/a.png", "C:/a.png", "a/../../b.png", "..\\a.png"])
def test_zip_traversal(name):
    with pytest.raises(ArchiveError, match="unsafe"):
        load_zip(make_zip([(name, image())]), "x.zip", LimitConfig())


def test_zip_symlink_bomb_size_count_duplicate():
    link = zipfile.ZipInfo("a.png")
    link.create_system, link.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
    cases = [([(link, "/etc/passwd")], "symbolic", LimitConfig()),
             ([("a.png", b"\0" * 5_000_000)], "bomb", LimitConfig()),
             ([("a.png", image(size=(99, 99)))], "larger", LimitConfig(max_image_bytes=50)),
             ([(f"{i}.png", b"x") for i in range(5)], "too many", LimitConfig(max_archive_entries=3)),
             ([("a.bin", b"x" * 500)], "too large", LimitConfig(max_archive_bytes=100))]
    for entries, why, limits in cases:
        with pytest.raises(ArchiveError, match=why):
            load_zip(make_zip(entries), "x.zip", limits)
    with pytest.raises(ArchiveError, match="readable"):
        load_zip(b"not a zip", "x.zip", LimitConfig())


@needs_symlinks
def test_folder_symlinks_are_ignored(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "secret.png").write_bytes(image())
    (tmp_path / "in/link.png").symlink_to(tmp_path / "secret.png")
    assert load_path(tmp_path / "in", LimitConfig()) == []


# --- matching ---

def match(url, names, trust=False, data=None):
    files = [from_bytes(n, data or f"{i}".encode()) for i, n in enumerate(names)]
    return LocalMatcher(files, trust).match(url)


def test_exact_id_and_variation():
    assert match(MJ, [f"x_{JOB}_0_1.png", f"x_{JOB}_0_2.png", f"x_{JOB2}_0_1.png"]).file.name == f"x_{JOB}_0_1.png"
    assert match(MJ, [f"{JOB}/0_1.png", f"{JOB}/0_1_384_N.webp"]).file.name == "0_1.png"


def test_uncertain_matches_are_only_offered():
    lone = match(MJ, [f"x_{JOB}_1.png"])
    assert lone.file is None and lone.candidates == [f"x_{JOB}_1.png"]
    assert match(MJ, [f"x_{JOB}_1.png"], trust=True).file
    two = match(MJ, [f"a_{JOB}_0_1.png", f"b_{JOB}_0_1.png"])
    assert two.file is None and len(two.candidates) == 2
    assert match(MJ, [f"a_{JOB}_0_1.png", f"b_{JOB}_0_1.png"], data=b"same").file
    same_name = match("https://cdn.midjourney.com/pics/cat.png", ["cat.png", "cat2.png"])
    assert same_name.file is None and same_name.candidates == ["cat.png"]
    assert match(MJ, ["castle.png"]).candidates == []
