# Security policy

## Reporting a vulnerability

Please report suspected security vulnerabilities **privately** through GitHub's
[private vulnerability reporting](https://github.com/Sphexi/payette/security/advisories/new) rather
than opening a public issue. Reports are acknowledged as promptly as possible, and a fix and
disclosure timeline will be coordinated with you.

Please do not disclose undisclosed vulnerabilities in public issues, pull requests, or discussions.

## Security model

Payette is a local, single-user Windows desktop application. It runs no server, exposes no network
service, and moves no money. Its security rests on two boundaries:

1. **The Windows user account** is the fundamental trust boundary.
2. On top of that, the operator's data is stored in an **encrypted vault** (`payette.paydb`,
   whole-file AES-256-GCM-SIV) unlocked by an **Argon2id**-derived master password. There is **no
   password-recovery mechanism by design** — a forgotten master password means the vault cannot be
   decrypted.

Sensitive fields (SIN, date of birth, banking details) are treated as PII: they are never written to
logs, and are emitted only into the specific artifact they belong in (T4/ROE for the SIN, the EFT
file for banking details).

## Areas of particular interest

- Weaknesses in the vault encryption or in the Argon2id key derivation.
- PII leaking into logs, crash output, or temporary files.
- Failure to securely wipe the decrypted working copy when the vault is closed or the app exits.
