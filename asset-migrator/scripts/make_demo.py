"""Create a safe practice setup in the demo folder.

It contains its own Git repository, a stand-in for GitHub, sample content and
three generated images. Nothing in it can reach a real repository.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from asset_migrator.config import Config, save_config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "demo"
JOB = "a1b2c3d4-1111-4222-8333-44445555666"


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=Demo", "-c", "user.email=demo@example.com", *args],
                   cwd=path, check=True, capture_output=True)


def picture(path: Path, color: str, text: str) -> None:
    image = Image.new("RGB", (480, 270), color)
    ImageDraw.Draw(image).text((20, 20), text, fill="white")
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def main() -> None:
    if DEMO.exists():
        sys.exit(f"{DEMO} already exists. Delete that folder first to start over.")
    DEMO.mkdir()
    remote, site = DEMO / "pretend-github.git", DEMO / "my-site"
    git(DEMO, "init", "--bare", "-b", "main", str(remote))
    git(DEMO, "clone", str(remote), str(site))
    git(site, "checkout", "-B", "main")
    git(site, "config", "user.name", "Demo")
    git(site, "config", "user.email", "demo@example.com")
    (site / "content").mkdir()
    for name in ("home.md", "home.json", "home.html"):
        data = (ROOT / "samples" / name).read_bytes()
        (site / "content" / name).write_bytes(data)
    picture(site / "assets/midjourney/logo.png", "#444444", "Existing image")
    git(site, "add", ".")
    git(site, "commit", "-m", "Demo site")
    git(site, "push", "-u", "origin", "main")

    export = DEMO / "midjourney-export"
    picture(export / f"me_sunset_{JOB}6_0_1.png", "#b5532a", "Sunset over mountains")
    picture(export / f"me_castle_gate_{JOB}7_0.png", "#2a5db5", "Castle gate")  # match by hand

    cfg = Config(workspace=str(DEMO / "workspace"))
    cfg.repository.local_clone = str(site)
    cfg.repository.base_branch = "main"
    cfg.repository.assets_dir = "assets/midjourney"
    cfg.repository.push_enabled = True
    cfg.repository.commit_content = True
    cfg.urls.mode = "relative"
    save_config(cfg, DEMO / "config.yaml")
    print(f"Demo ready in {DEMO}\nContent files: {site / 'content'}\nImages: {export}")


if __name__ == "__main__":
    main()
