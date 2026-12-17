Reviewers: rate harm against Critical assets; a precondition outside Threat model or under an Accepted risks line (on the surface it names) is low-likelihood and trips no blocker gate, still reported.

# Project profile — lklimek/claudash

Read by AI reviewers and raters (claudius `severity` skill, `system-rating.md` § Project profile). Every claim below is a maintainer decision of 2026-12-17; nothing is measured. Paths are relative to the repo root. Change this file only through a reviewed PR.

**Project type:** tooling/CLI
- `skills/**`, `scripts/**`, `.claude-plugin/**` → agent tooling for Dash Platform and Core developers (Claude Code skills and Python helper scripts). Run by one developer on their own machine. Not a service, not an end-user product. Source: maintainer decision 2026-12-17.
- `lexicon/**` → generated reference tables for the skills; correctness of the content matters. Source: maintainer decision 2026-12-17.
- `.github/**` → CI tooling for this repo. Source: maintainer decision 2026-12-17.
- `README.md`, `AGENTS.md`, `CLAUDE.md` → documentation: content errors matter, tool edge cases do not.

**System & scale:** one developer, one machine, one or a few concurrent agent sessions; no shared server. Scripts that talk to the Dash testnet faucet or explorers move testnet funds only. Source: maintainer decision 2026-12-17.

**Threat model** (source: maintainer decision 2026-12-17):
- In: accidents (wrong network or address, repeating a payout request, wrong target of a destructive command).
- In: concurrent sessions or agents of the same user colliding (shared state, parallel faucet requests).
- In: malformed or unexpected input from external services (testnet faucet, explorers, GitHub API): the script fails loudly, not silently, and never repeats a request that may already have paid.
- Out: a hostile process of the same OS user.
- Out: other local users and physical access.
- Out: a hostile but legitimate external service (faucet, GitHub API, explorers), beyond failing loudly on unexpected answers.

**Critical assets** (most important first; source: maintainer decision 2026-12-17):
1. User secrets and credentials (API keys, tokens) never reaching logs, reports, commits or third parties.
2. User data and repositories.
3. Correctness of tool output (addresses, amounts, transaction ids, exit codes).
4. Convenience.

**Accepted risks** (source: maintainer decision 2026-12-17; each applies to the whole repository):
- AR1 Hardening against a hostile process of the same OS user.
- AR2 Other local users and physical access.
- AR3 A hostile but legitimate external service beyond failing loudly: adversarial HTTP framing, malicious faucet or explorer answers that pass format checks.

**Anchors:**
- Declined: custom HTTP parser, watchdog threads and signal and pipe hardening in a faucet request script (maintainer decision 2026-12-17: standard library client, check status, fields and id format, fail loudly).
