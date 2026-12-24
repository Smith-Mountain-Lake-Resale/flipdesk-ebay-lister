# eBay listing drafts for FlipDesk

A plugin for [FlipDesk](https://github.com/Smith-Mountain-Lake-Resale/flipdesk) that turns inventory items into eBay listings. It is separate from FlipDesk and installed on top of it.

- **Photos:** up to 24 per item. The first is the item's main photo.
- **Drafts:** category, item specifics, condition, price, offers, policies, package and store categories.
- **Publish:** check the listing and its fees with eBay, then publish it from FlipDesk.
- **Seller Hub:** or send the draft to Seller Hub → Drafts and finish it there.
- **New items:** can get a draft automatically. Nothing is ever published automatically.

## Install

You need FlipDesk 1.9.0 or newer with eBay connected.

1. In FlipDesk, open **Settings → Plugins → Add a plugin**, choose `ebay_lister-<version>-plugin.zip`, and press **Install**.
2. Press **Turn on**.
3. In the plugin's settings, enter your item location ZIP / postal code.
4. To publish from FlipDesk, set up shipping, return and payment [business policies](https://www.bizpolicy.ebay.com/businesspolicy/manage) on eBay.

**Update:** install the new zip the same way, then restart FlipDesk. Drafts and photos are kept.

## Settings

| Setting | Default | |
|---|---|---|
| Drafts for new items | off | `prepare` makes a draft in FlipDesk. The third choice also sends it to Seller Hub, but not while FlipDesk's Dry-run mode is on. |
| Wait this many minutes | 15 | Time to finish adding details and photos. |
| Wait until the item has a photo | on | |
| Item location ZIP / postal code | | Needed to publish. |
| Text at the end of every description | | Plain text or simple HTML. |
| Give items without a SKU one | on | `FD-123`. FlipDesk uses it to link the listing back to the item. |

## Good to know

- Listings are fixed price, without variations.
- eBay doesn't let apps change or publish a draft once it is in Seller Hub. Finish each listing in one place.
- Sending to Seller Hub works for ebay.com (US) production accounts only. If eBay refuses it, use **Download file** and upload that in Seller Hub → Reports → Uploads.
- Publishing uses the Trading API, which eBay retires on 2027-06-30. `add_item()` in `ebayapi.py` is the one place to change.

## Development

| File | |
|---|---|
| `plugin.toml` | Name, version, required FlipDesk version |
| `plugin.py` | Settings, pages, photos, Seller Hub, publishing, background job |
| `draft.py` | Filling in a draft from an item, and what it still needs |
| `ebayapi.py` | Every eBay call |
| `templates/`, `static/` | Pages, photo gallery, styles |
| `tests/` | Tests against a simulated eBay |

Run the tests with a FlipDesk checkout and its requirements installed:

    FLIPDESK_SRC=/path/to/flipdesk python tests/test_ebay_lister.py

Build the installable plugin zip and the source zip into `dist/`:

    python build.py

For a release, raise `version` in `plugin.toml` and add it to `CHANGELOG.md`.

## License

MIT, see `LICENSE`. Not endorsed or certified by eBay, Inc.
