"""What a draft is: how one is filled in from an inventory item, and what it still needs before eBay takes it.

A draft is a plain dict in the plugin's store (key "draft:<item uuid>").
"""
from __future__ import annotations

import html
import re

from app.plugins import PluginStore, display_value, host

MAX_PHOTOS = 24
MAX_TITLE = 80
PRIVATE_FIELDS = ("computers.serial",)          # never put in a listing
_HTML = re.compile(r"</?(p|br|div|span|ul|ol|li|b|strong|i|em|h[1-6]|table|hr)\b[^>]*>", re.I)

# words in FlipDesk's free-text condition → eBay condition ID; first match wins
CONDITION_WORDS = [
    (r"parts|not working|repair|broken", "7000"), (r"new.*(defect|imperfect)", "1750"),
    (r"new (without|w/?o)|nwot|open.?box|new other", "1500"), (r"like new|excellent", "2990"),
    (r"refurb", "2500"), (r"(very good|vgc)", "4000"), (r"acceptable|fair|poor", "6000"),
    (r"\bnew\b|nwt|nib|sealed", "1000"), (r"used|pre-?owned|good|worn", "3000")]


def guess_condition(words: str | None, allowed: list[str]) -> str:
    """eBay condition ID for FlipDesk's condition text, limited to what the category accepts ('' = unsure)."""
    for pat, cid in CONDITION_WORDS:
        if words and re.search(pat, words, re.I):
            if not allowed or cid in allowed:
                return cid
            if 2990 <= int(cid) <= 6000 and "3000" in allowed:     # plain "Used" where there are no finer grades
                return "3000"
            return ""
    return ""


def facts(it) -> list[tuple[str, str, str]]:
    """[(full key, label, text)] of the plugin fields that have a value and may be shown to buyers."""
    vals, out = it.custom, []
    for key, f, _ in host.all_fields():
        v = vals.get(key)
        if v not in (None, "", False) and key not in PRIVATE_FIELDS:
            out.append((key, f.label, display_value(f, v)))
    return out


def chatgpt_draft(it, db) -> dict | None:
    if not host.active("chatgpt"):
        return None
    return PluginStore("chatgpt").get(f"draft:{it.uuid or it.id}", db=db)


def default_description(it) -> str:
    lines = [f"- {label}: {t}" for key, label, t in facts(it) if key != "clothing.nwt"]
    if it.brand and not any(line.lower().startswith("- brand:") for line in lines):
        lines.insert(0, f"- Brand: {it.brand}")
    if it.condition:
        lines.append(f"- Condition: {it.condition}")
    return it.title + ("\n\n" + "\n".join(lines) if lines else "")


def new_draft(it, db, defaults: dict | None = None) -> dict:
    gpt = chatgpt_draft(it, db) or {}
    d = {"item_id": it.id, "title": (gpt.get("title") or it.title or "")[:MAX_TITLE],
         "description": gpt.get("description") or default_description(it),
         "category_id": "", "category_name": "", "condition_id": "",
         "condition_note": it.custom.get("clothing.flaws") or "", "condition_descriptors": {},
         "price": it.original_price if it.listings else None, "quantity": max((it.quantity or 1) - (it.quantity_sold or 0), 1),
         "aspects": {}, "upc": "", "best_offer": False, "offer_accept": None, "offer_decline": None,
         "policy_shipping": "", "policy_returns": "", "policy_payment": "", "store_cat": "", "store_cat2": "",
         "weight_major": None, "weight_minor": None, "length": None, "width": None, "height": None,
         "uuid": "", "hub": None, "published": None, "queued": False, "tries": 0}
    d.update({k: v for k, v in (defaults or {}).items() if k in d})
    return d


def _size(gb) -> str:
    gb = float(gb)
    return f"{gb / 1000:g} TB" if gb >= 1000 and gb % 250 == 0 else f"{gb / 1024:g} TB" if gb >= 1024 and gb % 1024 == 0 else f"{gb:g} GB"


def known_specifics(it) -> dict[str, str]:
    """Item specifics we already know, by eBay's name for them (lower case)."""
    c, out = it.custom, {}
    for key, label, t in facts(it):                       # any plugin field named like the specific
        out.setdefault(label.lower(), t)
    if it.brand:
        out["brand"] = it.brand
    named = {"clothing.size": ("size", "us shoe size"), "clothing.size_type": ("size type",), "clothing.color": ("color", "colour"),
             "clothing.material": ("material", "outer shell material", "fabric type", "upper material"),
             "clothing.style": ("style",), "clothing.garment": ("type",),
             "clothing.shoe_width": ("shoe width",), "computers.device": ("type",), "computers.model": ("model",),
             "computers.mpn": ("mpn",), "computers.cpu": ("processor",), "computers.cores": ("number of cores",),
             "computers.gpu": ("gpu",), "computers.os": ("operating system",), "computers.ram_type": ("memory type", "ram type"),
             "computers.resolution": ("maximum resolution",)}
    for key, names in named.items():
        if c.get(key):
            out.update({n: str(c[key]) for n in names})
    if c.get("computers.ram_gb"):
        out["ram size"] = out["total capacity"] = f"{c['computers.ram_gb']:g} GB"
    if c.get("computers.ghz"):
        out["processor speed"] = f"{c['computers.ghz']:g} GHz"
    if c.get("computers.screen_in"):
        out["screen size"] = f"{c['computers.screen_in']:g} in"
    if c.get("computers.storage_gb"):
        ssd = "HDD" not in str(c.get("computers.storage_type") or "").upper()
        out["ssd capacity" if ssd else "hard drive capacity"] = out["storage capacity"] = _size(c["computers.storage_gb"])
    return out


