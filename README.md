# AOS-CX Release Notes Downloader v2

Downloads AOS-CX consolidated release notes from the
[HPE Aruba Networking documentation portal](https://arubanetworking.hpe.com/techdocs/ArubaDocPortal/content/new-portal/aoscx.html)
as one self-contained HTML or PDF file per build, and adds two TAC helpers:
bug-ID/keyword search across builds and an upgrade delta report.

It is the release-notes companion of `aos-cx-docs-dldr` (the `cx` command), and
keeps its own library so the two tools do not interfere.

## What is new in v2

| Area | v1 | v2 |
|---|---|---|
| Access to HPE | `urllib`, rejected by HPE's Akamai CDN with HTTP 403 | `curl_cffi` with a Chrome TLS profile (as the Go `aos-cx-docs-dldr` does), own User-Agent, retries with back-off |
| Speed | sequential, no cache | 4 parallel requests (`--workers`), disk cache (`--refresh`, `--offline`, `--no-cache`) |
| 6300/6400 | one catalog saved as "CX 6400" or "CX 6300" | saved once under the series name `6300-6400`; aliases 6405, 6410, 6300L/M, 9300S |
| Content | text after HTML comments was lost | kept; table of contents, anchor per bug row (`#bug-434235`) |
| PDF | WeasyPrint + Pango only | WeasyPrint or the installed Chrome (`--pdf-engine`), page numbers |
| Output | current folder, 0600 permissions | `~/Documents/AOS-CX-Release-Notes/<series>/`, 0644, `index.html` |
| TAC features | — | `--search` (bug ID / keywords / regex, all branches), `--from` upgrade delta, `--json` |
| Tests | none on macOS | offline unit tests and optional live tests |

Older builds published with mislabeled issue-table headers (10.13.1000–1005, 10.15.1005)
and bugs that HPE lists twice in one build are handled.

### 2.1

- Arrow-key menus like `aos-cx-docs-dldr`: Up/Down move, Enter/Right choose, Left goes back
  to the previous question (earlier answers are kept), Esc cancels.
- Whole branch: `--all` in scripts, or "All N builds of 10.16" in the menu; "Choose builds..."
  picks several with Space.
- Every run checks HPE for changes (HTTP 304 when nothing changed) and reports each file as
  saved, updated or up to date; unchanged files are not rewritten.

## Install (macOS)

Python 3.9 or newer.

```zsh
git clone https://github.com/stanislavnaydenov/aos-cx-rn-dldr.git ~/Applications/aos-cx-rn-dldr
cd ~/Applications/aos-cx-rn-dldr
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Update later with `git -C ~/Applications/aos-cx-rn-dldr pull`.

PDF output uses Google Chrome when it is installed (also Chromium, Edge, or the
`chrome-headless-shell` bundled with `aos-cx-docs-dldr`). WeasyPrint is optional:

```zsh
brew install pango
.venv/bin/pip install -r requirements-pdf.txt
export DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix)/lib"   # needed by WeasyPrint on macOS
```

Optional shell command, next to `cx` in `~/.zshrc`:

```zsh
# AOS-CX release notes downloader
cx-rn() {
  "$HOME/Applications/aos-cx-rn-dldr/.venv/bin/python" \
    "$HOME/Applications/aos-cx-rn-dldr/aos_cx_rn_dldr.py" "$@"
}
```

## Use

Run without arguments for menus (download, delta, search). Only questions that the
options leave open are asked, so `cx-rn -p 6400` starts at the branch menu.

| Key | Action |
|---|---|
| Up/Down (or k/j) | move; the list wraps around and skips greyed-out entries |
| Enter or Right | choose / continue |
| Left | back to the previous question |
| Space, a | tick one build / tick all (build list) |
| Home/End, PgUp/PgDn | jump in long lists |
| Esc or Ctrl-C | cancel |

The branch menu shows how many builds each branch has and the newest one; the build
menus mark builds that are already in your library. Answers stay on screen as
`✔ Question: answer`. Terminals without arrow keys get numbered menus (`b` back,
`q` quit); set `AOS_CX_RN_PLAIN_MENUS=1` to force them.

```zsh
cx-rn --list                                # series in HPE's catalog
cx-rn --list -p 6410                        # branches (6410 → 6300-6400)
cx-rn --list -p 6400 --version 10.16        # builds of a branch

cx-rn -p 6400 --version 10.16.1060          # HTML
cx-rn -p 6400 --version 10.16.1060 --format both --open
cx-rn -p 8360 --version 10.18               # newest 10.18 build (scripts) or a menu (terminal)
cx-rn -p 6400 --version 10.16 --all         # every 10.16 build; unchanged ones are skipped

