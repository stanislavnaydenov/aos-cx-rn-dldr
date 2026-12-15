# AOS-CX Release Notes Downloader

`cx-rn` downloads AOS-CX release notes from the
[HPE Aruba Networking documentation portal](https://arubanetworking.hpe.com/techdocs/ArubaDocPortal/content/new-portal/aoscx.html)
and saves every build as one self-contained HTML or PDF file. It also searches bug IDs
and keywords across builds and writes an upgrade delta report between two builds.

It is the release-notes companion of
[`aos-cx-docs-dldr`](https://github.com/ib0ndar/aos-cx-docs-dldr) (the `cx` command for the
user guides) and keeps its own library, so the two tools do not interfere.

## What you get

```text
~/Documents/AOS-CX-Release-Notes/
├── index.html                                         ← open this: every saved file, by series
└── 6300-6400/
    ├── AOS-CX-6300-6400-10.16.2010-Release-Notes.html
    ├── AOS-CX-6300-6400-10.16.1060-Release-Notes.pdf
    └── AOS-CX-6300-6400-10.16.1030-to-10.16.1060-Delta.html
```

- Every switch series in HPE's catalog (16 today). Platform names work as aliases:
  6405 and 6410 lead to `6300-6400`, also 6300L/M and 9300S.
- One file per build with a table of contents, Enhancements, Resolved and Known Issues,
  and a link anchor for every bug (`...Release-Notes.html#bug-434235`). Images are embedded.
- A whole branch in one go ("All 9 builds of 10.16" in the menu, `--all` on the command line).
- PDF through the installed Google Chrome, Chromium, Edge or `chrome-headless-shell`, or through
  WeasyPrint, with page numbers.
- Search for bug IDs, keywords or a regular expression in one build, one branch or all branches.
- Upgrade delta: what was fixed between your build and the target build.
- Every run checks HPE for changes; files that did not change are left alone.

Contents: [Install](#install-macos) ·
[Interactive menu](#interactive-menu) ·
[Command line](#command-line) ·
[Output and library](#output-and-library) ·
[Search](#search) ·
[Upgrade delta](#upgrade-delta) ·
[How it stays current](#how-it-stays-current) ·
[Test](#test) ·
[Notes and limits](#notes-and-limits)

## Install (macOS)

Python 3.9 or newer. Paste the two blocks into Terminal.

1. Download the tool and install its Python packages:

   ```zsh
   git clone https://github.com/stanislavnaydenov/aos-cx-rn-dldr.git ~/Applications/aos-cx-rn-dldr
   cd ~/Applications/aos-cx-rn-dldr
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. Create the `cx-rn` command. This adds a small shell function to `~/.zshrc`
   (only once, even if you paste it again):

   ```zsh
   grep -q '^cx-rn()' ~/.zshrc 2>/dev/null || cat >> ~/.zshrc <<'EOF'

   # AOS-CX release notes downloader (https://github.com/stanislavnaydenov/aos-cx-rn-dldr)
   cx-rn() { "$HOME/Applications/aos-cx-rn-dldr/.venv/bin/python" "$HOME/Applications/aos-cx-rn-dldr/aos_cx_rn_dldr.py" "$@"; }
   EOF
   ```

   Open a new Terminal window and check it with `cx-rn --list`.

All examples below use `cx-rn`. Without step 2, type the full command instead:

```zsh
~/Applications/aos-cx-rn-dldr/.venv/bin/python ~/Applications/aos-cx-rn-dldr/aos_cx_rn_dldr.py --list
```

Update later with `git -C ~/Applications/aos-cx-rn-dldr pull`.

PDF output uses Google Chrome when it is installed (also Chromium, Edge, or the
`chrome-headless-shell` that comes with `aos-cx-docs-dldr`). WeasyPrint is optional:

```zsh
brew install pango
.venv/bin/pip install -r requirements-pdf.txt
export DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix)/lib"   # needed by WeasyPrint on macOS
```

## Interactive menu

This is the easiest way to use the tool. Type `cx-rn` without options; it reads HPE's
catalog and asks one question at a time. Move with the arrow keys and press Enter:

```text
$ cx-rn
Catalog checked with HPE: 16 switch series.
? Task
> Download release notes (HTML/PDF)
  Upgrade delta: resolved issues between two builds of one branch
  Search bug IDs or keywords in Resolved/Known Issues
Up/Down: move  Enter/Right: choose  Esc: cancel
```

Each answer stays on screen with a ✔, and the next question appears below it. The
branch menu shows how many builds each branch has:

```text
✔ Task: Download release notes (HTML/PDF)
✔ Switch series: 6300, 6400
? Firmware branch
  10.19  (1 build, newest 10.19.0002)
  10.18  (3 builds, newest 10.18.1010)
  10.17  (6 builds, newest 10.17.1040)
> 10.16  (9 builds, newest 10.16.2010)
  10.15  (9 builds, newest 10.15.1060)
  10.14  (12 builds, newest 10.14.1061)
  10.13  (27 builds, newest 10.13.1200)
Up/Down: move  Enter/Right: choose  Left: back  Esc: cancel
```

Then choose the newest build, the whole branch, or your own selection:

```text
✔ Firmware branch: 10.16
? Builds
  Newest build: 10.16.2010
> All 9 builds of 10.16
  Choose builds...
Up/Down: move  Enter/Right: choose  Left: back  Esc: cancel
```

After the output format (HTML, PDF, or both) the download starts:

```text
✔ Builds: All 9 builds of 10.16
✔ Output format: HTML
Downloading 9 builds of 6300-6400 10.16 (10.16.2010 ... 10.16.0002).
/Users/you/Documents/AOS-CX-Release-Notes/6300-6400/AOS-CX-6300-6400-10.16.2010-Release-Notes.html
[1/9] 10.16.2010: saved
/Users/you/Documents/AOS-CX-Release-Notes/6300-6400/AOS-CX-6300-6400-10.16.1060-Release-Notes.html
[2/9] 10.16.1060: saved
[... lines for builds 3 to 8 omitted ...]
/Users/you/Documents/AOS-CX-Release-Notes/6300-6400/AOS-CX-6300-6400-10.16.0002-Release-Notes.html
[9/9] 10.16.0002: saved
Library index: /Users/you/Documents/AOS-CX-Release-Notes/index.html
Done: 9 new, 0 updated, 0 up to date.
Checked with HPE: 118 page(s), 118 unchanged (HTTP 304), 0 downloaded.
```

Run the same thing again later and only new or changed builds are written; the others
are reported as `up to date`.

### Questions for each task

| Task | Questions |
|---|---|
| Download release notes | Switch series → Firmware branch → Builds → Output format |
| Upgrade delta | Switch series → Firmware branch → Target build (upgrade to) → Current build (upgrade from) → Output format |
| Search | Bug ID(s) or keywords → Switch series → Search scope (all branches or one branch) |

- **Builds**: `Newest build`, `All N builds of <branch>`, or `Choose builds...` for a list
  where Space ticks a build and `a` ticks all. Builds you already have are marked
  `in the library`; they are checked with HPE again and rewritten only if HPE changed them.
- **Current build**: if your build is not in the list, pick `Other build (type it)...` and type it.
- **Output format**: PDF entries are greyed out when no PDF engine is found.
- Options you give on the command line answer their questions, so the menu starts later:
  `cx-rn -p 6400` starts at the branch, `cx-rn -p 6400 --version 10.16` at the builds,
  `cx-rn --search 434235` at the series.

### Keys

| Key | Action |
|---|---|
| Up/Down (or k/j, Tab/Shift-Tab) | move; the list wraps around and skips greyed-out entries |
| Enter or Right | choose / continue |
| Left | back to the previous question (your earlier answers are kept) |
| Space, a | tick one build / tick all (build list) |
| Home/End, PgUp/PgDn | jump in long lists |
| Esc or Ctrl-C | cancel |

Terminals without arrow keys get numbered menus: type a number (`1,3-5` or `all` in the
build list), `b` to go back, `q` to quit. Set `AOS_CX_RN_PLAIN_MENUS=1` to force them.

## Command line

Everything in the menu can also be given as options, for scripts or when you already know
what you want. `cx-rn --help` lists all options.

```zsh
cx-rn --list                                # series in HPE's catalog
cx-rn --list -p 6410                        # branches (6410 → 6300-6400)
cx-rn --list -p 6400 --version 10.16        # builds of a branch

cx-rn -p 6400 --version 10.16.1060          # one build, HTML
cx-rn -p 6400 --version 10.16.1060 --format both --open
cx-rn -p 6400 --version 10.16 --all         # every 10.16 build; unchanged ones are skipped

cx-rn -p 6400 --search 434235               # where a bug is fixed/known, all branches
cx-rn -p 6400 --version 10.16 --search "vsx lag"       # keywords (all must match)
cx-rn -p 6400 --version 10.16.1060 --search 'idl\s+flap' --regex --section known
cx-rn -p 6400 --search 434235 --json        # machine-readable

cx-rn -p 6400 --from 10.16.1030 --version 10.16.1060 --format both   # upgrade delta
```

With only a branch (`--version 10.16`) a terminal shows the Builds menu; in a script
(`--no-input` or no terminal) the newest build of the branch is used.

## Output and library

Files go to `~/Documents/AOS-CX-Release-Notes/<series>/`:

- `AOS-CX-6300-6400-10.16.1060-Release-Notes.html|pdf`
- `AOS-CX-6300-6400-10.16.1030-to-10.16.1060-Delta.html|pdf`
- `index.html` in the library folder lists the saved files (it is not overwritten if you
  put your own `index.html` there).

6300 and 6400 share one set of release notes, so they are saved once under `6300-6400`.

`--output-dir DIR` changes the library folder. Do not point it at the `cx` library
(`~/Documents/AOS-CX`): `aos-cx-docs-dldr` rejects files it does not manage there.

## Search

```text
$ cx-rn -p 6400 --version 10.16 --search 434235
[... "Catalog checked" and "Checked with HPE" lines omitted ...]
1 match(es) for '434235' in 9 build(s) of 6300-6400.
Build      Section   Bug ID   Category                Description
10.16.1060 Resolved  434235   Classifier              Symptom: IPv6 ACL, Class, or Object Group entries configured …

Bug 434235: resolved in 10.16.1060
```

- Digits only (`434235`, `434235,431448`) → exact bug ID match.
- Otherwise all words must appear (category, bug ID, description); `--regex` for a pattern.
- Sections: Resolved and Known Issues by default; `--section` selects instead (repeatable),
  e.g. `--section caveats` for Feature Caveats only.
- Scope: `--version 10.16` (branch), `--version 10.16.1060` (build), or all branches.
  A first all-branch search of 6300-6400 (about 70 builds) takes ~30 s; repeats use the cache.

## Upgrade delta

Resolved issues of every build after `--from` up to `--version` in one deduplicated
table with a "Fixed in" column, the Enhancements of each build, and the Known Issues
of the target build. Both builds must be in the same branch; for questions across
branches use `--search BUG_ID`. Read the target's full release notes for upgrade
restrictions before upgrading.

## How it stays current

1. HPE's portal catalog gives the platform → series map: `Catalog checked with HPE: 16 switch series.`
2. The series index lists the branches; each branch page lists its builds. New builds and
   branches therefore show up in the menus as soon as HPE publishes them.
3. Each build's topics (Overview, Enhancements, Resolved/Known Issues, ...) are read,
   cleaned, and saved as one HTML (and/or PDF) file.

Every page is kept in `~/Library/Caches/aos-cx-rn-dldr` (override with `AOS_CX_RN_CACHE`)
with HPE's `Last-Modified` date. Each run asks HPE again with `If-Modified-Since`: an
unchanged page costs an empty HTTP 304, a changed one is downloaded. The last line shows
what happened:

```text
Checked with HPE: 118 page(s), 118 unchanged (HTTP 304), 0 downloaded.
```

Each series folder keeps a hidden `.aos-cx-rn-dldr.json` with a fingerprint of every saved
file. A file is reported as `saved` (new), `updated (changed since the last download)`, or
`up to date`; an up-to-date file is not rewritten (a missing or edited file is written
again). Deleting `.aos-cx-rn-dldr.json` is harmless. The library `index.html` is rebuilt
only when something changed.

Exceptions: search reuses pages checked within the last 24 hours (it may read ~70 builds),
and embedded images are reused for 30 days. `--refresh` checks everything with HPE now,
`--offline` uses only the cache, `--no-cache` disables it. Delete the cache folder to clear it.

The tool itself is updated with `git pull` (see Install); it does not update itself.

## Test

```zsh
cd ~/Applications/aos-cx-rn-dldr
.venv/bin/python -m unittest discover -s tests -v              # offline, ~1 s
RN_PDF=1 .venv/bin/python -m unittest tests.test_offline -v    # also render PDFs
RN_LIVE=1 .venv/bin/python -m unittest tests.test_live -v      # live HPE checks
```

## Notes and limits

- HPE's CDN rejects plain Python HTTP clients, so requests use `curl_cffi` with a Chrome TLS
  profile (as `aos-cx-docs-dldr` does), 4 in parallel (`--workers`), with retries.
- If HPE changes its CDN protection again, the tool stops with a clear HTTP 403 message;
  updating `curl_cffi` (`.venv/bin/pip install -U curl_cffi`) is the first thing to try.
- Requests go only to `https://arubanetworking.hpe.com/techdocs/`; redirects elsewhere are refused.
- The HTML has no scripts and a restrictive Content-Security-Policy. Links to other HPE
  documents open online.
- Older builds published with mislabeled issue-table headers (10.13.1000–1005, 10.15.1005)
  and bugs that HPE lists twice in one build are handled.
- "FL .xxxx" in the Overview is HPE's own text.
- HPE content is © Hewlett Packard Enterprise; files are for personal/TAC reference.

## License

Apache License 2.0, see [LICENSE](LICENSE). The release notes themselves are HPE content.
