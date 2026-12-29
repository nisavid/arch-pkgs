# Open WebUI household fixtures

This folder mixes unmodified Open WebUI source with files written for this
repository. The two are under different licences.

## Upstream licences

[`LICENSE`](LICENSE), [`LICENSE_HISTORY`](LICENSE_HISTORY), and
[`LICENSE_NOTICE`](LICENSE_NOTICE) are byte-for-byte copies from Open WebUI
0.11.0, 0.11.4, and 0.14.3, whose licence files are identical. They cover:

- the `open-webui-0.11.0-pristine-*`, `open-webui-0.11.4-pristine-*`, and
  `open-webui-0.14.3-pristine-*` files, including the contents of the archives;
  and
- the upstream lines quoted in `0001-open-webui-0.11-measurement-uds.patch`,
  `0005-require-qualified-reranking-0.11.4.patch`,
  `0006-enforce-session-epoch-0.11.4.patch`, and
  `0007-keep-rag-credentials-external-0.11.4.patch`.

An archive that carries its own licence files is covered by those files, not by
the copies here.

## This repository's licence

These are under the [MIT licence](../../../LICENSE) at the repository root:

- `provider.py`;
- `open-webui-0.11.0-session-epoch.py`;
- `open-webui-0.11.4-rag-gate.py`;
- the lines that `0001-open-webui-0.11-measurement-uds.patch`,
  `0005-require-qualified-reranking-0.11.4.patch`,
  `0006-enforce-session-epoch-0.11.4.patch`, and
  `0007-keep-rag-credentials-external-0.11.4.patch` add; and
- this README.
