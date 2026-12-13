# Benchmarks

The forecasting benchmark suite: `datasets.toml` lists every dataset with its source, frozen split and a SHA-256 of its data. Data is never committed: synthetic datasets are regenerated from their profile and seed, and public datasets live in object storage.

```bash
make bench                          # or: uv run --project backend python -m horizon.benchmarks run synthetic-default
make bench DATASET=synthetic-tiny   # the CI sample
```

How the harness works, what each result records and how to compare two commits: [development workflow, "Benchmarks"](../docs/03-engineering/development-workflow.md#benchmarks).

## Public datasets

`m5-ca1-weekly` is one store of the [M5 Forecasting Accuracy](https://doi.org/10.5281/zenodo.12636070) data (Walmart unit sales, CC BY 4.0): store `CA_1`, 3 049 items, daily sales summed to Monday weeks, the last 13 weeks as the test window. Credit the source when you publish a result. The harness downloads it from the configured bucket into `--data-dir` once, checks it against the pinned `sha256` and stops on a mismatch.

To place it in the local stack's bucket (`make up` first):

```bash
# 1. Download m5-forecasting-accuracy.zip from the Zenodo record above and unzip it, outside the repository
unzip m5-forecasting-accuracy.zip -d ~/m5

# 2. Build the canonical files; the printed sha256 must equal the manifest's
uv run --project backend python -m horizon.benchmarks prepare-m5 ~/m5 ~/m5-ca1-weekly --store CA_1

# 3. Copy them under the entry's prefix, as the local administrator
docker compose -f infra/docker/compose.yaml cp ~/m5-ca1-weekly minio:/tmp/m5-ca1-weekly
docker compose -f infra/docker/compose.yaml exec minio sh -c \
  'mc alias set local http://127.0.0.1:9000 horizon horizon-local && mc cp --recursive /tmp/m5-ca1-weekly/ local/horizon-lake-local/benchmarks/public/m5-ca1-weekly/'

# 4. Run it
make bench DATASET=m5-ca1-weekly
```

Locally the harness reads the bucket as the stack's administrator: the runtime identities may read only tenant prefixes. A dataset whose `uri` names another bucket than the configured one is refused.