def fill_specifics(it, aspects: list[dict], have: dict[str, list[str]]) -> dict[str, list[str]]:
    """Add what we know for the category's specifics; never replaces something already filled in."""
    norm = lambda s: re.sub(r"[\s.]", "", s).lower()  # noqa: E731
    known, out = known_specifics(it), dict(have)
    for a in aspects:
        v = known.get(a["name"].lower())
        if not v or out.get(a["name"]):
            continue
        match = next((x for x in a["values"] if norm(x) == norm(v)), None)
        if match or not a["select"]:
            out[a["name"]] = [(match or v)[:65]]
    return out


def to_html(text: str, footer: str = "") -> str:
    """Plain text → simple HTML; text that already is HTML is left alone (minus anything eBay calls active content)."""
    def one(t: str) -> str:
        t = (t or "").strip()
        if not t:
            return ""
        if _HTML.search(t):
            t = re.sub(r"<(script|iframe|object|embed|form|style)\b.*?</\1\s*>", "", t, flags=re.I | re.S)
            return re.sub(r"</?(script|iframe|object|embed|form|meta|link|base)\b[^>]*>", "", t, flags=re.I)
        out = []
        for block in re.split(r"\n\s*\n", t.replace("\r", "")):
            bullets: list[str] = []
            para: list[str] = []

            def flush():
                if para:
                    out.append("<p>" + "<br>".join(para) + "</p>")
                    para.clear()
                if bullets:
                    out.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
                    bullets.clear()
            for line in block.split("\n"):
                m = re.match(r"\s*[-•*]\s+(.*)", line)
                if m:
                    if para:
                        flush()
                    bullets.append(html.escape(m.group(1).strip(), quote=False))
                elif line.strip():
                    if bullets:
                        flush()
                    para.append(html.escape(line.strip(), quote=False))
            flush()
        return "".join(out)
    return one(text) + one(footer)


def problems(it, d: dict, n_photos: int, aspects: list[dict] | None, conds: dict | None, postal: str) -> list[str]:
    """What still has to be filled in before the draft can be published."""
    out = []
    if not d["title"].strip():
        out.append("Add a title")
    elif len(d["title"]) > MAX_TITLE:
        out.append(f"Shorten the title to {MAX_TITLE} characters")
    if not d["description"].strip():
        out.append("Add a description")
    if not n_photos:
        out.append("Add at least one photo")
    if not d["category_id"]:
        out.append("Choose a category")
    if not d["price"] or d["price"] <= 0:
        out.append("Set a price")
    left = (it.quantity or 1) - (it.quantity_sold or 0)
    if d["quantity"] > max(left, 1):
        out.append(f"Quantity is {d['quantity']} but you have {max(left, 0)}")
    if conds and conds["conditions"]:
        c = next((c for c in conds["conditions"] if c["id"] == d["condition_id"]), None)
        if c is None and (conds["required"] or d["condition_id"]):
            out.append("Choose a condition")
        for x in (c or {}).get("descriptors") or []:
            got = d["condition_descriptors"].get(x["id"]) or {}
            if x["required"] and not (got.get("values") or got.get("text")):
                out.append(f"Fill in {x['name'] or 'the condition details'}")
    for a in aspects or []:
        if a["required"] and not d["aspects"].get(a["name"]):
            out.append(f"Fill in {a['name']}")
    if any(len(v) > 65 for vals in d["aspects"].values() for v in vals):
        out.append("Shorten item specifics to 65 characters each")
    if sum(1 for v in d["aspects"].values() if v) > 45:
        out.append("eBay allows 45 item specifics")
    for k, label in (("policy_shipping", "shipping"), ("policy_returns", "return"), ("policy_payment", "payment")):
        if not d[k]:
            out.append(f"Choose a {label} policy")
    if d["best_offer"] and d["price"]:
        a, m = d["offer_accept"], d["offer_decline"]
        if (a and a >= d["price"]) or (m and m >= d["price"]) or (a and m and m >= a):
            out.append("Best Offer limits must go: decline below, accept above, both under the price")
    if not postal:
        out.append("Set your item location ZIP / postal code in Settings → Plugins")
    if it.sku and len(it.sku) > 50:
        out.append("eBay allows 50 characters for the SKU")
    return out
