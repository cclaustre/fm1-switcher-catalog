#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Build the Switcher's firmware catalogue (catalog.json) for the chip's WiFi store.

Discovery: the firmware list on fm1-editor.com (name, maker, categories, GitHub repository).
Truth: the GitHub API (latest release, its .fwsc assets, licence, description).
Each FM-1 .fwsc is downloaded once and checked the way the chip will use it: the package
structure, every file's CRC, and the app area that must decipher with the chip key.
Assets already checked in the previous catalogue (same asset id and size) are reused
without a download.

    build_catalog.py --out catalog.json [--previous old.json] [--report report.md]
                     [--html saved_page.html] [--limit N] [--only id,id]

GITHUB_TOKEN in the environment raises the API limit (60 requests an hour without it).
Standard library only. Format: README.md.
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import struct
import sys
import time
import unicodedata
import zlib
import urllib.error
import urllib.request

FORMAT = 1
SOURCE = "https://fm1-editor.com/firmware/"
API = "https://api.github.com"
UA = "fm1-switcher-catalog"
CHIP_KEY = 0x980F
FLASH_BIN_MAX = 0x100000            # a whole-flash image; the chip never writes the head or key_mac (0xFF000)
MAX_PKG = 2 * 1024 * 1024            # larger is not an FM-1 package
CODE_START, CODE_END = 0x4000, 0x90000   # the code area a slot's identity CRC covers
DESC_MAX = 140

# ------------------------------------------------------------------ package checks ---


def _crc_table():
    t = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) if c & 0x8000 else (c << 1)
        t.append(c & 0xFFFF)
    return t


_T = _crc_table()


def crc16(data, crc=0):
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _T[((crc >> 8) ^ b) & 0xFF]
    return crc


def enc(buf, key=0xFFFF):
    """JieLi ENC stream cipher (its own inverse); returns a new bytearray"""
    out = bytearray(buf)
    for i in range(len(out)):
        out[i] ^= key & 0xFF
        key = ((key << 1) ^ (0x1021 if key & 0x8000 else 0)) & 0xFFFF
    return out


def check_fwsc(pkg):
    """(product, {"flash": flash.bin size, "extra": other files}) when the chip can install `pkg`,
    else (product or None, reason as a string)"""
    if len(pkg) < 20 * 0x30 + 0x40:
        return None, "too short"
    # the identity: one marker byte after each of the first 20 0x2F-byte blocks
    product, logical = "", bytearray()
    ended = False
    for i in range(20):
        logical += pkg[i * 0x30:i * 0x30 + 0x2F]
        m = pkg[i * 0x30 + 0x2F]
        if m == 0x7D:
            ended = True
        elif not ended:
            product += chr((m - i - 1) & 0xFF)
    logical += pkg[20 * 0x30:]
    hdr = enc(logical[0:0x40])
    if struct.unpack_from("<H", hdr, 0)[0] != crc16(hdr[2:0x40]):
        return product, "UFW header CRC"
    if not hdr[16:22] == b"AC791N":
        return product, "not an AC791N package"
    total, nfiles = struct.unpack_from("<IH", hdr, 4)
    if not 1 <= nfiles <= 16 or total > len(logical):
        return product, "UFW file count or size"
    lst = logical[0x40:0x40 + 0x50 * nfiles]
    if struct.unpack_from("<H", hdr, 2)[0] != crc16(lst):
        return product, "UFW file list CRC"
    flash, extra = None, []
    for n in range(nfiles):
        e = enc(lst[n * 0x50:(n + 1) * 0x50])
        _typ, _idx, dcrc, _r, off, size = struct.unpack_from("<HHHHII", e, 0)
        name = bytes(e[0x40:0x50]).split(b"\0")[0]
        label = name.decode("ascii", "replace") or "file %d" % n
        if off + size > len(logical):
            return product, label + " out of the package"
        # flash.bin and ota.bin carry a CRC16 of their bytes; M-VAVE's packages give the other
        # files (USR, isd_config.ini...) a value computed otherwise, so only the SHA-256 covers them
        if name in (b"flash.bin", b"ota.bin"):
            if crc16(logical[off:off + size]) != dcrc:
                return product, label + " CRC"
        elif size and name not in (b"info.log", b"tail.bin"):
            extra.append(label)
        if name == b"flash.bin":
            flash = logical[off:off + size]
    if flash is None:
        return product, "no flash.bin"
    if not 0x4020 <= len(flash) <= FLASH_BIN_MAX:     # fm1pkg writes 0x93000; some loaders write further
        return product, "flash.bin is %#x B" % len(flash)
    # the app area's first entry, SFC block 0: ENC with the chip key itself
    head = enc(flash[0x4000:0x4020], CHIP_KEY)
    body = bytes(head[2:32])
    if struct.unpack_from("<H", head, 0)[0] != crc16(body) or not body[14:].startswith(b"app_area_head"):
        return product, "app area does not decipher with chip key %#06x" % CHIP_KEY
    info = {"flash": len(flash), "extra": extra}
    # the identity CRC Switcher's chip gives the slot this firmware lands in, installed from a computer or the
    # store: CRC-32 of the code area 0x4000..0x90000 (library_impl.c code_crc), flash.bin's own bytes there
    if len(flash) >= CODE_END:
        info["code"] = zlib.crc32(flash[CODE_START:CODE_END])
    return product, info


