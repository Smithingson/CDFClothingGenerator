"""Pull creator-uploaded layer PNGs from the shared Google Drive folder into the site build.

Drive layout:  <root>/<Branch>/Shirt|Pants/<section folder>/<Item name>.png
               With a single branch in data/branches.json: <root>/Shirt|Pants/<section folder>/<Item name>.png
Output:        <site>/uploads/<branch>/<garment>/<n>.webp (cropped, lossless: same pixels as the PNG, smaller file),
               <n>.thumb.webp (small picture for the item list) and <site>/uploads.json

Usage: python scripts/sync_drive.py <site dir>
Env:   GDRIVE_SA_KEY   service-account JSON key (if missing, no uploads are added)
       DRIVE_FOLDER_ID id of the uploads folder
"""
import io
import json
import os
import sys
from pathlib import Path

from PIL import Image, ImageChops

W, H = 585, 559
MAX_BYTES = 5 * 1024 * 1024
GARMENTS = {"shirt": "shirt", "pants": "pants"}
# Branch names and slugs come from the same config the site uses.
_CONFIG = json.loads((Path(__file__).resolve().parent.parent / "data" / "branches.json").read_text(encoding="utf-8"))["branches"]
BRANCHES = {b["name"].lower(): b["name"] for b in _CONFIG}
_SLUGS = {b["name"]: b["slug"] for b in _CONFIG}
SLUG = lambda b: _SLUGS[b]
API = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
# The faces of Roblox's shirt/pants template (x, y, w, h). Anything a creator leaves outside them (a background,
# credits, the template frame) never shows in game, so it is dropped rather than drawn over the outfit.
TEMPLATE_FACES = [(231, 74, 128, 128), (427, 74, 128, 128), (165, 74, 64, 128), (361, 74, 64, 128), (231, 8, 128, 64),
                  (231, 204, 128, 64), (217, 355, 64, 128), (85, 355, 64, 128), (19, 355, 64, 128), (151, 355, 64, 128),
                  (217, 289, 64, 64), (217, 485, 64, 64), (308, 355, 64, 128), (440, 355, 64, 128), (374, 355, 64, 128),
                  (506, 355, 64, 128), (308, 289, 64, 64), (308, 485, 64, 64)]
TEMPLATE_MASK = Image.new("L", (585, 559), 0)
for _x, _y, _w, _h in TEMPLATE_FACES:
    TEMPLATE_MASK.paste(255, (_x, _y, _x + _w, _y + _h))


