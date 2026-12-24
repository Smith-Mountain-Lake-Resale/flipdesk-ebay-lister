"""Pack this folder into dist/ebay_lister-<version>.zip, ready for Settings → Plugins → Add a plugin.

Run:  python build.py
"""
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKIP = {"dist", ".git", "__pycache__", ".venv", "venv", ".idea", ".vscode"}

version = tomllib.loads((ROOT / "plugin.toml").read_text(encoding="utf-8"))["plugin"]["version"]
out = ROOT / "dist" / f"ebay_lister-{version}.zip"
out.parent.mkdir(exist_ok=True)
files = [p for p in sorted(ROOT.rglob("*")) if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts)]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in files:
        z.write(p, "ebay_lister/" + p.relative_to(ROOT).as_posix())
print(f"{out} ({len(files)} files)")
