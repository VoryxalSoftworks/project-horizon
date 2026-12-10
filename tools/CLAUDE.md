# tools

- `workbot/` and `governance/` enforce the contribution rules (Tier 3: they are maintainer-owned).
- Workbot tests: `py -m pytest -q tools/workbot`. Governance scripts take `--dry-run`; run it and show the output before any real run, which changes GitHub.
