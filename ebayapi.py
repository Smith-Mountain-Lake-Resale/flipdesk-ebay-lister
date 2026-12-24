"""eBay calls the plugin needs on top of FlipDesk's own client (app/services/ebay.py).

* Media API      — photo hosting (replaces the Trading API's retired UploadSiteHostedPictures)
* Feed API       — Seller Hub drafts, by uploading eBay's own "Create new drafts" CSV
* Taxonomy API   — category suggestions and item specifics
* Metadata API   — the conditions a category accepts
* Account API    — business policies
* Trading API    — VerifyAddFixedPriceItem / AddFixedPriceItem

The Trading listing calls are retired by eBay on 2027-06-30 in favour of the GraphQL Listing API, which
needs an OAuth scope (sell.listing) FlipDesk doesn't request yet. Only `add_item()` below has to change.
"""
from __future__ import annotations

import csv
import io
import json
import mimetypes
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib

import httpx

from app.services import ebay
from app.services.ebay import NS, EbayError, text, xml_escape

_transport = None          # tests swap in an httpx.MockTransport

COUNTRY = {"EBAY_US": ("US", "USD"), "EBAY_CA": ("CA", "CAD"), "EBAY_GB": ("GB", "GBP"), "EBAY_AU": ("AU", "AUD"),
           "EBAY_AT": ("AT", "EUR"), "EBAY_BE": ("BE", "EUR"), "EBAY_FR": ("FR", "EUR"), "EBAY_DE": ("DE", "EUR"),
           "EBAY_IT": ("IT", "EUR"), "EBAY_NL": ("NL", "EUR"), "EBAY_ES": ("ES", "EUR"), "EBAY_IE": ("IE", "EUR")}


def country_currency(acct) -> tuple[str, str]:
    return COUNTRY.get(acct.marketplace_id or "EBAY_US", ("US", "USD"))


def _error(r: httpx.Response, what: str) -> EbayError:
    msg = ""
    try:
        errs = r.json().get("errors") or []
        msg = "; ".join(e.get("longMessage") or e.get("message") or "" for e in errs if isinstance(e, dict))
    except (ValueError, AttributeError):
        pass
    return EbayError(f"{what}: {msg or r.text[:300] or 'no details'} (HTTP {r.status_code})", r.status_code, r.text)


