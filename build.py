"""Pack this folder into dist/:

  ebay_lister-<version>-plugin.zip   just the plugin, for Settings → Plugins → Add a plugin
  ebay_lister-<version>.zip          the complete source

Run:  python build.py
"""
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKIP = {"dist", ".git", "__pycache__", ".venv", "venv", ".idea", ".vscode"}
PLUGIN = {"plugin.toml", "plugin.py", "draft.py", "ebayapi.py", "static", "templates", "LICENSE"}   # what FlipDesk needs


def pack(name: str, files: list[Path]) -> None:
    out = ROOT / "dist" / name
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, "ebay_lister/" + p.relative_to(ROOT).as_posix())
    print(f"{out} ({len(files)} files)")


version = tomllib.loads((ROOT / "plugin.toml").read_text(encoding="utf-8"))["plugin"]["version"]
source = [p for p in sorted(ROOT.rglob("*")) if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts)]
pack(f"ebay_lister-{version}-plugin.zip", [p for p in source if p.relative_to(ROOT).parts[0] in PLUGIN])
pack(f"ebay_lister-{version}.zip", source)
