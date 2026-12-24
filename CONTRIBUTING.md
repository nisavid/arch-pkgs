# Contributing

## Sign-off

Every commit in a pull request carries a `Signed-off-by` trailer:

```text
Signed-off-by: Your Name <you@example.com>
```

The trailer certifies the
[Developer Certificate of Origin](https://developercertificate.org/) for that
commit. Add it with `git commit -s`; the name and email come from your Git
configuration. Commits made in this repository through GitHub's web editor get
it from the repository's web sign-off setting. A fork follows its own setting:
turn it on there, or add the trailer to the commit message yourself.

The squash commit on `main` needs no sign-off of its own. The sign-offs on the
pull request's commits are the record.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/) for commit
  messages.
- Pull requests are squash-merged; no other merge method is enabled. The pull
  request title becomes the commit subject on `main`, so write it as a
  Conventional Commit. The squash commit body is blank except for any trailers
  GitHub adds; whoever merges passes no commit body of their own.

## Agent instructions

Instructions for coding agents live in [`AGENTS.md`](AGENTS.md).