def call(token: str, method: str, url: str, what: str, *, market: str | None = None, timeout: float = 60, **kw) -> httpx.Response:
    """One eBay REST request. GETs are retried when eBay is busy; anything else only on 429 (never processed)."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if market:
        headers["X-EBAY-C-MARKETPLACE-ID"] = market
    headers.update(kw.pop("headers", {}))
    r = None
    for attempt in range(3):
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=15), transport=_transport) as c:
                r = c.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as exc:
            if method == "GET" and attempt < 2:
                time.sleep(1 + attempt)
                continue
            raise EbayError(f"{what}: couldn't reach eBay ({exc.__class__.__name__})") from None
        if r.status_code == 429 or (method == "GET" and r.status_code >= 500):
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
        break
    if r.status_code >= 300:
        raise _error(r, what)
    return r


# ====================================================================== photos
def media_host() -> str:
    return "https://apim.sandbox.ebay.com" if ebay.env() == "sandbox" else "https://apim.ebay.com"


def upload_photo(db, acct, name: str, data: bytes) -> tuple[str, str]:
    """Host one picture with eBay. Returns (url, expiry ISO). eBay drops pictures no listing uses after a while."""
    tok = ebay.access_token(db, acct)
    mime = mimetypes.guess_type(name)[0] or "image/jpeg"
    r = call(tok, "POST", f"{media_host()}/commerce/media/v1_beta/image/create_image_from_file", "Photo upload",
             timeout=120, files={"image": (name, data, mime)})
    d = r.json() if r.content else {}
    if not d.get("imageUrl") and r.headers.get("location"):
        image_id = r.headers["location"].rstrip("/").rsplit("/", 1)[-1]
        d = call(tok, "GET", f"{media_host()}/commerce/media/v1_beta/image/{image_id}", "Photo upload").json()
    if not d.get("imageUrl"):
        raise EbayError("Photo upload: eBay accepted the photo but returned no address for it")
    return d["imageUrl"], d.get("expirationDate") or ""


# ====================================================================== categories, conditions, policies
def _tree(market: str) -> str:
    r = call(ebay.app_token(), "GET", ebay.hosts()["api"] + "/commerce/taxonomy/v1/get_default_category_tree_id",
             "eBay categories", params={"marketplace_id": market})
    return str(r.json()["categoryTreeId"])


def suggest_categories(market: str, q: str) -> list[dict]:
    """[{id, name}] best match first; name is the full path."""
    r = call(ebay.app_token(), "GET",
             f"{ebay.hosts()['api']}/commerce/taxonomy/v1/category_tree/{_tree(market)}/get_category_suggestions",
             "eBay categories", params={"q": q[:350]})
    out = []
    for s in (r.json() if r.content else {}).get("categorySuggestions") or []:
        cat = s.get("category") or {}
        up = sorted(s.get("categoryTreeNodeAncestors") or [], key=lambda a: a.get("categoryTreeNodeLevel") or 0)
        path = [a.get("categoryName") for a in up] + [cat.get("categoryName")]
        if cat.get("categoryId"):
            out.append({"id": str(cat["categoryId"]), "name": " › ".join(p for p in path if p)})
    return out


def category_aspects(market: str, category_id: str) -> list[dict]:
    r = call(ebay.app_token(), "GET",
             f"{ebay.hosts()['api']}/commerce/taxonomy/v1/category_tree/{_tree(market)}/get_item_aspects_for_category",
             "Item specifics", params={"category_id": category_id})
    out = []
    for a in (r.json() if r.content else {}).get("aspects") or []:
        c = a.get("aspectConstraint") or {}
        out.append({"name": a.get("localizedAspectName"), "required": bool(c.get("aspectRequired")),
                    "recommended": c.get("aspectUsage") == "RECOMMENDED",
                    "select": c.get("aspectMode") == "SELECTION_ONLY",
                    "multi": c.get("itemToAspectCardinality") == "MULTI",
                    "values": [v.get("localizedValue") for v in (a.get("aspectValues") or [])[:400] if v.get("localizedValue")],
                    "truncated": len(a.get("aspectValues") or []) > 400})
    return [a for a in out if a["name"]]


def category_conditions(market: str, category_id: str) -> dict:
    """{"required": bool, "conditions": [{id, name, descriptors: [{id, name, required, multi, values: [{id, name}]}]}]}"""
    r = call(ebay.app_token(), "GET",
             f"{ebay.hosts()['api']}/sell/metadata/v1/marketplace/{market}/get_item_condition_policies",
             "Item conditions", params={"filter": f"categoryIds:{{{category_id}}}"})
    pols = (r.json() if r.content else {}).get("itemConditionPolicies") or []
    pol = next((p for p in pols if str(p.get("categoryId")) == str(category_id)), None)
    if not pol:
        return {"required": False, "conditions": []}
    conds = []
    for c in pol.get("itemConditions") or []:
        desc = []
        for d in c.get("conditionDescriptors") or []:
            k = d.get("conditionDescriptorConstraint") or {}
            desc.append({"id": str(d.get("conditionDescriptorId")), "name": d.get("conditionDescriptorName") or "",
                         "required": k.get("usage") == "REQUIRED", "multi": k.get("cardinality") == "MULTI",
                         "values": [{"id": str(v.get("conditionDescriptorValueId")), "name": v.get("conditionDescriptorValueName") or ""}
                                    for v in d.get("conditionDescriptorValues") or []]})
        conds.append({"id": str(c.get("conditionId")), "name": c.get("conditionDescription") or str(c.get("conditionId")),
                      "descriptors": desc})
    return {"required": bool(pol.get("itemConditionRequired")), "conditions": conds}


def business_policies(db, acct) -> dict:
    """{"shipping": [{id, name}], "returns": […], "payment": […]}"""
    tok = ebay.access_token(db, acct)
    market = acct.marketplace_id or "EBAY_US"
    out = {}
    for ours, path, key, pid in (("shipping", "fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId"),
                                 ("returns", "return_policy", "returnPolicies", "returnPolicyId"),
                                 ("payment", "payment_policy", "paymentPolicies", "paymentPolicyId")):
        r = call(tok, "GET", f"{ebay.hosts()['api']}/sell/account/v1/{path}", "Business policies",
                 params={"marketplace_id": market})
        out[ours] = [{"id": str(p[pid]), "name": p.get("name") or str(p[pid])}
                     for p in (r.json() if r.content else {}).get(key) or [] if p.get(pid)]
    return out


# ====================================================================== Seller Hub drafts
# eBay's "Create new drafts" template (US, version 0.0.2). eBay rejects the Draft action when these lines or
# the long Action header are missing, so they are reproduced as eBay ships them.
HUB_INFO = [
    ["#INFO", "Version=0.0.2", "Template= eBay-draft-listings-template_US"],
    ["#INFO Action and Category ID are required fields. 1) Set Action to Draft 2) Please find the category ID for "
     "your listings here: https://pages.ebay.com/sellerinformation/news/categorychanges.html"],
    ["#INFO After you've successfully uploaded your draft from the Seller Hub Reports tab, complete your drafts to "
     "active listings here: https://www.ebay.com/sh/lst/drafts"],
    ["#INFO"],
]
HUB_HEADER = ["Action(SiteID=US|Country=US|Currency=USD|Version=1193|CC=UTF-8)", "Custom label (SKU)", "Category ID",
              "Title", "UPC", "Price", "Quantity", "Item photo URL", "Condition ID", "Description", "Format"]
# eBay's documentation names FX_LISTING for drafts, but in production it answers "Unable to find Task Action Id for
# task Draft"; sellers report FX_DRAFT works. Try that first and fall back if eBay doesn't know it.
HUB_FEEDS = ("FX_DRAFT", "FX_LISTING")
HUB_DONE = ("COMPLETED", "COMPLETED_WITH_ERROR", "PARTIALLY_PROCESSED", "ABORTED", "CANCELLED")


def hub_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    pad = len(HUB_HEADER)
    for line in HUB_INFO:
        w.writerow(line + [""] * (pad - len(line)))
    w.writerow(HUB_HEADER)
    for r in rows:
        w.writerow(["Draft", r["sku"], r["category_id"], r["title"], r["upc"], r["price"], r["quantity"],
                    "|".join(r["photos"]), r["condition"], r["description"], "FixedPrice"])
    return buf.getvalue().encode("utf-8-sig")


def hub_create_task(db, acct) -> tuple[str, str]:
    """Open an upload task. Nothing exists in Seller Hub until a file is sent to it. Returns (task id, feed type)."""
    tok = ebay.access_token(db, acct)
    last = None
    for feed in HUB_FEEDS:
        try:
            r = call(tok, "POST", ebay.hosts()["api"] + "/sell/feed/v1/task", "Seller Hub drafts",
                     market=acct.marketplace_id or "EBAY_US", json={"feedType": feed, "schemaVersion": "1.0"})
        except EbayError as exc:
            if exc.status == 400:
                last = exc
                continue
            raise
        loc = r.headers.get("location") or ""
        tid = loc.rstrip("/").rsplit("/", 1)[-1]
        if not tid or tid == "task":
            raise EbayError("Seller Hub drafts: eBay returned no task number")
        return tid, feed
    raise last


def hub_upload(db, acct, task_id: str, data: bytes) -> None:
    name = f"flipdesk-draft-{re.sub(r'[^0-9A-Za-z-]', '', task_id)[-12:]}.csv"
    call(ebay.access_token(db, acct), "POST", f"{ebay.hosts()['api']}/sell/feed/v1/task/{task_id}/upload_file",
         "Seller Hub drafts", market=acct.marketplace_id or "EBAY_US", data={"fileName": name},
         files={"file": (name, data, "text/csv")})


def hub_task(db, acct, task_id: str) -> dict:
    """{"done": bool, "ok": bool, "message": str}"""
    tok = ebay.access_token(db, acct)
    base = f"{ebay.hosts()['api']}/sell/feed/v1/task/{task_id}"
    t = call(tok, "GET", base, "Seller Hub drafts").json()
    status = t.get("status") or ""
    if status not in HUB_DONE:
        return {"done": False, "ok": False, "message": status}
    s = t.get("uploadSummary") or {}
    if (s.get("successCount") or 0) > 0:
        return {"done": True, "ok": True, "message": ""}
    if status == "COMPLETED" and not s.get("failureCount"):
        return {"done": True, "ok": True, "message": "eBay processed the file but gave no count."}
    try:
        msg = hub_result_error(call(tok, "GET", base + "/download_result_file", "Seller Hub drafts").content)
    except EbayError as exc:
        msg = str(exc)
    return {"done": True, "ok": False, "message": msg or f"eBay reported {status} without details"}


def hub_result_error(raw: bytes) -> str:
    """The error text from a result file (plain, gzipped or zipped CSV). Reads at most 2 MB."""
    cap = 2_000_000
    try:
        if raw[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as f:
                raw = f.read(cap)
        elif raw[:2] == b"\x1f\x8b":
            raw = zlib.decompressobj(31).decompress(raw, cap)
    except (zipfile.BadZipFile, IndexError, zlib.error, NotImplementedError, RuntimeError):
        return ""
    rows = [r for r in csv.reader(io.StringIO(raw[:cap].decode("utf-8-sig", "replace"))) if any(c.strip() for c in r)]
    head = next((i for i, r in enumerate(rows) if any("error" in c.lower() for c in r) and not r[0].startswith("#")), None)
    if head is not None and head + 1 < len(rows):
        cols = [i for i, c in enumerate(rows[head]) if "error" in c.lower()]
        for r in rows[head + 1:]:
            got = [r[i].strip() for i in cols if i < len(r) and r[i].strip()]
            if got:
                return " — ".join(got)[:400]
    return " ".join(c.strip() for c in rows[-1] if c.strip())[:400] if rows else ""


# ====================================================================== publishing
def item_xml(acct, d: dict, photos: list[str], uuid: str, postal: str) -> str:
    """The Trading API <Item> for a finished draft."""
    e = lambda v: xml_escape(str(v))  # noqa: E731
    country, currency = country_currency(acct)
    x = [f"<Title>{e(d['title'])}</Title>", f"<Description>{e(d['description_html'])}</Description>",
         f"<PrimaryCategory><CategoryID>{e(d['category_id'])}</CategoryID></PrimaryCategory>",
         f'<StartPrice currencyID="{currency}">{float(d["price"]):.2f}</StartPrice>',
         "<CategoryMappingAllowed>true</CategoryMappingAllowed>",
         f"<Country>{country}</Country><Currency>{currency}</Currency>",
         "<ListingDuration>GTC</ListingDuration><ListingType>FixedPriceItem</ListingType>",
         f"<PostalCode>{e(postal)}</PostalCode><Quantity>{int(d['quantity'])}</Quantity>", f"<UUID>{uuid}</UUID>"]
    if d.get("sku"):
        x.append(f"<SKU>{e(d['sku'])}</SKU>")
    if d.get("condition_id"):
        x.append(f"<ConditionID>{e(d['condition_id'])}</ConditionID>")
        desc = [(k, v) for k, v in (d.get("condition_descriptors") or {}).items() if v.get("values") or v.get("text")]
        if desc:
            x.append("<ConditionDescriptors>")
            for k, v in desc:
                vals = "".join(f"<Value>{e(i)}</Value>" for i in v.get("values") or [])
                extra = f"<AdditionalInfo>{e(v['text'][:30])}</AdditionalInfo>" if v.get("text") else ""
                x.append(f"<ConditionDescriptor><Name>{e(k)}</Name>{vals}{extra}</ConditionDescriptor>")
            x.append("</ConditionDescriptors>")
        elif d.get("condition_note") and int(d["condition_id"]) > 1499:    # eBay ignores a note on new items
            x.append(f"<ConditionDescription>{e(d['condition_note'][:1000])}</ConditionDescription>")
    x.append("<PictureDetails>" + "".join(f"<PictureURL>{e(u)}</PictureURL>" for u in photos) + "</PictureDetails>")
    asp = {k: v for k, v in (d.get("aspects") or {}).items() if v}
    if asp:
        x.append("<ItemSpecifics>" + "".join(
            f"<NameValueList><Name>{e(k)}</Name>" + "".join(f"<Value>{e(v)}</Value>" for v in vals) + "</NameValueList>"
            for k, vals in asp.items()) + "</ItemSpecifics>")
    code = (d.get("upc") or "").strip()
    if code:
        n = re.sub(r"[\s-]", "", code)
        tag = "ISBN" if len(n) == 10 or (len(n) == 13 and n[:3] in ("978", "979")) else "EAN" if len(n) in (8, 13) and n.isdigit() else "UPC"
        x.append(f"<ProductListingDetails><{tag}>{e(n if any(c.isdigit() for c in n) else code)}</{tag}></ProductListingDetails>")
    x.append(f"<SellerProfiles><SellerPaymentProfile><PaymentProfileID>{e(d['policy_payment'])}</PaymentProfileID></SellerPaymentProfile>"
             f"<SellerReturnProfile><ReturnProfileID>{e(d['policy_returns'])}</ReturnProfileID></SellerReturnProfile>"
             f"<SellerShippingProfile><ShippingProfileID>{e(d['policy_shipping'])}</ShippingProfileID></SellerShippingProfile></SellerProfiles>")
    if d.get("best_offer"):
        x.append("<BestOfferDetails><BestOfferEnabled>true</BestOfferEnabled></BestOfferDetails>")
        lims = ""
        if d.get("offer_accept"):
            lims += f'<BestOfferAutoAcceptPrice currencyID="{currency}">{float(d["offer_accept"]):.2f}</BestOfferAutoAcceptPrice>'
        if d.get("offer_decline"):
            lims += f'<MinimumBestOfferPrice currencyID="{currency}">{float(d["offer_decline"]):.2f}</MinimumBestOfferPrice>'
        if lims:
            x.append(f"<ListingDetails>{lims}</ListingDetails>")
    if d.get("store_cat") or d.get("store_cat2"):
        x.append(f"<Storefront><StoreCategoryID>{e(d.get('store_cat') or '1')}</StoreCategoryID>"
                 + (f"<StoreCategory2ID>{e(d['store_cat2'])}</StoreCategory2ID>" if d.get("store_cat2") else "") + "</Storefront>")
    x.append(package_xml(acct, d))
    return "".join(x)


def package_xml(acct, d: dict) -> str:
    """Weight and size. English units (lb/oz, inches) on the US site, metric (kg/g, cm) elsewhere."""
    big, small = d.get("weight_major") or 0, d.get("weight_minor") or 0
    dims = [d.get("length"), d.get("width"), d.get("height")]
    if not (big or small or all(dims)):
        return ""
    us = (acct.marketplace_id or "EBAY_US") == "EBAY_US"
    system, lu, wu1, wu2 = ("English", "in", "lbs", "oz") if us else ("Metric", "cm", "kg", "gm")
    x = f"<ShippingPackageDetails><MeasurementUnit>{system}</MeasurementUnit>"
    if all(dims):
        for tag, v in (("PackageDepth", dims[2]), ("PackageLength", dims[0]), ("PackageWidth", dims[1])):
            x += f'<{tag} measurementSystem="{system}" unit="{lu}">{-(-float(v) // 1):.0f}</{tag}>'   # rounded up
    if big or small:
        x += (f'<WeightMajor measurementSystem="{system}" unit="{wu1}">{int(big)}</WeightMajor>'
              f'<WeightMinor measurementSystem="{system}" unit="{wu2}">{-(-float(small) // 1):.0f}</WeightMinor>')
    return x + "</ShippingPackageDetails>"


def add_item(db, acct, xml: str, verify: bool) -> dict:
    """Check (verify=True: nothing is created) or create the listing → {item_id, fees, warnings, duplicate}."""
    try:
        root = ebay.trading(db, acct, "VerifyAddFixedPriceItem" if verify else "AddFixedPriceItem", f"<Item>{xml}</Item>")
    except (httpx.HTTPError, ET.ParseError) as exc:
        raise EbayError(f"No proper answer from eBay ({exc.__class__.__name__})") from None
    except EbayError as exc:
        # 488: this UUID was already used — an earlier attempt did go through even though we never saw the answer
        if not verify and exc.body and "<ErrorCode>488</ErrorCode>" in exc.body:
            m = re.search(r"item\s*id\D{0,5}(\d{9,})", exc.body, re.I)
            if m:
                return {"item_id": m.group(1), "fees": [], "warnings": [], "duplicate": True}
        raise
    fees = []
    for f in root.iter(NS + "Fee"):
        name, amt = text(f, "Name"), text(f, "Fee")
        if name and amt and float(amt) > 0:
            fees.append((name, float(amt)))
    warnings = [text(e, "LongMessage") or text(e, "ShortMessage") or "" for e in root.iter(NS + "Errors")]
    return {"item_id": text(root, "ItemID"), "fees": fees, "warnings": [w for w in warnings if w], "duplicate": False}


def cached(store, key: str, hours: float, fn, db=None, fresh: bool = False):
    """Keep slow-changing eBay answers in the plugin's store."""
    hit = store.get(key, db=db)
    if hit and not fresh and hit["at"] > time.time() - hours * 3600:
        return hit["v"]
    v = json.loads(json.dumps(fn()))
    store.set(key, {"at": time.time(), "v": v}, db=db)
    return v
