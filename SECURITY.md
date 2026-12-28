# Security Policy

Local Harness is an open-source local-first AI desktop agent (AGPL-3.0). This policy covers security vulnerabilities in the application, its sandbox, extension isolation, updater, audit log and session import/export.

## Supported versions

Security fixes target the latest builds on the `main` (stable) and `beta` branches. Older releases may not receive backports. Please reproduce issues on the latest available build before reporting.

## Reporting a vulnerability

**Do not open a public Issue, Discussion or Pull Request containing vulnerability details or exploit code.**

Please report privately through GitHub's Private Vulnerability Reporting:

https://github.com/H8rjgcwy74-lgtm/LocalHarness/security/advisories/new

If that form is unavailable, open a minimal public issue asking for a private channel — without including any vulnerability details — and wait for a reply.

Please include:

- Affected version or commit, operating system and installation method
- A clear description of the impact and required preconditions
- Step-by-step reproduction instructions and a minimal proof of concept
- Whether the issue requires a specific setting, model, MCP/DSH plugin or sandbox mode
- Any suggested fix or mitigation, if you have one

Remove real API keys, credentials, `.env` contents, personal data and unrelated local files from reports and logs.

## In scope

Examples of issues we consider security vulnerabilities:

- Escaping or bypassing the exec sandbox: macOS/Linux strict/narrow sandbox, Windows AppContainer, or the restricted-token fallback
- Bypassing permission switches, keyword/source gates, blocked folders or confirmation dialogs
- Reading or writing protected paths such as `.env`, audit/session/log data, application source or audit state outside the documented boundaries
- Exposing secrets through error messages, logs, task output, audit records or crash reports
- Breaking audit-chain integrity: hash/HMAC verification, SQLite mirror consistency, external anchor, legacy backfill or anomaly acceptance
- Updater or cleanup issues: archive/tree verification bypass, path traversal, unsafe rollback, arbitrary file replacement
- Session import/export issues: unsafe archive parsing, path traversal, unintended file overwrite or unintended execution of imported content
- MCP/DSH isolation issues: sandbox mode bypass, environment scrubbing bypass, confirmation bypass or unsafe input-schema handling
- Privilege escalation, arbitrary code execution or persistent data exposure caused by Local Harness itself

## Out of scope

The following are documented design boundaries or user-controlled behavior, unless they lead to a concrete boundary bypass:

- Prompt injection that stays within the tools, permissions and sandbox the user approved
- User-approved commands, scripts or file operations running with the user's intended permissions
- Third-party models, TTS/media backends, MCP servers or DSH plugins behaving maliciously without a Local Harness boundary bypass
- Vulnerabilities in upstream dependencies that do not affect Local Harness (please report those upstream)
- Feature requests, general bugs, compatibility questions and license questions

See the README and release notes for the full security model and known limitations.

## Disclosure and response

This is a volunteer-maintained project. Reports are handled on a best-effort basis; no fixed response time or bug bounty is offered. Please allow reasonable time to investigate and release a fix before publicly disclosing the issue. Credit can be given in the advisory or release notes if requested.
