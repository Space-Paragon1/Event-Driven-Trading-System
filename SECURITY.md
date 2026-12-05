# Security

## Supported versions

Fixes go into the latest release. Older releases are not patched.

## Reporting a vulnerability

Please report it privately through GitHub: on the repository's **Security** tab, choose
**Report a vulnerability**. Do not open a public issue, pull request or discussion for it.

Include what you found, how to reproduce it, and what an attacker could do with it. You
should hear back within a week. Once a fix is released, the advisory is published with
credit to you, unless you would rather not be named.

## What is in scope

- **Secrets.** Alpaca keys and the alert webhook URL are read from the environment and must
  never be written to logs, the run store, alerts, error messages or the Docker image.
- **The paper trader.** Anything that makes it place orders it should not, ignore its risk
  limits, or run against a live (not paper) account without being configured to.
- **Untrusted input.** Config files, CSV data and stored runs that make the program execute
  code, or read or write files it should not.
- **The container.** Escaping its unprivileged user, or a compose setup that exposes more
  than it needs to.

Trading losses, strategies that do not work, and inaccurate data from third parties are not
security issues; please open a normal issue for those.
