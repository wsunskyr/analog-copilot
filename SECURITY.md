# Security policy

## Scope

The service and benchmark fixtures are intended for local, sandboxed
development.  Open-source smoke checks do not grant access to remote design
hosts, private repositories, credentials, or process data.

## Reporting a vulnerability

Do not open a public issue containing an exploit, credential, private process
file, or an unpublished design.  Send a minimal private report through the
project maintainer's approved security channel.  Include the affected commit,
the smallest safe reproduction, observed impact, and whether any data was
exposed.  Redact tokens, hostnames, paths, and customer information.

If no private channel is configured for a local checkout, stop at a local
reproduction and ask the project owner to provide one.  Do not transmit the
report through a benchmark adapter or a model endpoint.

## Credentials and private process data

- Keep credentials in the local environment or a user-owned secret store.  Do
  not place them in JSON fixtures, logs, screenshots, test output, or commits.
- Treat process archives, model decks, encrypted payloads, layout databases,
  and files covered by a non-public agreement as restricted data.  They must
  remain outside this open-source tree.
- Run smoke tests with temporary directories and fixture tokens.  Review
  `git diff --stat`, `git status --short`, and `scripts/compliance-check --check`
  before publishing a branch.
- Keep benchmark commands offline unless a user explicitly chooses an external
  adapter and understands its data boundary.  The reference suite never sends
  task content over the network.

## Response process

The maintainer will acknowledge a private report, reproduce it in an isolated
checkout, identify the affected range, and coordinate a fix and disclosure
time.  Reports that include restricted files should be replaced with a
sanitized reproduction before any public discussion.
