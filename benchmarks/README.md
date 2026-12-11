# Benchmarks

The forecasting benchmark suite: `datasets.toml` lists every dataset with its source, frozen split and a SHA-256 of its data. Data is never committed: synthetic datasets are regenerated from their profile and seed, and public datasets live in object storage.

```bash
make bench                          # or: uv run --project backend python -m horizon.benchmarks run synthetic-default
make bench DATASET=synthetic-tiny   # the CI sample
```

How the harness works, what each result records and how to compare two commits: [development workflow, "Benchmarks"](../docs/03-engineering/development-workflow.md#benchmarks).
