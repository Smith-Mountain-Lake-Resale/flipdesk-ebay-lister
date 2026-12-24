"""eBay listing drafts — a FlipDesk plugin.

Adds to every item: a photo gallery (up to 24 photos; the first is the item's main photo) and one eBay draft.
From a draft you can
  * send a copy to Seller Hub → Drafts (eBay's Feed API) and finish it on eBay, or
  * complete everything in FlipDesk, check it with eBay and publish it.
New items can get a draft automatically. Nothing is ever published without someone pressing Publish.
"""
from __future__ import annotations

import html
import json
import threading
import time
import uuid as uuidlib
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from app import config, settings
from app.db import SessionLocal
from app.models import Item, Listing, PluginData
from app.services import ebay, listing_rules, sync
from app.services.ebay import EbayError
from app.util import parse_iso, to_float, utcnow

from . import draft as D
from . import ebayapi as E

UPLOADS = config.DATA_DIR / "uploads"
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")
MAX_BYTES = 12 * 1024 * 1024
POLL_SECONDS = 3          # tests set this to 0
AUTO_OFF, AUTO_PREPARE, AUTO_HUB = "off", "prepare", "prepare and send to Seller Hub"
OPEN_HUB = ("processing", "sent", "unknown")
DEFAULT_KEYS = ("policy_shipping", "policy_returns", "policy_payment", "store_cat", "store_cat2", "best_offer")

_locks: dict[int, threading.RLock] = {}
_locks_guard = threading.Lock()


def lock(iid: int) -> threading.RLock:
    """One change at a time per item, so a double click can't list something twice."""
    with _locks_guard:
        return _locks.setdefault(iid, threading.RLock())


class Problem(Exception):
    """Something the user has to sort out; the message is shown to them."""