# ------------------------------------------------------------------------- network ---


RATE = {"left": None}                # the API requests left this hour, from the last answer
RESERVE = 3                          # under this, the rest of the list keeps its previous entries


class RateLimited(Exception):
    pass


def fetch(url, api=False, tries=3):
    hdr = {"User-Agent": UA}
    if api:
        hdr["Accept"] = "application/vnd.github+json"
        tok = os.environ.get("GITHUB_TOKEN")
        if tok:
            hdr["Authorization"] = "Bearer " + tok
    for n in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=60) as r:
                if api and r.headers.get("x-ratelimit-remaining"):
                    RATE["left"] = int(r.headers["x-ratelimit-remaining"])
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429) and api:
                RATE["left"] = 0
                raise RateLimited(url)
            if n == tries - 1:
                raise
        except urllib.error.URLError:
            if n == tries - 1:
                raise
        time.sleep(2 * (n + 1))
    return None


def api_json(path):
    b = fetch(API + path, api=True)
    return json.loads(b) if b else None


# ----------------------------------------------------------------- the page's list ---

ART = re.compile(r"<article\b(.*?)</article>", re.S)
ATTR = lambda name: re.compile(r'\b' + name + r'="([^"]*)"')
GH = re.compile(r'href="https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(/[^"]*)?"')


FOLD = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
        "…": "...", " ": " ", "×": "x", "→": "->", "ß": "ss"}


def ascii_fold(s):
    """what the FM-1's fonts can draw: ASCII (accents dropped, common punctuation mapped)"""
    s = "".join(FOLD.get(c, c) for c in s)
    s = unicodedata.normalize("NFKD", s)
    return re.sub(r"\s+", " ", "".join(c for c in s if 32 <= ord(c) < 127)).strip()


def text(s):
    return ascii_fold(html.unescape(re.sub(r"<[^>]+>", " ", s)))


def page_entries(page):
    out = []
    for m in ART.finditer(page):
        a = m.group(1)
        idm = ATTR("id").search(a)
        tm = re.search(r'class="firmware-title-link"[^>]*>(.*?)</a\s*>', a, re.S)
        if not idm or not tm:
            continue
        cats = (ATTR("data-categories").search(a) or [None, ""])[1].split()
        km = re.search(r'class="synthwave-kicker"[^>]*>(.*?)</p>', a, re.S)
        repo, rel = None, False
        for g in GH.finditer(a):
            owner, name, rest = g.group(1), g.group(2), g.group(3) or ""
            if name.endswith(".git"):
                name = name[:-4]
            if rest.startswith("/releases"):
                repo, rel = f"{owner}/{name}", True
                break
            if repo is None:
                repo = f"{owner}/{name}"
        sm = ATTR("data-stars").search(a)
        out.append({"id": idm.group(1), "name": text(tm.group(1)), "author": text(km.group(1)) if km else "",
                    "cats": cats, "repo": repo, "page_release": rel,
                    "stars": int(sm.group(1)) if sm and sm.group(1).isdigit() else None})
    return out


