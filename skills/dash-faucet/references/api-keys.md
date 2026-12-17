# API-key payouts

Use `POST https://faucet.thepasta.org/api/core-faucet` with `Authorization: Bearer dfk_…`. This is the operator-supported testnet path for automation/CI; no CAPTCHA token is needed. Check `/api/status` first: require `status: "ok"`, `network: "testnet"`, and `apiKeysEnabled: true`.

## Configure a key

Users with a `@dash.org` account can sign in at [the key portal](https://faucet.dashhq.org/keys) to create a `trusted` key. Admins can issue service or `mn` keys. The plaintext is shown once. Let the user complete sign-in/key creation; never ask them to paste the key into chat.

Send keyed payouts with `scripts/faucet-request.py` only; it uses a configured key by default (no CAPTCHA). Key sources: `DASH_FAUCET_KEY` (empty = unset), else `~/.config/dash-faucet/api-key` (one `dfk_` + 43 chars line, exactly mode `0600`, owned by you, not a symlink; the file is read on POSIX only, elsewhere only the variable counts). No key configured (variable unset/empty, file missing) = the CAP proof-of-work path. Any other key or file problem (format, mode, unreadable) is exit `2`: never a CAP fallback. The key goes only into the one payout POST header to the primary faucet and is never printed; keyed output has fixed messages, validated fields (`txid`, `amount`, `keyId`, integer `retryAfter`) and `auth`, never server text. Never put the key in arguments, URLs, files in the repo, PRs, issues or chat, and never export it to other commands.

## Choose the amount

| Tier | Request | Limits |
|---|---|---|
| `trusted` | Optional `amount` in DASH; omission uses `coreFaucetAmount` | Up to live `keyMaxPerRequest` (default 5000 tDASH); an operator may set a per-key daily cap |
| `mn` | Omit `amount`; exactly 1000 tDASH in one collateral output | One payout per rolling 24 hours by default; operator-configurable |

Pass `--amount` only after confirming the key's tier, and omit it for `mn` keys: the script cannot know the tier (the server enforces it; a wrong `amount` is a `400`). Request only what the user needs. Keys skip CAPTCHA, edge/per-IP limits, the public daily budget and per-address replay. Every successful keyed request pays again, even to the same address. The faucet's reserve still applies; no amount of retries overrides it.

## Interpret the result

The script maps these to exit codes: `200` = `0`, `400`/`401`/`429` = `3`, any `5xx` or network error = `4`.

1. `200`: inspect `txid`, `amount`, `address`, `network`, `keyId`, and `dryRun` if present. Verify the transaction using the main skill's explorer/node instructions; `dryRun: true` means no broadcast.
2. `401`: unknown, expired or revoked key; stop and ask the user to replace it through the portal. Never reveal the key or fall back to CAPTCHA.
3. `400`: invalid address/amount, including an `amount` supplied with an `mn` key; report it, without automatic resubmission.
4. `429`: the key's own allowance is exhausted; stop and honor `retryAfter` / `Retry-After`. Do not rotate keys or use the public route to evade it.
5. Any `5xx` (including a JSON `503` for reserve/insufficient balance, unavailable providers or a fragmented wallet; `No coin large enough` with `Retry-After` means maintenance is merging coins), an ambiguous broadcast, timeout or connection failure on the payout POST may already have paid. Report any `Retry-After`; do not automatically retry. Never repeat it or switch addresses/faucets; check the address on-chain first. Key payouts have no per-address replay protection.

The main skill's no-retry rules apply to every keyed request.

Source: [Worker API keys](https://github.com/PastaPastaPasta/dash-faucet-cf#api-keys).
