# AGENTS.md

This repo is a personal Arch packaging workspace. Treat it as a packaging and policy repo first.

Your job is not to make a package build once. Your job is to leave behind package files, service assets, and documentation that a fresh agent can inspect and update without chat history.

## Repo shape

- Keep packages under `packages/<name>/`.
- Keep each package self-contained with the files needed to build it: `PKGBUILD`, `.SRCINFO`, patches, service files, config files, and short package-local notes when helpful.
- Keep the retired ChatGPT fallback out of the active package tree and catalog.
  Preserve only the exact public evidence and retirement notes under
  `docs/maintainers/`; do not recreate a recipe or ingest helper.
- Prefer repository-relative documentation over chat-only explanations.

## Rules

- Never commit private filesystem paths, private hostnames, private network addresses, machine-specific IDs, tokens, or keys.
- Prefer stable packaged defaults over host-specific runtime state.
- When packaging services, install service assets and defaults, but do not commit local secrets or environment overrides.
- When adding or updating packages, regenerate `.SRCINFO`.
- Validate package changes with fresh evidence before claiming success.
- Use Conventional Commits for all commits.
- Pull requests are squash-merged and the pull request title becomes the commit
  subject, so write it as a Conventional Commit. Sign off every commit in a
  pull request; see `CONTRIBUTING.md`.

## Package maintenance expectations

- For the package-change workflow and discovery sequence, use `.agents/skills/maintaining-arch-packages/`.
- For repository-wide or multi-lane refreshes, dormant refresh re-entry,
  accepted-only publication, or controlled production deployment, use
  `.agents/skills/orchestrating-arch-package-refreshes/` before package-lane
  work.
- When adding a new maintained package or changing a package baseline, follow
  `docs/policies/reference-packages.md` before writing local package files.
- Review upstream release notes and installation docs before changing package behavior.
- Follow Arch naming and layout conventions where practical, especially for Python packages and `systemd` assets.
- Keep one-off installation guidance simple for now: build and install directly from the package directory with `makepkg -si`.
- When a package change also changes install or service behavior, document the operator command needed to use it.
- When packaging software with telemetry or other outbound reporting, prefer privacy-respecting defaults that remain easy for users to understand and choose in the normal UX. Favor discoverable, reversible consent flows that fit upstream architecture and could plausibly be upstreamed, rather than packaging-only opt-ins hidden in docs, patches, or environment variables.

## Verification

Before claiming a package update is complete, run the relevant checks for the changed package:

- `makepkg --verifysource`
- `makepkg -f` or `makepkg -si`
- inspect package contents when install payload changed

## Scripts

- Prefer Zsh for repo helper scripts unless Bash or POSIX `sh` is explicitly required.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues, via the `gh` CLI. Maps use native
sub-issues, `wayfinder:*` ticket labels, and a `destination:*` label; new maps
carry execution through deployment by default. See
`docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage labels, verbatim: `needs-triage`, `needs-info`,
`ready-for-agent`, `ready-for-human`, `wontfix`. See
`docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` and `docs/adr/` at the repo root, created lazily.
See `docs/agents/domain.md`.
