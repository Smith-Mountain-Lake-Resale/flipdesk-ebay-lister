"""The eBay listing drafts plugin against a fake eBay: photos, drafts, Seller Hub upload, checking and
publishing, double-listing protection, and automatic drafts.

The plugin is installed into a temporary FlipDesk, so a FlipDesk source checkout (1.9.0+) and its
requirements are needed:

    FLIPDESK_SRC=/path/to/flipdesk python tests/test_ebay_lister.py
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import timedelta
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
FLIPDESK = Path(os.environ.get("FLIPDESK_SRC") or PLUGIN.parent / "flipdesk")
if not (FLIPDESK / "app" / "plugins.py").is_file():
    sys.exit("Set FLIPDESK_SRC to a FlipDesk source folder (1.9.0 or newer).")
_t = tempfile.mkdtemp()
os.environ["DATA_DIR"], os.environ["CONFIG_DIR"] = _t + "/data", _t + "/config"
shutil.copytree(PLUGIN, _t + "/config/plugins/ebay_lister",
                ignore=shutil.ignore_patterns("tests", "dist", ".git", "__pycache__"))
sys.path.insert(0, str(FLIPDESK))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

NS = "{urn:ebay:apis:eBLBaseComponents}"
JPG = b"\xff\xd8\xff\xe0" + b"0" * 200


def ok(msg):
    print("✓", msg)


class FakeEbay:
    def __init__(self):
        self.calls, self.photos, self.items, self.uuids = [], 0, [], {}
        self.feeds = ["FX_DRAFT", "FX_LISTING"]
        self.task = {"status": "COMPLETED", "uploadSummary": {"successCount": 1, "failureCount": 0}}
        self.result, self.csv, self.fail, self.active = b"", [], None, ""

    def n(self, what):
        return sum(1 for c in self.calls if what in c)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p, q = req.url.path, req.url.params
        name = req.headers.get("X-EBAY-API-CALL-NAME") or p
        self.calls.append(name)
        if self.fail and self.fail[0] in name:
            f = self.fail[1]
            if isinstance(f, Exception):
                raise f
            return f
        if p.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "app", "expires_in": 7200})
        if p.endswith("create_image_from_file"):
            assert req.url.host == "apim.ebay.com" and b'name="image"' in req.content
            self.photos += 1
            return httpx.Response(201, json={"imageUrl": f"https://i.ebayimg.com/{self.photos}.jpg", "expirationDate": "2099-01-01T00:00:00.000Z"})
        if p.endswith("get_default_category_tree_id"):
            return httpx.Response(200, json={"categoryTreeId": "0"})
        if p.endswith("get_category_suggestions"):
            return httpx.Response(200, json={"categorySuggestions": [{"category": {"categoryId": "177", "categoryName": "PC Laptops"},
                "categoryTreeNodeAncestors": [{"categoryName": "Laptops", "categoryTreeNodeLevel": 2}, {"categoryName": "Computers", "categoryTreeNodeLevel": 1}]}]})
        if p.endswith("get_item_aspects_for_category"):
            asp = lambda n, req_=False, vals=(), mode="FREE_TEXT", card="SINGLE": {  # noqa: E731
                "localizedAspectName": n, "aspectConstraint": {"aspectRequired": req_, "aspectMode": mode, "itemToAspectCardinality": card},
                "aspectValues": [{"localizedValue": v} for v in vals]}
            return httpx.Response(200, json={"aspects": [asp("Brand", True, ["Lenovo", "Dell"]), asp("RAM Size", False, ["8 GB", "16 GB"], "SELECTION_ONLY"),
                                                         asp("Screen Size", True, ["14 in"]), asp("Features", False, ["Backlit Keyboard"], card="MULTI")]})
        if p.endswith("get_item_condition_policies"):
            assert q["filter"] == "categoryIds:{177}"
            return httpx.Response(200, json={"itemConditionPolicies": [{"categoryId": "177", "itemConditionRequired": True, "itemConditions": [
                {"conditionId": "1000", "conditionDescription": "New"}, {"conditionId": "3000", "conditionDescription": "Used"},
                {"conditionId": "7000", "conditionDescription": "For parts or not working"}]}]})
        for part, key, pid in (("fulfillment", "fulfillmentPolicies", "fulfillmentPolicyId"), ("return", "returnPolicies", "returnPolicyId"),
                               ("payment", "paymentPolicies", "paymentPolicyId")):
            if p.endswith(f"/{part}_policy"):
                return httpx.Response(200, json={key: [{pid: part[0] + "1", "name": f"My {part}"}]})
        if p == "/sell/feed/v1/task":
            b = json.loads(req.content)
            assert b["schemaVersion"] == "1.0"
            if b["feedType"] not in self.feeds:
                return httpx.Response(400, json={"errors": [{"message": "Invalid feed type"}]})
            return httpx.Response(202, headers={"location": "https://api.ebay.com/sell/feed/v1/task/task-9"})
        if p.endswith("/upload_file"):
            body = req.content.decode("utf-8-sig", "replace").replace("\ufeff", "")
            self.csv.append(list(csv.reader(io.StringIO(body[body.index("#INFO"):]))))
            return httpx.Response(200, json={})
        if p.endswith("/download_result_file"):
            return httpx.Response(200, content=self.result)
        if p.startswith("/sell/feed/v1/task/"):
            return httpx.Response(200, json=self.task)
        if name in ("AddFixedPriceItem", "VerifyAddFixedPriceItem"):
            el = ET.fromstring(req.content).find(NS + "Item")
            u = el.findtext(NS + "UUID")
            assert re.fullmatch("[0-9A-F]{32}", u)
            if name[0] == "A":
                if u in self.uuids:
                    return self.xml(name, f"<Ack>Failure</Ack><Errors><SeverityCode>Error</SeverityCode><ErrorCode>488</ErrorCode>"
                                          f"<LongMessage>The specified UUID has already been used; ListedByRequestAppId=1, item ID={self.uuids[u]}.</LongMessage></Errors>")
                self.uuids[u] = str(110000000000 + len(self.uuids))
            self.items.append((name, el))
            return self.xml(name, f"<Ack>Success</Ack><ItemID>{self.uuids.get(u, 0)}</ItemID><Fees><Fee><Name>ListingFee</Name><Fee currencyID='USD'>0.35</Fee></Fee></Fees>")
        if name == "GetMyeBaySelling":
            return self.xml(name, f"<Ack>Success</Ack><ActiveList><ItemArray>{self.active}</ItemArray><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult></ActiveList>")
        raise AssertionError(f"unexpected call {req.method} {req.url}")

    @staticmethod
    def xml(call, inner):
        return httpx.Response(200, text=f'<{call}Response xmlns="urn:ebay:apis:eBLBaseComponents">{inner}</{call}Response>')


def main():
    from app import config, settings
    from app.db import SessionLocal
    from app.models import EbayAccount, Item, ItemEvent, Listing, Notification
    from app.plugins import host
    from app.services import ebay, scheduler
    from app.util import encrypt, utcnow
    fake = FakeEbay()
    ebay._client = lambda: httpx.Client(transport=httpx.MockTransport(fake))
    up = config.DATA_DIR / "uploads"

    def put(**kw):
        with SessionLocal() as db:
            for k, v in kw.items():
                settings.set_one(db, k, v)

    def new(c, t, title, **kw):
        c.post("/inventory/new", data={"_csrf": t, "title": title, "quantity": "1", **kw})
        with SessionLocal() as db:
            return db.query(Item).order_by(Item.id.desc()).first().id

    def draft(iid):
        with SessionLocal() as db:
            it = db.get(Item, iid)
            return host.plugins["ebay_lister"].api.store.get(f"draft:{it.uuid}", db=db)

    with TestClient(app) as c:
        tok = lambda u: re.search(r'name="_csrf" value="([^"]+)"', c.get(u).text).group(1)  # noqa: E731
        c.post("/setup", data={"username": "admin", "password": "password123", "password2": "password123", "_csrf": tok("/setup")})
        t = tok("/settings/plugins")
        for p in ("computers", "ebay_lister"):
            r = c.post(f"/settings/plugins/{p}/enable", data={"_csrf": t})
            assert host.active(p), host.plugins[p].error
        assert host.plugins["ebay_lister"].source == "installed"
        mod, E = sys.modules["flipdesk_plugins.ebay_lister.plugin"] if "flipdesk_plugins.ebay_lister.plugin" in sys.modules else sys.modules["flipdesk_plugins.ebay_lister"], sys.modules["flipdesk_plugins.ebay_lister.ebayapi"]
        E._transport, mod.POLL_SECONDS = httpx.MockTransport(fake), 0
        E.time = type("T", (), {"sleep": staticmethod(lambda s: None), "time": staticmethod(mod.time.time)})
        base = "/plugins/ebay_lister"

        iid = new(c, t, "Lenovo ThinkPad T480", brand="Lenovo", condition="Used - good", cf__computers__ram_gb="16",
                  cf__computers__screen_in="14", cf__computers__serial="SECRET1")
        url = f"{base}/items/{iid}"
        assert "Connect your eBay account first" in c.get(url).text and "Photos &amp; eBay listing" in c.get(f"/inventory/{iid}").text
        assert c.get(f"{base}/drafts").status_code == 200
        with SessionLocal() as db:
            db.add(EbayAccount(marketplace_id="EBAY_US", access_token=encrypt("user"), access_expires=utcnow() + timedelta(days=2)))
            db.commit()
        put(EBAY_CLIENT_ID="id", EBAY_CLIENT_SECRET="sec", EBAY_RUNAME="ru")
        ok("turns on; explains itself when eBay isn't connected")

        # ------------------------------------------------------------------ photos
        def photo(do="add", name="a.jpg", data=JPG, **kw):
            return c.post(f"{url}/photos", data={"_csrf": t, "do": do, **kw}, files={"photo": (name, data)} if do == "add" else None)
        for i in range(3):
            ps = photo().json()["photos"]
        assert len(ps) == 3 and c.get(ps[0]["url"]).status_code == 200
        with SessionLocal() as db:
            assert ps[0]["id"] in db.get(Item, iid).photo
        ids = [p["id"] for p in ps]
        assert [p["id"] for p in photo("order", id=",".join([ids[2], ids[0], ids[1]])).json()["photos"]] == [ids[2], ids[0], ids[1]]
        with SessionLocal() as db:
            assert ids[2] in db.get(Item, iid).photo
        assert len(photo("delete", id=ids[2]).json()["photos"]) == 2 and not list(up.glob(f"items/{ids[2]}*"))
        assert photo(name="x.exe").status_code == 400 and photo(data=b"0" * (12 * 1024 * 1024 + 1)).status_code == 400
        assert c.post(f"{url}/photos", data={"do": "delete", "id": ids[0]}).status_code == 400           # no CSRF token
        c.post(f"/inventory/{iid}/edit", data={"_csrf": t, "title": "Lenovo ThinkPad T480", "quantity": "1", "brand": "Lenovo", "condition": "Used - good",
               "cf__computers__ram_gb": "16", "cf__computers__screen_in": "14", "cf__computers__serial": "SECRET1"}, files={"photo": ("n.png", JPG)})
        with SessionLocal() as db:
            assert photo("order", id="").json()["photos"][0]["id"] in db.get(Item, iid).photo
        for i in range(21):
            photo()
        assert "24 photos" in photo().json()["error"]
        ps = photo("order", id="").json()["photos"]
        for p in ps[2:]:
            photo("delete", id=p["id"])
        ok("photos: add, order, delete, limits; the first is the item's main photo, and one from the item form goes first")

        # ------------------------------------------------------------------ the draft
        assert draft(iid) is None and "ThinkPad T480" in c.get(url).text and draft(iid) is None
        assert c.get(f"{base}/api/categories?q=laptop").json()["categories"] == [{"id": "177", "name": "Computers › Laptops › PC Laptops"}]
        form = {"_csrf": t, "title": "Lenovo ThinkPad T480 & dock", "description": "Great <laptop>\n\n- 16 GB\n- 14 in", "quantity": "1",
                "category_id": "177", "category_for": "177", "category_name": "Computers › PC Laptops"}
        c.post(url, data={**form, "do": "save"})
        d = draft(iid)
        assert d["condition_id"] == "3000" and d["aspects"] == {"Brand": ["Lenovo"], "RAM Size": ["16 GB"], "Screen Size": ["14 in"]}, d
        page = c.get(url).text
        assert "Set a price" in page and "ZIP" in page and "SECRET1" not in page and 'value="f1" selected' in page
        full = {**form, "condition_id": "3000", "condition_note": "Small scratch", "price": "249.99", "best_offer": "on", "offer_accept": "240",
                "offer_decline": "200", "asp_n_0": "Brand", "asp_v_0": "Lenovo", "asp_n_1": "Screen Size", "asp_v_1": "14 in",
                "asp_n_2": "Features", "asp_m_2": "1", "asp_v_2": "Backlit Keyboard; Webcam", "other": "Color: Black", "policy_shipping": "f1",
                "policy_returns": "r1", "policy_payment": "p1", "weight_major": "4", "weight_minor": "7.5", "length": "15", "width": "12", "height": "4.2",
                "remember": "on"}
        r = c.post(url, data={**full, "do": "publish"})
        assert "ZIP" in r.text and not fake.items
        put(PLUGIN_EBAY_LISTER_POSTAL_CODE="24101", PLUGIN_EBAY_LISTER_FOOTER="Ships fast")
        d = draft(iid)
        assert d["aspects"] == {"Brand": ["Lenovo"], "Screen Size": ["14 in"], "Features": ["Backlit Keyboard", "Webcam"], "Color": ["Black"]}
        assert "Color: Black" in c.get(url).text
        ok("draft: category fills specifics and condition, the serial stays private, publishing waits until all is there")

        # ------------------------------------------------------------------ Seller Hub
        r = c.post(url, data={**full, "do": "hub"})
        assert "Sent. The draft is in Seller Hub" in r.text, re.findall(r'class="flash[^>]*>([^<]+)', r.text)
        rows = fake.csv[-1]
        head = next(i for i, x in enumerate(rows) if x[0].startswith("Action("))
        row = dict(zip(rows[head], rows[head + 1]))
        assert head == 4 and rows[0][1] == "Version=0.0.2"
        assert row["Custom label (SKU)"] == f"FD-{iid}" and row["Category ID"] == "177" and row["Price"] == "249.99" and row["Condition ID"] == "USED"
        assert row["Item photo URL"].count("|") == 1 and row["Description"] == "<p>Great &lt;laptop&gt;</p><ul><li>16 GB</li><li>14 in</li></ul><p>Ships fast</p>"
        n = len(fake.csv)
        assert "already sent" in c.post(url, data={**full, "do": "hub"}).text and len(fake.csv) == n
        fake.feeds = ["FX_LISTING"]
        fake.task = {"status": "COMPLETED_WITH_ERROR", "uploadSummary": {"successCount": 0, "failureCount": 1}}
        fake.result = gzip.compress(b"Line,ErrorCode,ErrorMessage\n1,BAF.Error.5,Bad category\n")
        r = c.post(url, data={**full, "do": "hub", "again": "1"})
        assert "Bad category" in r.text and "Download file" in r.text and draft(iid)["hub"]["feed"] == "FX_LISTING"
        assert b"#INFO" in c.post(url, data={**full, "do": "csv"}).content[:20]
        assert c.post(f"{base}/drafts/csv", data={"_csrf": t, "id": str(iid)}).headers["content-type"].startswith("text/csv")
        assert fake.photos == 2, fake.photos
        ok("Seller Hub: eBay's own template, sent once, feed type fallback, error shown, file download; photos hosted only once")

        # ------------------------------------------------------------------ check and publish
        r = c.post(url, data={**full, "do": "check"})
        assert "eBay accepts this listing" in r.text and "0.35 USD" in r.text and fake.items[-1][0].startswith("Verify")
        fake.fail = ("AddFixedPriceItem", httpx.ReadTimeout("slow"))
        assert "Pressing Publish again is safe" in c.post(url, data={**full, "do": "publish"}).text
        fake.fail = None
        fake.uuids[draft(iid)["uuid"]] = "110000000777"           # …and it had gone through
        r = c.post(url, data={**full, "do": "publish"})
        assert "Published on eBay as #110000000777" in r.text and not [i for i in fake.items if i[0] == "AddFixedPriceItem"]
        with SessionLocal() as db:
            it, lst = db.get(Item, iid), db.query(Listing).one()
            assert it.status == "listed" and it.current_ebay_item_id == lst.ebay_item_id and lst.item_id == iid and lst.price == 249.99
            assert db.query(ItemEvent).filter_by(item_id=iid, kind="listed").count() == 1
        assert "already published" in c.post(url, data={**full, "do": "publish"}).text
        el = fake.items[-1][1]
        g = lambda p: el.findtext("/".join(NS + x for x in p.split("/")))  # noqa: E731
        assert g("Title") == "Lenovo ThinkPad T480 & dock" and g("StartPrice") == "249.99" and g("PostalCode") == "24101" and g("ConditionDescription") == "Small scratch"
        assert g("SellerProfiles/SellerShippingProfile/ShippingProfileID") == "f1" and g("ListingDetails/MinimumBestOfferPrice") == "200.00"
        assert g("ShippingPackageDetails/WeightMinor") == "8" and g("ShippingPackageDetails/PackageDepth") == "5"
        assert len(el.findall(f"{NS}PictureDetails/{NS}PictureURL")) == 2 and len(el.findall(f"{NS}ItemSpecifics/{NS}NameValueList")) == 4
        ok("check and publish: right data, a lost answer can't list twice, the listing is linked to the item at once")

        # finished in Seller Hub meanwhile → publishing here notices
        fake.task, fake.feeds = {"status": "COMPLETED", "uploadSummary": {"successCount": 1}}, ["FX_DRAFT"]
        two = new(c, t, "Second laptop")
        u2 = f"{base}/items/{two}"
        c.post(f"{u2}/photos", data={"_csrf": t, "do": "add"}, files={"photo": ("a.jpg", JPG)})
        c.post(u2, data={**full, "do": "hub"})
        fake.active = (f"<Item><ItemID>110000000888</ItemID><Title>x</Title><SKU>FD-{two}</SKU><Quantity>1</Quantity></Item>"
                       "<Item><ItemID>110000000777</ItemID><Title>y</Title><Quantity>1</Quantity></Item>")
        n = len(fake.uuids)
        assert "already live on eBay as #110000000888" in c.post(u2, data={**full, "do": "publish"}).text and len(fake.uuids) == n
        ok("a draft finished in Seller Hub isn't listed a second time from FlipDesk")

        # ------------------------------------------------------------------ automatic drafts
        def age(minutes, *ids):
            with SessionLocal() as db:
                for i in ids:
                    db.get(Item, i).created_at = utcnow() - timedelta(minutes=minutes)
                db.commit()
        run = lambda: scheduler.run_job("plugin:ebay_lister:drafts")  # noqa: E731
        old = new(c, t, "Was here before")
        assert "off" in run()
        put(PLUGIN_EBAY_LISTER_AUTO=mod.AUTO_HUB, PLUGIN_EBAY_LISTER_AUTO_WAIT="0")
        c.post(f"{base}/items/{old}/photos", data={"_csrf": t, "do": "add"}, files={"photo": ("a.jpg", JPG)})
        bare, pic = new(c, t, "No photo yet"), new(c, t, "Dell laptop")
        c.post(f"{base}/items/{pic}/photos", data={"_csrf": t, "do": "add"}, files={"photo": ("a.jpg", JPG)})
        n = len(fake.csv)
        out = run()
        assert "1 draft(s) prepared" in out and "Dry-run" in out and len(fake.csv) == n, out
        assert not draft(old) and not draft(bare) and draft(pic)["category_id"] == "177" and draft(pic)["policy_shipping"] == "f1"
        put(AUTOMATION_DRY_RUN="false")
        fake.fail = ("upload_file", httpx.ReadTimeout("slow"))
        run()
        fake.fail = None
        assert draft(pic)["hub"]["status"] == "unknown"
        assert "1 Seller Hub upload(s) finished" in run() and draft(pic)["hub"]["status"] == "sent"
        run()
        assert len(fake.csv) == n                                   # the unclear upload was followed up, not repeated
        third = new(c, t, "HP laptop")
        c.post(f"{base}/items/{third}/photos", data={"_csrf": t, "do": "add"}, files={"photo": ("a.jpg", JPG)})
        assert "1 sent to Seller Hub" in run() and len(fake.csv) == n + 1
        with SessionLocal() as db:
            assert db.query(Notification).filter(Notification.title.like("%eBay draft%prepared")).count() == 2
        assert fake.n("AddFixedPriceItem") == sum(1 for x in fake.calls if "AddFixedPriceItem" in x) and len(fake.uuids) == 1
        ok("automatic: only new items with a photo, respects dry run, never repeats an unclear upload, never publishes")

        assert "eBay drafts" in c.get("/").text and "Dell laptop" in c.get(f"{base}/drafts").text
        with SessionLocal() as db:
            f = up / db.get(Item, third).photo
        assert f.is_file()
        c.post(f"/inventory/{third}/delete", data={"_csrf": t})
        with SessionLocal() as db:
            from app.models import PluginData
            assert not f.is_file() and not db.query(PluginData).filter(PluginData.value.like(f'%"item_id": {third},%')).count()
        c.post(f"{base}/items/{pic}", data={"_csrf": t, "do": "delete"})
        assert draft(pic) is None and host.errors.get("ebay_lister") is None, host.errors
        ok("dashboard and drafts pages; deleting an item removes its draft and photos")

        # helpers
        D = sys.modules["flipdesk_plugins.ebay_lister.draft"]
        allc = ["1000", "1500", "2750", "3000", "4000", "5000", "6000", "7000"]
        for words, want in (("New with tags", "1000"), ("New without tags", "1500"), ("Used", "3000"), ("Very good", "4000"),
                            ("For parts or not working", "7000"), ("mystery", ""), (None, "")):
            assert D.guess_condition(words, allc) == want, words
        assert D.guess_condition("Very good", ["1000", "3000"]) == "3000" and D.guess_condition("Open box", ["1000", "3000"]) == ""
        assert D.to_html("<b>x</b><script>y()</script>") == "<b>x</b>"
        ok("condition wording and description clean-up")
    print("EBAY LISTER ALL GOOD")


if __name__ == "__main__":
    main()
