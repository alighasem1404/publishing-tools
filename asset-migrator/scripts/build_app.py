"""Build the one-file Windows app: python scripts/build_app.py

Needs: pip install -e ".[build]". The result is dist/Asset Migrator.exe.
"""

from pathlib import Path

import PyInstaller.__main__
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "build"


def art() -> tuple[Path, Path]:
    WORK.mkdir(exist_ok=True)
    icon = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(icon)
    draw.rounded_rectangle((16, 16, 240, 240), 44, fill="#1f5f8b")
    draw.ellipse((158, 56, 198, 96), fill="#ffd166")
    draw.polygon([(44, 200), (104, 104), (148, 168), (172, 138), (212, 200)], fill="white")
    icon.save(WORK / "icon.ico", sizes=[(s, s) for s in (16, 32, 48, 256)])
    splash = Image.new("RGB", (420, 160), "#1f5f8b")
    splash.paste(icon.resize((96, 96)), (28, 32), icon.resize((96, 96)))
    draw = ImageDraw.Draw(splash)
    draw.text((148, 48), "Asset Migrator", fill="white", font=ImageFont.load_default(28))
    draw.text((148, 92), "Starting...", fill="white", font=ImageFont.load_default(18))
    splash.save(WORK / "splash.png")
    return WORK / "icon.ico", WORK / "splash.png"


def main() -> None:
    icon, splash = art()
    PyInstaller.__main__.run([
        str(ROOT / "launcher.py"), "--name", "Asset Migrator", "--onefile", "--windowed", "--noconfirm", "--clean",
        "--icon", str(icon), "--splash", str(splash), "--add-data", f"{ROOT / 'app.py'}:.",
        "--collect-submodules", "asset_migrator", "--collect-data", "asset_migrator", "--collect-data", "streamlit", "--copy-metadata", "streamlit",
        "--collect-submodules", "streamlit", "--hidden-import", "sqlite3",
        "--distpath", str(ROOT / "dist"), "--workpath", str(WORK), "--specpath", str(WORK)])


if __name__ == "__main__":
    main()
