# Security Policy

## Supported Versions

Steward is currently in the design and implementation-plan phase; no runtime release is published yet. Security support will be listed here once versions are released.

## Reporting a Vulnerability

**Do NOT open a public GitHub issue for security vulnerabilities.**

Instead, please:

1. Use [GitHub Security Advisories](https://github.com/omagents/steward/security/advisories/new) to report privately
2. Or email: **security@omagents.dev**
3. Include:
   - Description of the vulnerability
   - Steps to reproduce
   - Affected commit or version
   - Potential impact
   - Suggested fix (if any)

## Response Timeline

| Severity | First Response | Fix Target |
|----------|---------------|------------|
| Critical | 24 hours | 7 days |
| High | 48 hours | 30 days |
| Medium | 72 hours | 90 days |
| Low | 1 week | Next release |

## Scope

**In scope:**

- Steward daemon code, provider adapters, Publisher, storage, and CLI
- Worker sandbox and egress/model proxy isolation contracts
- Prompt, log, artifact, and outbound content sanitization
- Authorization and trust-boundary checks for issue labels, branches, forks, heads, and reviews
- Configuration/secret handling and documentation security guidance

**Not in scope:**

- GitHub, Gitea, GitLab, Pi, Podman, or other third-party runtimes (report to their respective maintainers)
- Target repository CI configuration or third-party CI runners
- Vulnerabilities requiring prior compromise of the host OS account running Steward

## Disclosure

We follow responsible disclosure. Once a fix is released, we will publish a
GitHub Security Advisory with credit to the reporter (unless they prefer to
remain anonymous).
