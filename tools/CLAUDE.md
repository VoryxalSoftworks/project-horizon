# tools

- `workbot/` and `governance/` enforce the contribution rules (Tier 3: they are maintainer-owned).
- Tests (workbot, `check.py`, repository layout): `py -m pytest -q tools`. Governance scripts take `--dry-run`; run it and show the output before any real run, which changes GitHub.