# ------------------------------------------------------------------- the catalogue ---


def variant_label(asset, tag):
    stem = asset[:-5]
    ver = tag[1:] if tag[:1] in "vV" else tag
    if ver and ver in stem:
        return stem.split(ver, 1)[1].strip("-_. ")
    return stem


def sums_file(assets):
    for a in assets:
        if a["name"].upper() in ("SHA256SUMS", "SHA256SUMS.TXT", "CHECKSUMS.TXT"):
            b = fetch(a["browser_download_url"])
            if not b:
                return {}
            out = {}
            for line in b.decode("utf-8", "replace").splitlines():
                p = line.split()
                if len(p) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", p[0]):
                    out[p[-1].lstrip("*")] = p[0].lower()
            return out
    return {}


def pick_release(rels):
    good = [r for r in rels or [] if not r.get("draft") and any(a["name"].lower().endswith(".fwsc") for a in r["assets"])]
    final = [r for r in good if not r.get("prerelease")]
    return (final or good or [None])[0]


def check_files(e, rel, old, report):
    """the release's FM-1 .fwsc files, each downloaded and checked once (then reused by asset id)"""
    sums, files = None, []
    for a in rel["assets"]:
        n = a["name"]
        if not n.lower().endswith(".fwsc") or "smk" in n.lower():
            continue
        f = {"label": variant_label(n, rel["tag_name"]), "file": n, "size": a["size"], "asset": a["id"]}
        if a["browser_download_url"] != f"https://github.com/{e['repo']}/releases/download/{rel['tag_name']}/{n}":
            f["url"] = a["browser_download_url"]
        o = old.get(a["id"])                         # a new upload is a new asset id
        # (reused only when that check gave what it gives now: "extra" always, [] for none, and "code" for a
        # flash.bin that covers the code area. The catalogues before 2026-12-11 had neither: their packages are
        # checked again once)
        if o and o.get("size") == a["size"] and o.get("sha256") and o.get("flash") and "extra" in o and \
                ("code" in o or o["flash"] < CODE_END):
            f["sha256"], f["product"], f["flash"] = o["sha256"], o.get("product", ""), o["flash"]
            f["extra"] = o["extra"]
            if "code" in o:
                f["code"] = o["code"]
            files.append(f)
            continue
        if a["size"] > MAX_PKG:
            report.append(f"- {e['name']}: {n} is {a['size']} B, skipped")
            continue
        pkg = fetch(a["browser_download_url"])
        if pkg is None or len(pkg) != a["size"]:
            report.append(f"- {e['name']}: {n} download failed")
            continue
        digest = hashlib.sha256(pkg).hexdigest()
        if sums is None:
            sums = sums_file(rel["assets"])
        listed = sums.get(n) or (a.get("digest") or "").removeprefix("sha256:") or None
        if listed and listed.lower() != digest:
            report.append(f"- {e['name']}: {n} does not match its published SHA-256, skipped")
            continue
        product, why = check_fwsc(pkg)
        if isinstance(why, str):
            report.append(f"- {e['name']}: {n} rejected: {why}")
            continue
        f["sha256"], f["product"] = digest, product
        f.update(why)                                # ("extra": [] when the chip can place every file)
        files.append(f)
    if len(files) == 1:
        files[0]["label"] = ""
    files.sort(key=lambda f: (f["label"] != "", f["label"]))
    return files