def register(api):
    api.setting("auto", "Drafts for new items", type="choice", choices=[AUTO_OFF, AUTO_PREPARE, AUTO_HUB], default=AUTO_OFF,
                help="Items added while this is on get a draft with eBay's best-matching category. The third choice also sends "
                     "it to Seller Hub → Drafts (not while Automations → Dry-run mode is on). Nothing is ever published automatically.")
    api.setting("auto_wait", "Wait this many minutes after an item is added", type="int", default=15,
                help="Time to finish adding details and photos.")
    api.setting("auto_photo", "Wait until the item has a photo", type="bool", default=True)
    api.setting("postal_code", "Item location ZIP / postal code", default="", help="Where your items ship from. Needed to publish.")
    api.setting("footer", "Text at the end of every description", default="",
                help="Plain text or simple HTML, e.g. “Ships within 1 business day.”")
    api.setting("make_sku", "Give items without a SKU one (FD-123)", type="bool", default=True,
                help="Done when a draft goes to eBay. FlipDesk uses the SKU to link the listing back to the item.")

    L = Lister(api)

    # ------------------------------------------------------------------ item page and dashboard
    @api.item_panel(title="Photos & eBay listing", order=5)
    def panel(item, request, db):
        d = L.get(item, db)
        url, live = api.url(f"items/{item.id}"), L.live(item)
        state = L.state(item, d)
        out = [L.gallery(item, request, db), '<div class="row" style="margin-top:12px">']
        if live and not (d and d["published"]):
            out.append(f'<span class="small muted">Already listed on eBay as #{html.escape(live.ebay_item_id)}.</span>')
        else:
            out.append(f'<a class="btn sm primary" href="{url}">{"Open eBay draft" if d else "Create eBay draft"}</a>')
        if d:
            out.append(f'<span class="pill {state[0]}">{html.escape(state[1])}</span>')
        return "".join(out) + "</div>"

    @api.dashboard_card(title="eBay drafts")
    def card(request, db):
        rows = [(d, it) for d, it in L.all(db) if L.state(it, d)[2] == "open"]
        if not rows:
            return None
        ready = sum(1 for d, _ in rows if d.get("todo") == 0)
        return (f'<div class="kpi"><div class="v"><a href="{api.url("drafts")}">{len(rows)}</a></div>'
                f'<div class="s">to finish · {ready} ready to publish</div></div>')

    api.nav("eBay drafts", api.url("drafts"), icon="link")
    r = api.router()

    # ------------------------------------------------------------------ pages
    @r.get("/drafts")
    def drafts(request: Request):
        db = SessionLocal()
        try:
            rows = [{"it": it, "d": d, "state": L.state(it, d), "photo": (L.photos(it, db) or [{}])[0].get("file")}
                    for d, it in L.all(db)]
            have = {x["it"].id for x in rows}
            todo = [it for it in db.query(Item).filter(Item.status == "unlisted").order_by(Item.id.desc()).limit(60 + len(have))
                    if it.id not in have][:50]
            return api.render(request, "drafts.html", {
                "open": [x for x in rows if x["state"][2] == "open"], "done": [x for x in rows if x["state"][2] != "open"][:50],
                "todo": todo, "api": api, "auto": api.get_setting("auto"), "V": L.version})
        finally:
            db.close()

    @r.get("/items/{iid}")
    def editor(iid: int, request: Request):
        db = SessionLocal()
        try:
            it = L.item(db, iid)
            d = L.get(it, db) or D.new_draft(it, db, api.store.get("defaults", db=db))
            return api.render(request, "editor.html", L.context(it, d, request, db))
        finally:
            db.close()

    @r.post("/items/{iid}")
    async def act(iid: int, request: Request):
        f = await api.web.form(request)
        do = f.get("do") or "save"
        admin = api.web.is_admin(request)
        kind, msg, extra = await run_in_threadpool(L.act, iid, f, do, admin)
        if extra is not None:
            return Response(extra, media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="ebay-draft-{iid}.csv"'})
        return api.web.redirect(api.url(f"items/{iid}"), request, msg, kind)

    @r.post("/drafts/csv")
    async def bulk_csv(request: Request):
        f = await api.web.form(request)
        ids = [int(x) for x in f.getlist("id") if str(x).isdigit()][:200]
        try:
            data = await run_in_threadpool(L.csv, ids)
        except (Problem, EbayError, httpx.HTTPError) as exc:
            return api.web.redirect(api.url("drafts"), request, str(exc) or "Couldn't reach eBay.", "err")
        return Response(data, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="ebay-drafts.csv"'})

    @r.get("/api/categories")
    def categories(q: str = ""):
        db = SessionLocal()
        try:
            if len(q.strip()) < 2:
                return {"categories": []}
            return {"categories": E.suggest_categories(L.account(db).marketplace_id or "EBAY_US", q.strip())}
        except (Problem, EbayError, httpx.HTTPError) as exc:
            return JSONResponse({"error": str(exc) or "Couldn't reach eBay."}, 502)
        finally:
            db.close()

    # ------------------------------------------------------------------ photos (JSON, used by static/lister.js)
    @r.post("/items/{iid}/photos")
    async def photos(iid: int, request: Request):
        f = await api.web.form(request)
        up = f.get("photo")
        data = await up.read(MAX_BYTES + 1) if hasattr(up, "read") else b""
        return await run_in_threadpool(L.change_photos, iid, f.get("do") or "", f.get("id") or "",
                                       getattr(up, "filename", "") or "", data)

    # ------------------------------------------------------------------ events and the background job
    @api.on("item.deleted")
    def deleted(item_id, db):
        for row in db.query(PluginData).filter(PluginData.plugin == api.id, PluginData.value.like(f'{{"item_id": {int(item_id)},%')):
            v = json.loads(row.value)
            for p in v.get("list") or [] if row.key.startswith("photos:") else []:
                L.remove_file(p, db)
            db.delete(row)
        db.commit()

    api.job(L.job, minutes=5, name="drafts")


class Lister:
    def __init__(self, api):
        self.api = api
        self.version = api._p.version

    # ================================================================== lookups
    def item(self, db, iid: int) -> Item:
        it = db.get(Item, iid)
        if it is None:
            raise HTTPException(404)
        return it

    @staticmethod
    def key(it) -> str:
        return it.uuid or f"id-{it.id}"

    def get(self, it, db) -> dict | None:
        d = self.api.store.get(f"draft:{self.key(it)}", db=db)
        return {**D.new_draft(it, db), **d} if d else None

    def put(self, it, d: dict, db) -> None:
        """Save and commit. item_id goes first: item.deleted finds the row by it."""
        d["updated"] = utcnow().strftime("%Y-%m-%d %H:%M")
        self.api.store.set(f"draft:{self.key(it)}", {"item_id": it.id, **d, "item_id": it.id}, db=db)
        db.commit()

    def all(self, db) -> list[tuple[dict, Item]]:
        ds = [json.loads(v) for (v,) in db.query(PluginData.value).filter(
            PluginData.plugin == self.api.id, PluginData.key.like("draft:%")).order_by(PluginData.updated_at.desc())]
        ids = [d["item_id"] for d in ds]
        items = {}
        for i in range(0, len(ids), 500):
            items.update({it.id: it for it in db.query(Item).filter(Item.id.in_(ids[i:i + 500]))})
        return [(d, items[d["item_id"]]) for d in ds if d["item_id"] in items]

    def account(self, db):
        acct = sync.account(db)
        if not acct:
            raise Problem("Connect your eBay account first (Settings → eBay setup).")
        return acct

    @staticmethod
    def live(it) -> Listing | None:
        return next((x for x in it.listings if x.status == "active" or x.pending_relist), None)

    def state(self, it, d) -> tuple[str, str, str]:
        """(pill class, text, open|done) for lists and the item page."""
        if not d:
            return "", "", "open"
        if d.get("published"):
            return "listed", "Published", "done"
        if self.live(it):
            return "listed", "Listed on eBay", "done"
        if it.status in ("sold", "written_off"):
            return "sold", it.status.replace("_", " "), "done"
        hub = (d.get("hub") or {}).get("status")
        if hub:
            return {"processing": ("info", "Sending to Seller Hub", "open"), "sent": ("info", "In Seller Hub drafts", "open"),
                    "unknown": ("medium", "Check Seller Hub", "open")}.get(hub, ("error", "Not sent to Seller Hub", "open"))
        return ("ok", "Ready to publish", "open") if d.get("todo") == 0 else ("unlisted", "Draft", "open")

    # ================================================================== photos
    def photos(self, it, db) -> list[dict]:
        """The item's photos in listing order. A photo added on FlipDesk's own item form comes first."""
        got = self.api.store.get(f"photos:{self.key(it)}", {}, db=db) or {}
        out = [p for p in got.get("list") or [] if (UPLOADS / p["file"]).is_file()]
        main = it.photo
        if main and Path(main).suffix.lower() in PHOTO_EXT and main not in [p["file"] for p in out] and (UPLOADS / main).is_file():
            out.insert(0, {"file": main})
        return out

    def save_photos(self, it, photos: list[dict], db) -> None:
        self.api.store.set(f"photos:{self.key(it)}", {"item_id": it.id, "list": photos}, db=db)
        db.commit()

    def remove_file(self, p: dict, db) -> None:
        if p.get("own") and not db.query(Item.id).filter(Item.photo == p["file"]).first():
            (UPLOADS / p["file"]).unlink(missing_ok=True)

    @staticmethod
    def public(photos: list[dict]) -> list[dict]:
        return [{"id": Path(p["file"]).stem, "url": "/uploads/" + quote(p["file"])} for p in photos]

    def change_photos(self, iid: int, do: str, pid: str, name: str, data: bytes):
        """add | delete | order (pid = comma-separated ids). Answers with the new list."""
        db = SessionLocal()
        try:
            with lock(iid):
                it = self.item(db, iid)
                photos = self.photos(it, db)
                gone = None
                if do == "add":
                    ext = Path(name).suffix.lower()
                    if ext not in PHOTO_EXT:
                        return JSONResponse({"error": f"{name or 'That file'} isn't a photo eBay takes (JPG, PNG, WEBP, GIF or HEIC)."}, 400)
                    if not data or len(data) > MAX_BYTES:
                        return JSONResponse({"error": f"{name} is empty or over 12 MB."}, 400)
                    if len(photos) >= D.MAX_PHOTOS:
                        return JSONResponse({"error": f"eBay allows {D.MAX_PHOTOS} photos per listing."}, 400)
                    rel = f"items/{uuidlib.uuid4().hex}{ext}"
                    (UPLOADS / "items").mkdir(parents=True, exist_ok=True)
                    (UPLOADS / rel).write_bytes(data)
                    photos.append({"file": rel, "own": True})
                elif do == "delete":
                    gone = next((p for p in photos if Path(p["file"]).stem == pid), None)
                    photos = [p for p in photos if p is not gone]
                elif do == "order":
                    pos = {x: i for i, x in enumerate(pid.split(","))}
                    photos.sort(key=lambda p: pos.get(Path(p["file"]).stem, 999))
                first = photos[0]["file"] if photos else None
                if it.photo != first:
                    it.photo = first
                self.save_photos(it, photos, db)
                if gone:
                    self.remove_file(gone, db)
                return {"photos": self.public(photos)}
        finally:
            db.close()

    def hosted(self, it, acct, db) -> list[str]:
        """Addresses of the item's photos on eBay's picture service, uploading those that aren't there (any more)."""
        env, urls = ebay.env(), []
        photos = self.photos(it, db)[:D.MAX_PHOTOS]
        for p in photos:
            exp = parse_iso(p.get("exp"))
            if p.get("eps") and p.get("env") == env and exp and exp > utcnow() + timedelta(days=3):
                urls.append(p["eps"])
                continue
            path = UPLOADS / p["file"]
            if path.stat().st_size > MAX_BYTES:
                raise Problem("The main photo is over 12 MB, which eBay doesn't take. Replace it with a smaller one.")
            p["eps"], p["exp"] = E.upload_photo(db, acct, path.name, path.read_bytes())
            p["env"] = env
            urls.append(p["eps"])
            self.save_photos(it, photos, db)
        return urls

    def gallery(self, it, request, db) -> str:
        from app.web import csrf_token
        data = html.escape(json.dumps(self.public(self.photos(it, db))))
        base = self.api.url("static")
        return (f'<link rel="stylesheet" href="{base}/lister.css?v={self.version}">'
                f'<div class="elg" data-url="{self.api.url(f"items/{it.id}/photos")}" data-max="{D.MAX_PHOTOS}" '
                f'data-csrf="{html.escape(csrf_token(request))}" data-photos="{data}"></div>'
                f'<script src="{base}/lister.js?v={self.version}" defer></script>')

    # ================================================================== the editor
    def category_info(self, market: str, cid: str, db) -> tuple[list[dict], dict]:
        st = self.api.store
        aspects = E.cached(st, f"aspects:{market}:{cid}", 24 * 7, lambda: E.category_aspects(market, cid), db)
        conds = E.cached(st, f"conds:{market}:{cid}", 24 * 7, lambda: E.category_conditions(market, cid), db)
        db.commit()
        return aspects, conds

    def policies(self, acct, db, fresh: bool = False) -> dict:
        v = E.cached(self.api.store, f"policies:{ebay.env()}:{acct.marketplace_id}", 24,
                     lambda: E.business_policies(db, acct), db, fresh)
        db.commit()
        return v

    def context(self, it, d: dict, request, db) -> dict:
        aspects, conds, pols, notes = [], {"required": False, "conditions": []}, {}, []
        market = "EBAY_US"
        try:
            acct = self.account(db)
            market = acct.marketplace_id or market
            if d["category_id"]:
                aspects, conds = self.category_info(market, d["category_id"], db)
            pols = self.policies(acct, db)
            self.single_policies(d, pols)
        except (Problem, EbayError, httpx.HTTPError) as exc:
            db.rollback()
            notes.append(str(exc) or "Couldn't reach eBay.")
        photos = self.photos(it, db)
        names = {a["name"] for a in aspects}
        aspects = sorted(aspects, key=lambda a: (not a["required"], not a["recommended"]))
        main = [a for a in aspects if a["required"] or a["recommended"] or d["aspects"].get(a["name"])]
        gpt = D.chatgpt_draft(it, db)
        return {"it": it, "d": d, "saved": self.get(it, db) is not None, "live": self.live(it), "state": self.state(it, d),
                "aspects": main, "more": [a for a in aspects if a not in main],
                "other": "\n".join(f"{k}: {'; '.join(v)}" for k, v in d["aspects"].items() if k not in names and v),
                "conds": conds, "pols": pols, "notes": notes,
                "problems": D.problems(it, d, len(photos), aspects, conds, self.api.get_setting("postal_code")),
                "gallery": self.gallery(it, request, db), "stores": listing_rules.store_categories(), "us": market == "EBAY_US",
                "hub_ok": market == "EBAY_US" and ebay.env() != "sandbox",
                "currency": E.COUNTRY.get(market, ("US", "USD"))[1], "sku_plan": it.sku or (f"FD-{it.id}" if self.api.get_setting("make_sku") else ""),
                "gpt": gpt if gpt and (gpt.get("title") != d["title"] or gpt.get("description") != d["description"]) else None,
                "has_policies": all(pols.get(k) for k in ("shipping", "returns", "payment")), "api": self.api, "V": self.version}

    @staticmethod
    def single_policies(d: dict, pols: dict) -> None:
        """Pick a policy when there's only one, and drop one that no longer exists on eBay."""
        for k in ("shipping", "returns", "payment"):
            ids = [p["id"] for p in pols.get(k) or []]
            if d[f"policy_{k}"] not in ids:
                d[f"policy_{k}"] = ids[0] if len(ids) == 1 else ""

    def read_form(self, it, d: dict, f) -> None:
        s = lambda k: (f.get(k) or "").strip()  # noqa: E731
        num = lambda k: to_float(s(k), None)  # noqa: E731
        d["title"], d["description"] = " ".join(s("title").split())[:200], s("description")[:200_000]
        cid = "".join(c for c in s("category_id") if c.isdigit())[:12]
        if cid != d["category_id"]:
            d["category_name"] = ""
        d["category_id"] = cid
        if s("category_name"):
            d["category_name"] = s("category_name")[:300] if cid == s("category_for") else ""
        d["condition_note"], d["upc"] = s("condition_note")[:1000], s("upc")[:40]
        if "condition_id" in f:
            d["condition_id"] = s("condition_id")
            d["condition_descriptors"] = {}
            pre = f"desc_{d['condition_id']}_"
            for k in f:
                if k.startswith(pre):
                    vals = [v for v in f.getlist(k) if v]
                    if vals:
                        dk = k[len(pre):]
                        d["condition_descriptors"][dk.removesuffix("_text")] = {"text": vals[0][:30]} if dk.endswith("_text") else {"values": vals}
        d["price"], d["quantity"] = num("price"), max(int(num("quantity") or 1), 1)
        d["best_offer"] = f.get("best_offer") == "on"
        for k in ("offer_accept", "offer_decline", "weight_major", "weight_minor", "length", "width", "height"):
            v = num(k)
            d[k] = v if v and v > 0 else None
        for k in ("policy_shipping", "policy_returns", "policy_payment", "store_cat", "store_cat2"):
            if k in f:
                d[k] = s(k)
        asp: dict[str, list[str]] = {}
        for i in range(500):
            name = f.get(f"asp_n_{i}")
            if name is None:
                break
            raw = s(f"asp_v_{i}")
            vals = [v.strip() for v in raw.split(";")] if f.get(f"asp_m_{i}") else [raw]
            if any(vals):
                asp[name] = [v for v in vals if v]
        for line in s("other").splitlines():
            name, sep, val = line.partition(":")
            if sep and name.strip() and val.strip():
                asp[name.strip()[:65]] = [v.strip() for v in val.split(";") if v.strip()]
        d["aspects"] = asp

    def after_category(self, it, d: dict, market: str, db) -> None:
        """A category was chosen: keep what still applies and fill in what the item already tells us."""
        aspects, conds = self.category_info(market, d["category_id"], db)
        d["aspects"] = D.fill_specifics(it, aspects, d["aspects"])
        ids = [c["id"] for c in conds["conditions"]]
        if d["condition_id"] not in ids:
            d["condition_id"], d["condition_descriptors"] = D.guess_condition(it.condition, ids) if ids else "", {}

    def act(self, iid: int, f, do: str, admin: bool) -> tuple[str, str, bytes | None]:
        """Save the form, then do what the pressed button says. Returns (flash kind, message, file)."""
        db = SessionLocal()
        try:
            with lock(iid):
                it = self.item(db, iid)
                old = self.get(it, db)
                if do == "delete":
                    self.api.store.delete(f"draft:{self.key(it)}", db=db)
                    db.commit()
                    return "ok", "Draft deleted. The photos stay with the item.", None
                if do == "restart" and old:
                    if self.live(it):
                        raise Problem("This item is still live on eBay.")
                    old.update(uuid="", published=None, hub=None, quantity=max((it.quantity or 1) - (it.quantity_sold or 0), 1))
                    self.put(it, old, db)
                    return "ok", "Ready to list again. Check the price and quantity.", None
                if old and old["published"]:
                    raise Problem("This draft is already published. Change the live listing on eBay.")
                d = old or D.new_draft(it, db, self.api.store.get("defaults", db=db))
                before = d["category_id"]
                self.read_form(it, d, f)
                if do == "chatgpt":
                    gpt = D.chatgpt_draft(it, db) or {}
                    d["title"] = (gpt.get("title") or d["title"])[:D.MAX_TITLE]
                    d["description"] = gpt.get("description") or d["description"]
                self.recount(it, d, db)
                self.put(it, d, db)                      # whatever eBay says next, the typing is safe
                if f.get("remember") == "on":
                    self.api.store.set("defaults", {k: d[k] for k in DEFAULT_KEYS}, db=db)
                    db.commit()
                if d["category_id"] and d["category_id"] != before:
                    self.after_category(it, d, self.account(db).marketplace_id or "EBAY_US", db)
                    self.recount(it, d, db)
                    self.put(it, d, db)
                    if do == "save":
                        return "ok", "Category set. Fill in the item specifics below.", None
                if do == "policies":
                    self.policies(self.account(db), db, fresh=True)
                    return "ok", "Business policies reloaded from eBay.", None
                if do == "hub":
                    return (*self.to_hub(it, d, db, again=f.get("again") == "1"), None)
                if do == "csv":
                    return "ok", "", self.csv([iid])
                if do in ("check", "publish"):
                    return (*self.publish(it, d, db, verify=do == "check"), None)
                return "ok", "Draft saved.", None
        except Problem as exc:
            db.rollback()
            return "err", str(exc), None
        except (EbayError, httpx.HTTPError) as exc:
            db.rollback()
            return "err", str(exc) or "Couldn't reach eBay. Try again in a moment.", None
        finally:
            db.close()

    def recount(self, it, d: dict, db) -> list[str]:
        """Refresh d["todo"] (how many things are missing) from cached category data."""
        aspects = conds = None
        if d["category_id"]:
            acct = sync.account(db)
            market = (acct.marketplace_id if acct else None) or "EBAY_US"
            aspects = (self.api.store.get(f"aspects:{market}:{d['category_id']}", db=db) or {}).get("v")
            conds = (self.api.store.get(f"conds:{market}:{d['category_id']}", db=db) or {}).get("v")
        p = D.problems(it, d, len(self.photos(it, db)), aspects, conds, self.api.get_setting("postal_code"))
        d["todo"] = len(p)
        return p

    def ensure_sku(self, it, db) -> None:
        if it.sku or not self.api.get_setting("make_sku"):
            return
        sku, n = f"FD-{it.id}", 1
        while db.query(Item.id).filter(Item.sku == sku).first():
            n += 1
            sku = f"FD-{it.id}-{n}"
        it.sku = sku
        self.api.timeline(it, f"SKU set to {sku} for eBay", db)
        db.commit()

    # ================================================================== Seller Hub drafts
    def hub_row(self, it, d: dict, acct, db) -> dict:
        if (acct.marketplace_id or "EBAY_US") != "EBAY_US" or ebay.env() == "sandbox":
            raise Problem("Seller Hub drafts work for ebay.com (US) production accounts only. You can still publish from FlipDesk.")
        if not d["category_id"]:
            raise Problem(f"Choose a category for “{it.title}” first — Seller Hub needs one.")
        if len(d["title"]) > D.MAX_TITLE:
            raise Problem(f"Shorten the title of “{it.title}” to {D.MAX_TITLE} characters first.")
        self.ensure_sku(it, db)
        cid = int(d["condition_id"] or 0)
        code = "".join(c for c in d["upc"] if c.isdigit())
        return {"sku": it.sku or "", "category_id": d["category_id"], "title": d["title"], "upc": code if len(code) == 12 else "",
                "price": f"{d['price']:.2f}" if d["price"] else "", "quantity": d["quantity"], "photos": self.hosted(it, acct, db),
                "condition": "NEW" if cid == 1000 else "USED" if 2750 <= cid < 7000 else "",       # all the template knows
                "description": D.to_html(d["description"], self.api.get_setting("footer") or "").replace("\r", " ").replace("\n", " ")}

    def csv(self, ids: list[int]) -> bytes:
        """The same draft file for uploading by hand (Seller Hub → Reports → Uploads)."""
        db = SessionLocal()
        try:
            acct, rows = self.account(db), []
            for iid in ids:
                it = db.get(Item, iid)
                d = self.get(it, db) if it else None
                if d:
                    rows.append(self.hub_row(it, d, acct, db))
            if not rows:
                raise Problem("Select at least one draft.")
            return E.hub_csv(rows)
        finally:
            db.close()

    def to_hub(self, it, d: dict, db, again: bool = False, wait: bool = True) -> tuple[str, str]:
        hub = d.get("hub") or {}
        if hub.get("status") in OPEN_HUB and not again:
            raise Problem("This draft was already sent to Seller Hub. Sending it again makes a second draft there.")
        if self.live(it):
            raise Problem("This item is already live on eBay.")
        acct = self.account(db)
        row = self.hub_row(it, d, acct, db)
        task, feed = E.hub_create_task(db, acct)
        d["queued"] = False
        d["hub"] = {"task": task, "feed": feed, "status": "unknown", "at": time.time(), "message": ""}
        self.put(it, d, db)                              # remembered before the file goes, so a crash can't send it twice
        try:
            E.hub_upload(db, acct, task, E.hub_csv([row]))
        except EbayError as exc:
            if exc.status and 400 <= exc.status < 500:   # a clear no: nothing was created
                d["hub"].update(status="error", message=str(exc)[:400])
                self.put(it, d, db)
                raise
            d["hub"]["message"] = str(exc)[:400]
            self.put(it, d, db)
            return "err", "eBay didn't confirm the upload. FlipDesk keeps checking; look in Seller Hub → Drafts before sending again."
        d["hub"]["status"] = "processing"
        self.put(it, d, db)
        for _ in range(4 if wait else 0):
            time.sleep(POLL_SECONDS)
            if self.check_hub(it, d, acct, db):
                break
        st = d["hub"]
        if st["status"] == "sent":
            return "ok", "Sent. The draft is in Seller Hub → Listings → Drafts."
        if st["status"] == "error":
            return "err", f"eBay didn't create the draft: {st['message']}\nYou can download the file below and upload it in Seller Hub instead."
        return "ok", "Uploaded. eBay is still processing it; this page shows when the draft is there."

    def check_hub(self, it, d: dict, acct, db) -> bool:
        """Ask eBay what became of an upload. True when there's a final answer."""
        h = d["hub"]
        t = E.hub_task(db, acct, h["task"])
        if t["done"]:
            h.update(status="sent" if t["ok"] else "error", message=t["message"])
            if t["ok"]:
                self.api.timeline(it, "Draft sent to Seller Hub", db)
        elif h["status"] == "unknown" and t["message"] == "CREATED" and time.time() - h["at"] > 600:
            h.update(status="error", message="The file never reached eBay. You can send it again.")
        elif time.time() - h["at"] > 86400:
            h.update(status="unknown", message="eBay gave no result within a day. Look in Seller Hub → Drafts.", stale=True)
        else:
            return False
        self.put(it, d, db)
        return True

    # ================================================================== publishing
    def publish(self, it, d: dict, db, verify: bool) -> tuple[str, str]:
        acct = self.account(db)
        if it.status in ("sold", "written_off"):
            raise Problem(f"This item is {it.status.replace('_', ' ')}.")
        if not d["category_id"]:
            raise Problem("Choose a category first.")
        self.category_info(acct.marketplace_id or "EBAY_US", d["category_id"], db)
        todo = self.recount(it, d, db)
        if todo:
            raise Problem("Before publishing:\n• " + "\n• ".join(todo))
        if not verify and (d.get("hub") or {}).get("status") in OPEN_HUB:
            sync.sync_listings(db, acct)                 # it may have been finished in Seller Hub meanwhile
            db.refresh(it)
        live = self.live(it)
        if live:
            raise Problem(f"This item is already live on eBay as #{live.ebay_item_id}.")
        photos = self.hosted(it, acct, db)
        if not verify:
            self.ensure_sku(it, db)
        if not d["uuid"]:
            d["uuid"] = uuidlib.uuid4().hex.upper()      # eBay refuses a second listing with the same one
            self.put(it, d, db)
        full = {**d, "sku": it.sku or "", "description_html": D.to_html(d["description"], self.api.get_setting("footer") or "")}
        xml = E.item_xml(acct, full, photos, uuidlib.uuid4().hex.upper() if verify else d["uuid"], self.api.get_setting("postal_code"))
        ebay.access_token(db, acct)                      # a sign-in problem shows here, before anything is sent
        try:
            res = E.add_item(db, acct, xml, verify)
        except EbayError as exc:
            if verify or (exc.status and exc.status < 500):
                raise
            raise Problem(f"{exc}. The listing may have gone through. Pressing Publish again is safe: eBay won't list it twice.") from None
        warn = ("\neBay notes: " + " ".join(res["warnings"])[:600]) if res["warnings"] else ""
        if verify:
            total = next((a for n, a in res["fees"] if n == "ListingFee"), 0.0)
            return "ok", (f"eBay accepts this listing. Upfront fees: {total:.2f} {E.country_currency(acct)[1]} "
                          f"(final value fees come when it sells). Nothing has been published yet.{warn}")
        if not res["item_id"]:
            raise Problem("eBay accepted the listing but returned no item number. Run a sync to pick it up.")
        self.record(it, d, res["item_id"], acct, photos, db)
        hub = (d.get("hub") or {}).get("status") in OPEN_HUB
        return "ok", (f"Published on eBay as #{res['item_id']}."
                      + (" Delete the copy in Seller Hub → Drafts so it isn't listed twice." if hub else "") + warn)

    def record(self, it, d: dict, ebay_id: str, acct, photos: list[str], db) -> None:
        """Link the new listing to the item right away, the same way the listings sync would."""
        lst = db.query(Listing).filter_by(ebay_item_id=ebay_id).first()
        if lst is None:
            lst = Listing(ebay_item_id=ebay_id)
            db.add(lst)
        lst.item = it
        lst.title, lst.sku, lst.price, lst.currency = d["title"], it.sku, d["price"], E.country_currency(acct)[1]
        lst.quantity, lst.quantity_sold = d["quantity"], lst.quantity_sold or 0
        lst.listing_type, lst.duration, lst.status = "FixedPriceItem", "GTC", "active"
        lst.start_time, lst.last_seen = lst.start_time or utcnow(), utcnow()
        lst.image_url = lst.image_url or (photos[0] if photos else None)
        lst.store_cat_id, lst.store_cat2_id = d["store_cat"] or None, d["store_cat2"] or None
        it.current_ebay_item_id = ebay_id
        it.original_price = it.original_price or d["price"]
        db.flush()
        sync.add_event(db, it, "listed", f"Published from FlipDesk at {d['price']:.2f}", ebay_id)
        sync.refresh_item_status(db, it)
        d["published"] = {"item_id": ebay_id, "at": utcnow().strftime("%Y-%m-%d %H:%M")}
        self.put(it, d, db)

    # ================================================================== background job
    def job(self, db) -> str:
        st, mode, now = self.api.store, self.api.get_setting("auto"), utcnow()
        msgs = []
        acct = sync.account(db)
        if acct:
            n = self.poll(acct, db)
            if n:
                msgs.append(f"{n} Seller Hub upload(s) finished")
        # Only items added while the setting is on: remember the last moment it was off.
        if mode == AUTO_OFF:
            st.set("auto_since", now.isoformat(), db=db)
            db.commit()
            return ", ".join(msgs) or "automatic drafts are off"
        since = parse_iso(st.get("auto_since", db=db))
        if since is None:
            since = now - timedelta(minutes=5)
            st.set("auto_since", since.isoformat(), db=db)
            db.commit()
        if not acct:
            return "eBay not connected"
        try:
            msgs += self.auto(acct, mode, since, db)
        except (EbayError, httpx.HTTPError) as exc:
            db.rollback()
            msgs.append(f"stopped: {str(exc) or 'could not reach eBay'}"[:300])
        return ", ".join(msgs) or "nothing to do"

    def poll(self, acct, db) -> int:
        n = 0
        for d, it in self.all(db):
            h = d.get("hub") or {}
            if h.get("status") not in ("processing", "unknown") or h.get("stale"):
                continue
            with lock(it.id):
                d = self.get(it, db)
                if not d or (d.get("hub") or {}).get("status") not in ("processing", "unknown"):
                    continue
                try:
                    if self.check_hub(it, d, acct, db):
                        n += 1
                        if d["hub"]["status"] == "error":
                            self.api.notify("eBay draft not created", f"{it.title}\n{d['hub']['message']}",
                                            link=self.api.url(f"items/{it.id}"), db=db)
                except (EbayError, httpx.HTTPError) as exc:
                    db.rollback()
                    self.api.log.warning("checking upload for item %s: %s", it.id, exc)
        return n

    def auto(self, acct, mode: str, since, db) -> list[str]:
        market = acct.marketplace_id or "EBAY_US"
        wait = max(int(self.api.get_setting("auto_wait") or 0), 0)
        have = {i.id for _, i in self.all(db)}
        made = []
        for it in db.query(Item).filter(Item.status == "unlisted", Item.created_at >= since,
                                        Item.created_at <= utcnow() - timedelta(minutes=wait)).order_by(Item.id).all():
            if len(made) >= 20:
                break
            if it.id in have or (self.api.get_setting("auto_photo") and not self.photos(it, db)):
                continue
            with lock(it.id):
                if self.get(it, db):
                    continue
                d = D.new_draft(it, db, self.api.store.get("defaults", db=db))
                best = E.suggest_categories(market, it.title)
                if best:
                    d["category_id"], d["category_name"] = best[0]["id"], best[0]["name"]
                    self.after_category(it, d, market, db)
                d["queued"] = mode == AUTO_HUB
                self.recount(it, d, db)
                self.put(it, d, db)
                made.append(it)
        sent, dry = 0, settings.get("AUTOMATION_DRY_RUN")
        waiting = [(d, it) for d, it in self.all(db) if d.get("queued") and not d.get("hub") and it.status == "unlisted"]
        if mode == AUTO_HUB and not dry:
            for _, it in waiting[:10]:
                with lock(it.id):
                    d = self.get(it, db)
                    if not d or not d["queued"] or d.get("hub"):
                        continue
                    try:
                        self.to_hub(it, d, db, wait=False)
                        sent += 1
                    except (Problem, EbayError, httpx.HTTPError) as exc:
                        db.rollback()
                        d = self.get(it, db)
                        d["tries"] += 1
                        if isinstance(exc, Problem) or d["tries"] >= 3:
                            d["queued"] = False
                            self.api.notify("eBay draft needs you", f"{it.title}\n{exc}", link=self.api.url(f"items/{it.id}"), db=db)
                        self.put(it, d, db)
                        if not isinstance(exc, Problem):
                            raise
        if made:
            self.api.notify(f"{len(made)} eBay draft{'s' if len(made) != 1 else ''} prepared",
                            "\n".join(i.title for i in made[:8]), link=self.api.url("drafts"), db=db)
        out = [f"{len(made)} draft(s) prepared"] if made else []
        if sent:
            out.append(f"{sent} sent to Seller Hub")
        if mode == AUTO_HUB and dry and waiting:
            out.append(f"{len(waiting)} not sent: Dry-run mode is on")
        return out
