"""Images saved from the user's browser are paired with the right link."""

import sys

import pytest

from asset_migrator.collector import Collector, Store
from asset_migrator.config import LimitConfig
from asset_migrator.models import MigratorError
from conftest import JOB, MJ, MJ2, image

HOSTS = ["cdn.midjourney.com"]
A = MJ  # .../0_1.png
B = MJ2


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "0_1.png").write_bytes(image("black"))  # was already there
    store = Store(tmp_path / "ws")
    return folder, store, lambda *links: Collector(list(links), folder, store, LimitConfig(), HOSTS)


def look(c):
    return c.poll() + c.poll()  # a file counts once it stopped growing


def stem(url):
    return url.rsplit("/", 1)[1].rsplit(".", 1)[0]


def test_saved_file_goes_to_the_open_link(setup):
    folder, store, make = setup
    c = make(A, B)
    assert look(c) == 0  # the old file is not used
    (folder / f"{stem(A)} (64).jpeg").write_bytes(image("green", "JPEG"))
    assert c.poll() == 0 and c.poll() == 1
    assert c.current == B and store.get(A).read() == image("green", "JPEG") and not store.get(B)


def test_other_downloads_are_ignored(setup):
    folder, store, make = setup
    c = make(A)
    (folder / "holiday.png").write_bytes(image())
    (folder / "me_x_11111111-2222-4333-8444-555555555555_1.png").write_bytes(image())
    assert look(c) == 0 and c.current == A


def test_unfinished_file_waits(setup):
    folder, _, make = setup
    c = make(A)
    (folder / f"{stem(A)} (1).png").write_bytes(image()[:40])
    assert look(c) == 0
    (folder / f"{stem(A)} (1).png").write_bytes(image())
    assert look(c) == 1 and c.current is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows notes the source address")
def test_address_noted_by_windows_wins(setup):
    folder, store, make = setup
    c = make(A, B)
    path = folder / "anything.png"
    path.write_bytes(image("pink"))
    with open(f"{path}:Zone.Identifier", "w") as handle:
        handle.write(f"[ZoneTransfer]\nZoneId=3\nHostUrl={B}\n")
    assert look(c) == 1 and store.get(B) and c.waiting == [A]


def test_skip_and_missing_folder(setup, tmp_path):
    c = setup[2](A, B)
    c.skip()
    assert c.current == B
    with pytest.raises(MigratorError, match="does not exist"):
        Collector([A], tmp_path / "none", setup[1], LimitConfig(), HOSTS)