def list_children(session, parent_id):
    out, token = [], None
    while True:
        params = {
            "q": f"'{parent_id}' in parents and trashed = false",
            "fields": "nextPageToken, files(id, name, mimeType, size, createdTime)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if token:
            params["pageToken"] = token
        r = session.get(API, params=params)
        r.raise_for_status()
        data = r.json()
        out += data.get("files", [])
        token = data.get("nextPageToken")
        if not token:
            return out


def branch_folders(session, root_id, skipped):
    """(branch, folder id, path prefix) for each branch folder; a single branch uses the root itself."""
    if len(BRANCHES) == 1:
        return [(next(iter(BRANCHES.values())), root_id, "")]
    out = []
    for b in list_children(session, root_id):
        branch = BRANCHES.get(b["name"].strip().lower())
        if b["mimeType"] != FOLDER or not branch:
            skipped.append((b["name"], "only branch folders (" + ", ".join(BRANCHES.values()) + ") are used here"))
            continue
        out.append((branch, b["id"], b["name"] + "/"))
    return out


def fetch_entries(session, root_id, skipped):
    """Yield (branch, garment, section, file name, size, loader) for every candidate file."""
    for branch, folder_id, prefix in branch_folders(session, root_id, skipped):
        for g in list_children(session, folder_id):
            garment = GARMENTS.get(g["name"].strip().lower())
            if g["mimeType"] != FOLDER or not garment:
                skipped.append((f'{prefix}{g["name"]}', "only Shirt and Pants folders are used here"))
                continue
            for sec in list_children(session, g["id"]):
                where = f'{prefix}{g["name"]}/{sec["name"]}'
                if sec["mimeType"] != FOLDER:
                    skipped.append((where, "put files inside a section folder"))
                    continue
                files = sorted(list_children(session, sec["id"]), key=lambda f: f.get("createdTime", ""))
                for f in files:
                    if f["mimeType"] == FOLDER:
                        skipped.append((f'{where}/{f["name"]}', "folders inside sections are ignored"))
                        continue
                    url = f'{API}/{f["id"]}?alt=media&supportsAllDrives=true'

                    def load(url=url):
                        r = session.get(url)
                        r.raise_for_status()
                        return r.content

                    yield branch, garment, sec["name"].strip(), f["name"], int(f.get("size") or 0), load


THUMB = 128   # longest side of the list picture; shown at 64px, so sharp on high-density screens


def save_item(im, site, rel):
    """Write the item (lossless WebP, every pixel kept exactly) and its list thumbnail; returns the thumbnail path."""
    im.save(os.path.join(site, rel), "WEBP", lossless=True, exact=True, quality=100, method=4)
    thumb = rel[:-len(".webp")] + ".thumb.webp"
    t = im.copy()
    t.thumbnail((THUMB, THUMB), Image.LANCZOS)
    t.save(os.path.join(site, thumb), "WEBP", quality=80, method=4)
    return thumb


def build(entries, site, skipped):
    """Validate, crop and write uploads; returns the uploads.json structure."""
    result = {}
    seen, counters, sections = set(), {}, {}
    for branch, garment, section, fname, size, load in entries:
        where = f"{branch}/{garment.title()}/{section}/{fname}"
        if not fname.lower().endswith(".png"):
            skipped.append((where, "not a .png file")); continue
        name = fname[:-4].strip()
        key = (branch, garment, section.lower(), name.lower())
        if key in seen:
            skipped.append((where, "another file in this section already has that name")); continue
        if size > MAX_BYTES:
            skipped.append((where, "larger than 5 MB")); continue
        try:
            im = Image.open(io.BytesIO(load()))
            if im.format != "PNG":
                skipped.append((where, "not a real PNG image")); continue
            if im.size != (W, H):
                skipped.append((where, f"is {im.size[0]}x{im.size[1]}, must be {W}x{H}")); continue
            im = im.convert("RGBA")
        except Exception as e:  # unreadable or corrupt file
            skipped.append((where, f"could not be read ({type(e).__name__})")); continue
        alpha = im.getchannel("A")
        lo, hi = alpha.getextrema()
        if hi == 0:
            skipped.append((where, "is completely transparent")); continue
        if lo != 0:
            skipped.append((where, "has no transparent areas (it would cover the whole template)")); continue
        alpha = ImageChops.multiply(alpha, TEMPLATE_MASK)
        if alpha.getbbox() is None:
            skipped.append((where, "has nothing inside the template's clothing areas")); continue
        im.putalpha(alpha)
        seen.add(key)
        x0, y0, x1, y1 = alpha.getbbox()
        n = counters.get((branch, garment), 0); counters[(branch, garment)] = n + 1
        rel = f"uploads/{SLUG(branch)}/{garment}/{n}.webp"
        os.makedirs(os.path.join(site, "uploads", SLUG(branch), garment), exist_ok=True)
        thumb = save_item(im.crop((x0, y0, x1, y1)), site, rel)
        sec = sections.get((branch, garment, section.lower()))
        if sec is None:
            sec = sections[(branch, garment, section.lower())] = {"section": section, "items": []}
            result.setdefault(branch, {g: [] for g in GARMENTS.values()})[garment].append(sec)
        sec["items"].append({"name": name, "src": rel, "thumb": thumb, "x": x0, "y": y0})
    for gs in result.values():
        for secs in gs.values():
            secs.sort(key=lambda s: s["section"].lower())
            for s in secs:
                s["items"].sort(key=lambda i: i["name"].lower())
    return result


def main():
    site = sys.argv[1]
    skipped, uploads = [], {}
    key = os.environ.get("GDRIVE_SA_KEY", "").strip()
    root = os.environ.get("DRIVE_FOLDER_ID", "").strip()
    if not key or not root:
        print("::warning::GDRIVE_SA_KEY secret or DRIVE_FOLDER_ID not set; deploying without creator uploads.")
    else:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(
            json.loads(key), scopes=["https://www.googleapis.com/auth/drive.readonly"])
        uploads = build(fetch_entries(AuthorizedSession(creds), root, skipped), site, skipped)

    with open(os.path.join(site, "uploads.json"), "w", encoding="utf-8") as fh:
        json.dump(uploads, fh, ensure_ascii=False, separators=(",", ":"))

    added = sum(len(s["items"]) for gs in uploads.values() for secs in gs.values() for s in secs)
    lines = [f"## Creator uploads: {added} added, {len(skipped)} skipped", ""]
    for br, gs in uploads.items():
        n = sum(len(s["items"]) for secs in gs.values() for s in secs)
        lines.append(f"- **{br}**: {n} items")
    lines.append("")
    for where, why in skipped:
        lines.append(f"- Skipped `{where}`: {why}")
    report = "\n".join(lines)
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    # Every item, originals included, comes from Drive, so an empty result means the
    # key or folder sharing is broken. Fail so the last good deploy stays live.
    if added == 0:
        print("::error::No items came back from Google Drive. Check the GDRIVE_SA_KEY secret and that the folder is shared with the service account.")
        sys.exit(1)


if __name__ == "__main__":
    main()