cx-rn -p 6400 --search 434235               # where a bug is fixed/known, all branches
cx-rn -p 6400 --version 10.16 --search "vsx lag"       # keywords (AND)
cx-rn -p 6400 --version 10.16.1060 --search 'idl\s+flap' --regex --section known
cx-rn -p 6400 --search 434235 --json        # machine-readable

cx-rn -p 6400 --from 10.16.1030 --version 10.16.1060 --format both   # upgrade delta
```

Files go to `~/Documents/AOS-CX-Release-Notes/<series>/`:

- `AOS-CX-6300-6400-10.16.1060-Release-Notes.html|pdf`
- `AOS-CX-6300-6400-10.16.1030-to-10.16.1060-Delta.html|pdf`
- `index.html` lists the saved files (it is not overwritten if you put your own `index.html` there).

`--output-dir DIR` changes the library folder. Do not point it at the `cx` library
(`~/Documents/AOS-CX`): `aos-cx-docs-dldr` rejects files it does not manage there.

### Search

- Digits only (`434235`, `434235,431448`) → exact bug ID match.
- Otherwise all words must appear (category, bug ID, description); `--regex` for a pattern.
- Sections: Resolved and Known Issues by default; `--section` selects instead (repeatable),
  e.g. `--section caveats` for Feature Caveats only.
- Scope: `--version 10.16` (branch), `--version 10.16.1060` (build), or all branches.
  A cold all-branch search of 6300-6400 (about 70 builds) takes ~30 s; repeats use the cache.

### Upgrade delta

Resolved issues of every build after `--from` up to `--version` in one deduplicated
table with a "Fixed in" column, the Enhancements of each build, and the Known Issues
of the target build. Both builds must be in the same branch; for cross-branch
questions use `--search BUG_ID`. Read the target's full release notes for upgrade
restrictions before upgrading.

### How a run works and how it stays current

1. HPE's portal catalog (`models/products.json` → the AOS-CX product entry) gives the
   platform → series map: `Catalog checked with HPE: 16 switch series.`
2. The series index lists the branches; each branch page lists its builds.
3. Each build's topic tree (Overview, Enhancements, Resolved/Known Issues, ...) is read,
   cleaned, and saved as one HTML (and/or PDF) file.

Every page is kept in `~/Library/Caches/aos-cx-rn-dldr` (override with `AOS_CX_RN_CACHE`)
with HPE's `Last-Modified` date. Each run asks HPE again with `If-Modified-Since`: an
unchanged page costs an empty HTTP 304, a changed one is downloaded. So new builds,
new branches and republished notes are seen on every run, as in `aos-cx-docs-dldr`.
The last line shows what happened:

```text
Checked with HPE: 112 page(s), 112 unchanged (HTTP 304), 0 downloaded.
```

Each series folder keeps `.aos-cx-rn-dldr.json` with a fingerprint of every saved
document. A file is reported as `saved` (new), `updated (changed since the last
download)`, or `up to date`; an up-to-date file is not rewritten (a missing or edited
output file is written again). The library `index.html` is rebuilt only when something changed.

Exceptions: search reuses pages checked within the last 24 hours (it may read ~70 builds),
and embedded images are reused for 30 days. `--refresh` checks everything with HPE now,
`--offline` uses only the cache, `--no-cache` disables it. Delete the folder to clear it.
The tool does not update itself; neither does `aos-cx-docs-dldr`.

## Test

```zsh
cd ~/Applications/aos-cx-rn-dldr
.venv/bin/python -m unittest discover -s tests -v              # offline, ~1 s
RN_PDF=1 .venv/bin/python -m unittest tests.test_offline -v    # also render PDFs
RN_LIVE=1 .venv/bin/python -m unittest tests.test_live -v      # live HPE checks
```

## Notes and limits

- HPE content is © Hewlett Packard Enterprise; files are for personal/TAC reference.
- The HTML has no scripts and a restrictive Content-Security-Policy. Images are embedded;
  links to other HPE documents open online.
- Requests go only to `https://arubanetworking.hpe.com/techdocs/`; redirects elsewhere are refused.
- If HPE changes its CDN protection again, the tool stops with a clear HTTP 403 message;
  updating `curl_cffi` (`.venv/bin/pip install -U curl_cffi`) is the first thing to try.
- "FL .xxxx" in the Overview is HPE's own text.

## License

Apache License 2.0, see [LICENSE](LICENSE). The release notes themselves are HPE content.
