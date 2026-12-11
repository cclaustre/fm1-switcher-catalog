# FM-1 firmware catalogue

`catalog.json` lists the M-VAVE FM-1 custom firmwares that Switcher can download and install over WiFi.
Switcher is a firmware-library mod for the FM-1. Its chip fetches this one file from
<https://raw.githubusercontent.com/cclaustre/fm1-switcher-catalog/catalog/catalog.json> and does not read the
catalogue sites or the GitHub API itself. Each firmware stays its maker's: the catalogue only points to
the release files they publish on GitHub.

`build_catalog.py` makes the file, and `.github/workflows/catalog.yml` runs it every night. The workflow
publishes the file, with `REPORT.md`, on the `catalog` branch. The script reads the firmware list on [fm1-editor.com](https://fm1-editor.com/firmware/) to find the firmwares, their makers,
categories and GitHub repositories. It then asks the GitHub API for each repository's latest release.

Each FM-1 `.fwsc` is downloaded once and checked the way the chip will use it:

- the published SHA-256, when the release has a `SHA256SUMS` file or GitHub gives a digest;
- the package structure: the UFW header, the file list, and the CRCs of `flash.bin` and `ota.bin`;
- `flash.bin`, whose app area must decipher with the chip key `0x980F`.

A file that fails is left out, and `REPORT.md` says why. Builds for the SMK-37 are left out by name.

The next run reuses a file already checked, when it has the same asset id and size: GitHub gives a
re-uploaded file a new id. Each entry's description and licence are asked again once a week. When the
API's hourly limit runs out, the entries not yet checked keep the ones published the night before.
A run that would drop more than 40 % of the entries (the page changed, an outage) writes nothing and
fails, so the catalogue published before stays.

    python build_catalog.py --out catalog.json --previous old.json --report REPORT.md
    python build_catalog.py --out test.json --only felucca,choralroot     # a few entries

Set `GITHUB_TOKEN` for more than 60 API requests an hour. A full run makes about two requests a firmware.

## Format 1

One JSON object, without spaces. All text is ASCII, which the FM-1's fonts can draw: accents are
dropped and typographic punctuation is replaced.

| Key | Meaning |
|---|---|
| `format` | `1`. A chip refuses a format it does not know. |
| `generated` | UTC time of the run, ISO 8601. |
| `source` | The page the list comes from. |
| `count` | Number of entries in `fw`. |
| `cats` | All the category codes used, sorted (`synths`, `games`, `chords`...). |
| `fw` | The firmwares, in the page's order. |

Each `fw` entry:

| Key | Meaning |
|---|---|
| `id` | Stable id (the page's anchor), for the chip's "in library" and "update" marks. |
| `name`, `author` | As on the page. |
| `repo` | `owner/name` on GitHub. |
| `cats` | Category codes. |
| `stars` | GitHub stars. |
| `license` | SPDX id, or empty when GitHub does not know it. |
| `desc` | The repository's own description, at most 140 characters. |
| `version` | The release tag. |
| `date` | Release date, `YYYY-MM-DD`. |
| `pre` | `true` for a pre-release, used only when the repository has no final release with a `.fwsc`. |
| `files` | The installable FM-1 packages: one, or several variants. |

Each `files` entry:

| Key | Meaning |
|---|---|
| `label` | Variant name (`analog`, `1core`...), empty for the main or only file. |
| `file` | Asset name. The URL is `https://github.com/<repo>/releases/download/<version>/<file>`. |
| `url` | Present only when the asset's URL is not that one. |
| `size` | Bytes. |
| `sha256` | Of the whole `.fwsc`. The chip checks it before it writes anything. |
| `product` | The package's USB identity (`FM-1_918`...). |
| `flash` | Size of its `flash.bin`: `0x93000` for fm1pkg, others up to a whole-flash `0x100000`. The chip writes only `0x4000` up to that size, and never past `0xFF000` (`key_mac`). |
| `extra` | The package's other files than `flash.bin`, `ota.bin`, `info.log` and `tail.bin` (`[]`: none). M-VAVE's own packages hold `USR`, `isd_config.ini`...; some firmwares a resource file (`res.bin`, `res2.bin`) their own loader places. Their stored CRC is not a CRC16 of their bytes, so the builder does not check them. Switcher's chip installs only packages with none: the others need a computer. Always present since 2026-12-11; before, it was left out when empty, and the packages of the first catalogue (2026-12-09) had none listed even when they held such files. |
| `code` | CRC-32 of its `flash.bin` from `0x4000` to `0x90000`: the identity CRC Switcher's chip gives the slot that firmware lands in, installed from a computer or from the store. The store marks an entry as in the library when a slot has that CRC. Left out when `flash.bin` ends before `0x90000`. Since 2026-12-11. |
| `asset` | GitHub asset id (the builder's cache key). |

The descriptions are the repositories' own, so the catalogue carries no text from the catalogue sites.

## Licence

Code: MPL-2.0 (`LICENSE`). This README: © 2026 Cyrille Claustre, CC BY 4.0. The firmwares listed keep their own
licences (the `license` key).

Developed with the help of Claude (Anthropic), an AI coding assistant.