def entry_for(e, p, old, day, report):
    """the catalogue entry for page entry `e` (`p`: its previous entry, if any), or None"""
    rel = pick_release(api_json(f"/repos/{e['repo']}/releases?per_page=10"))
    if not rel:
        report.append(f"- {e['name']}: no release with a .fwsc")
        return None
    files = check_files(e, rel, old, report)
    if not files:
        report.append(f"- {e['name']}: no installable FM-1 .fwsc in {rel['tag_name']}")
        return None
    # the repository's description and licence: asked again once a week per entry, else kept
    if p and p.get("repo") == e["repo"] and zlib.crc32(e["id"].encode()) % 7 != day % 7:
        desc, lic, owner, stars = p.get("desc", ""), p.get("license", ""), p.get("author", ""), p.get("stars", 0)
    else:
        info = api_json(f"/repos/{e['repo']}") or {}
        desc = ascii_fold(info.get("description") or "")
        if len(desc) > DESC_MAX:
            desc = desc[:DESC_MAX - 3].rstrip() + "..."
        lic = (info.get("license") or {}).get("spdx_id") or ""
        lic = "" if lic == "NOASSERTION" else lic
        owner, stars = (info.get("owner") or {}).get("login", ""), info.get("stargazers_count", 0)
    print(f"{e['name']}: {rel['tag_name']}, {len(files)} file(s)", file=sys.stderr)
    return {"id": e["id"], "name": e["name"], "author": e["author"] or owner, "repo": e["repo"], "cats": e["cats"],
            "stars": e["stars"] if e["stars"] is not None else stars, "license": lic, "desc": desc,
            "version": rel["tag_name"], "date": (rel.get("published_at") or "")[:10],
            "pre": bool(rel.get("prerelease")), "files": files}


def build(entries, prev, report):
    old, prev_fw = {}, {}
    for fw in (prev or {}).get("fw", []):
        prev_fw[fw["id"]] = fw
        for f in fw.get("files", []):
            old[f.get("asset")] = f
    day = dt.date.today().toordinal()
    fws, seen = [], set()
    for e in entries:
        if not e["repo"]:
            report.append(f"- {e['name']}: no GitHub repository on the page")
            continue
        if e["repo"].lower() in seen:
            report.append(f"- {e['name']}: {e['repo']} already listed")
            continue
        seen.add(e["repo"].lower())
        p = prev_fw.get(e["id"])
        fw = None
        if RATE["left"] is None or RATE["left"] >= RESERVE:
            try:
                fw = entry_for(e, p, old, day, report)
                if fw is None:
                    continue
            except RateLimited:
                pass
        if fw is None:                               # the API's hourly limit: keep what was published
            report.append(f"- {e['name']}: GitHub API limit reached, " + ("previous entry kept" if p else "not checked"))
            if p:
                fws.append(p)
            continue
        fws.append(fw)
    return fws

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous", help="the catalogue published before (reuses checked assets)")
    ap.add_argument("--report", help="a Markdown list of what was left out, and why")
    ap.add_argument("--html", help="a saved copy of the page instead of fetching it")
    ap.add_argument("--limit", type=int, default=0, help="only the first N entries (tests)")
    ap.add_argument("--only", help="only these entry ids, comma-separated (tests)")
    ap.add_argument("--force", action="store_true", help="write the catalogue even if it lost most entries")
    a = ap.parse_args()
    if a.html:
        page = open(a.html, encoding="utf-8", errors="replace").read()
    else:
        page = fetch(SOURCE).decode("utf-8", "replace")
    entries = page_entries(page)
    if not entries:
        raise SystemExit("no entries found on the page: its layout changed")
    if a.only:
        want = set(a.only.split(","))
        entries = [e for e in entries if e["id"] in want]
    if a.limit:
        entries = entries[:a.limit]
    prev = None
    if a.previous and os.path.exists(a.previous):
        try:
            prev = json.load(open(a.previous, encoding="utf-8"))
        except ValueError:
            prev = None
    report = []
    fws = build(entries, prev, report)
    # a catalogue that lost most of its entries (the page changed, an outage) is not published:
    # the run fails and the chip keeps reading the one before
    before = len((prev or {}).get("fw", []))
    if not a.only and not a.limit and not a.force and before >= 20 and len(fws) < before * 0.6:
        raise SystemExit(f"{len(fws)} firmwares, {before} before: not written (--force to accept)")
    cats = sorted({c for fw in fws for c in fw["cats"]})
    cat = {"format": FORMAT, "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": SOURCE, "count": len(fws), "cats": cats, "fw": fws}
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cat, f, ensure_ascii=False, separators=(",", ":"))
    if a.report:
        with open(a.report, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"# Catalogue report\n\n{len(entries)} entries on the page, {len(fws)} in the catalogue.\n\n")
            f.write("## Left out\n\n" + ("\n".join(report) if report else "Nothing.") + "\n")
    print(f"{a.out}: {len(fws)} firmwares from {len(entries)} entries, {len(report)} left out", file=sys.stderr)


if __name__ == "__main__":
    main()
