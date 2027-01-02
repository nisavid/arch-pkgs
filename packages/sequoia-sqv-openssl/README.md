# sequoia-sqv-openssl

[`sqv`](https://gitlab.com/sequoia-pgp/sequoia-sqv) 1.6.0, Sequoia's OpenPGP
signature checker, built with the OpenSSL backend. With OpenSSL 3.5 or later,
that backend supports the post-quantum signature algorithms in RFC 9980, such as
ML-DSA-65+Ed25519.

The package is for testing and isn't qualified yet.

It installs the program as `/usr/lib/sequoia-sqv-openssl/sqv` and puts nothing in
`/usr/bin`, so it sits beside Arch's `sequoia-sqv`. Call it by its full path:

```bash
/usr/lib/sequoia-sqv-openssl/sqv --keyring=CERT --signature-file=SIG FILE
```

## Maintenance Baseline

- `authoritative_reference`: upstream's signed tag
  [`v1.6.0`](https://gitlab.com/sequoia-pgp/sequoia-sqv/-/tags/v1.6.0), with its
  own `Cargo.lock`.
- `advisory_references`: Arch's
  [`sequoia-sqv` 1.6.0-1 recipe](https://gitlab.archlinux.org/archlinux/packaging/packages/sequoia-sqv/-/blob/a305d2a3a0c8c060ee8dc71ac9fb1b26d77f243f/PKGBUILD),
  which this recipe starts from, and Arch's
  [`sequoia-sq` recipe](https://gitlab.archlinux.org/archlinux/packaging/packages/sequoia-sq),
  which also uses the OpenSSL backend.
- `divergence_notes`: build with `crypto-openssl` instead of `crypto-nettle`;
  install the program under `/usr/lib/sequoia-sqv-openssl`, without the shell
  completions and without the `sequoia` group; install upstream's `LICENSE.txt`
  and not its `README.md`; set `options=('!debug')`, so that no separate debug
  package is built; pin the commit and the locked `sequoia-openpgp` version;
  accept only the key that signed this tag; fail if upstream's post-quantum tests
  are skipped; use the license that upstream declares, `LGPL-2.0-or-later`. The
  source isn't patched.
- `update_notes`: update `_commit`, `_openpgp_version`, the signing key, the
  checksums, and the "Pinned Identity" table below together; regenerate
  `.SRCINFO`; let the package workflow build and check the result. When Arch
  moves to another OpenSSL major version, also update the two places in the
  workflow that name version 4: `libcrypto.so=4-64` and `using OpenSSL 4.`.
  The workflow can build the same version more than once, so a file is identified
  by its SHA-256. A published file is never replaced: a new published build gets a
  new `pkgrel`. Retire the package when Arch ships an `sqv` that checks
  ML-DSA-65+Ed25519 signatures.

## Pinned Identity

| Input | Accepted identity |
| --- | --- |
| Version | `1.6.0` |
| Annotated tag object | `b62df97ef129211f373731fe685f75a7bc31442e` |
| Resolved commit | `0bc2624d4871e4f23725c5fede7d1b177220e170` |
| Tag signing key | `8F17777118A33DDA9BA48E62AACB3243630052D9` |
| `sequoia-openpgp` in `Cargo.lock` | `2.6.0` |

`makepkg` checks the tag's signature against that key and the source against the
checksums, which are the ones in Arch's recipe. `prepare()` stops if the commit
or the `sequoia-openpgp` version is different. Cargo checks every dependency
against `Cargo.lock`.

## Build And Check

The
[package workflow](../../.github/workflows/sequoia-sqv-openssl-package.yml) builds
the package in an Arch container when the package or the workflow changes. It
also:

- computes the source checksums and checks the tag's signature;
- runs upstream's tests;
- checks that the package has only the program and its license, and no metadata
  that ties it to another package;
- finds the libraries that the program links, and compares the packages that own
  them with the package's dependencies;
- installs the package beside Arch's `sequoia-sqv`;
- makes throwaway keys with `sq`, then checks that the packaged program accepts
  an ML-DSA-65+Ed25519 signature, refuses it after the signed file changes, and
  accepts an ordinary Ed25519 signature.

The run keeps the package file, its SHA-256, and the build information for 90
days.
