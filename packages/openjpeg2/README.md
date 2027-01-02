# openjpeg2

Arch's `openjpeg2` 2.5.4 with four upstream changes that no OpenJPEG release
contains. It replaces the repository package. Its library name, exported
symbols, and tools match those of `2.5.4-1.1`, CachyOS's rebuild of 2.5.4; it
wasn't compared with Arch's own build.

## The Carried Changes

| Patch | Upstream source | Upstream status | What it does |
| --- | --- | --- | --- |
| `0001-91d08b11-…` | [`91d08b11`](https://github.com/uclouvain/openjpeg/commit/91d08b11a72764f6d199f32fa0c1b1abd4edc2ad) | Accepted 2026-02-10 | Stops a write past the end of a heap buffer in `opj_j2k_read_sod()` ([GHSA-78g4-xqwv-q3g8](https://github.com/advisories/GHSA-78g4-xqwv-q3g8)). |
| `0002-839936aa-…` | [`839936aa`](https://github.com/uclouvain/openjpeg/commit/839936aa33eb8899bbbd80fda02796bb65068951), from [pull request 1628](https://github.com/uclouvain/openjpeg/pull/1628) | Accepted 2026-04-05 | Checks a size for overflow before the encoder allocates memory ([CVE-2026-6192](https://github.com/advisories/GHSA-6jfp-5ggc-pgmx)). |
| `0003-5267c2a2-…` | [`5267c2a2`](https://github.com/uclouvain/openjpeg/commit/5267c2a22fdb0f1334683fd69a9df118ae7ceace), from [pull request 1657](https://github.com/uclouvain/openjpeg/pull/1657) | Open | Keeps the pixels of narrow edge tiles when encoding. |
| `0004-843b78e2-…` | [`843b78e2`](https://github.com/uclouvain/openjpeg/commit/843b78e2712edab13bbda30662465d443a062716), from [pull request 1674](https://github.com/uclouvain/openjpeg/pull/1674) | Fix proposed in pull request 1674, still open. In no release. | Addresses an out-of-bounds read and write in `opj_dwt_encode_and_deinterleave_v()` ([CVE-2026-107080](https://github.com/advisories/GHSA-m2h8-hc63-r8ph)). |

Patches 0001 to 0003 are the commits' `.patch` files byte for byte. Patch 0004
keeps only the commit's `dwt.c` part, because its test registration doesn't
apply to 2.5.4.

Not carried: pull request 1616, still open upstream, because it refuses valid images with more than 100,000 packets in one progression of a tile. CVE-2023-39327 therefore stays unaddressed in this package.

**Drop condition:** keep this package until Arch's `openjpeg2` contains patches
0001 and 0002 and a fix for CVE-2026-107080 (0004 or another from upstream), and
0003 has been accepted upstream or is no longer wanted. Tracked in
[#157](https://github.com/nisavid/arch-pkgs/issues/157).

## Version

`2.5.4-1.2` sorts above Arch's `2.5.4-1` and a `2.5.4-1.1` rebuild, but below
`2.5.4-2`. A normal system upgrade therefore replaces this package with a later
repository build, whether or not that build has the fixes. Check the later build
before accepting it.

`pacman -Syuu` and `paru -Syuu` allow downgrades, so they put back the
repository's older build, such as `2.5.4-1.1`. To prevent that, add `openjpeg2`
to `IgnorePkg` in `/etc/pacman.conf`. Pacman then also skips newer versions,
with a warning. When you see one, check the drop condition above, and remove the
entry once it is met.

## HTML Docs

This package leaves out the HTML API docs that Arch installs under
`/usr/share/doc/openjpeg/html`. Leaving them out drops `doxygen` and `graphviz`
from the build dependencies. The man pages, including `libopenjp2(3)`, are
still installed. `BUILD_DOC` stays on because it also installs that page;
`CMAKE_DISABLE_FIND_PACKAGE_Doxygen` turns off only the HTML docs.

## Maintenance Baseline

- `authoritative_reference`: Arch
  [`openjpeg2` 2.5.4-1](https://gitlab.archlinux.org/archlinux/packaging/packages/openjpeg2/-/blob/385b15d039a9a9659d30b9e3261943726222257e/PKGBUILD)
- `advisory_references`: upstream
  [`INSTALL.md`](https://github.com/uclouvain/openjpeg/blob/v2.5.4/INSTALL.md)
  and the AUR's `lib32-openjpeg2` and `openjpeg-git`
- `divergence_notes`:
  - Carries the four upstream changes above on top of the release.
  - Leaves out the HTML API docs and their two build dependencies.
  - Uses a fractional `pkgrel` so that Arch's next revision replaces it.
- `update_notes`:
  - On each new OpenJPEG release or Arch revision, check which of the four
    commits it contains and whether it has another fix for CVE-2026-107080, and
    apply the drop condition above.
  - An open pull request can change. Before refreshing 0003 or 0004, compare
    the pinned commit with the pull request's current head.
  - After a rebuild, compare the SONAME, exported symbols, and file list with
    Arch's package. Only the HTML docs may be missing.
  - `check()` runs no tests, because upstream's `BUILD_TESTING` option is off by
    default and this recipe doesn't turn it on. To run the project's suite,
    build with `BUILD_TESTING=ON` and point `OPJ_DATA_ROOT` at a checkout of
    [`uclouvain/openjpeg-data`](https://github.com/uclouvain/openjpeg-data).
    Some images are damaged on purpose, so run it without network access and
    away from your home directory. Run it on plain 2.5.4 too, and compare.

## Build And Install

```bash
makepkg --verifysource
makepkg -si
```
