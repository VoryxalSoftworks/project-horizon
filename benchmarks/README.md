# Benchmarks

The forecasting benchmark suite: `datasets.toml` lists every dataset with its source, frozen split and a SHA-256 of its data. Data is never committed: synthetic datasets are regenerated from their profile and seed, and public datasets live in object storage.

```bash
make bench                          # or: uv run --project backend python -m horizon.benchmarks run synthetic-default
make bench DATASET=synthetic-tiny   # the CI sample
```

How the harness works, what each result records and how to compare two commits: [development workflow, "Benchmarks"](../docs/03-engineering/development-workflow.md#benchmarks).

## Public datasets

`m5-ca1-weekly` is one store of the [M5 Forecasting Accuracy](https://doi.org/10.5281/zenodo.12636070) data (Walmart unit sales, CC BY 4.0): store `CA_1`, 3 049 items, daily sales summed to Monday weeks, the last 13 weeks as the test window. Credit the source when you publish a result. `m5-weekly` is all ten stores, 30 490 series, prepared with `--store ALL`: it has enough groups of series to judge the coverage of their ranges. The harness downloads it from the configured bucket into `--data-dir` once, checks it against the pinned `sha256` and stops on a mismatch.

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

The harness reads the lake as the benchmark identity (`infra/lake/policies/benchmark.json`): it may read only `benchmarks/public/` (and list it, except on OCI, see below), never write, and never reach a tenant prefix. Locally that is the stack's `horizon-benchmark` user, which `make up` creates. Elsewhere it reads the same prefix from the environment's lake bucket with that environment's benchmark key, set in `HORIZON_S3_ACCESS_KEY` and `HORIZON_S3_SECRET_KEY`. The `uri` names the local stack's bucket; the pinned `sha256`, not the bucket name, decides whether the files are the right ones.

### On sandbox

Terraform creates the benchmark identity with the rest of the lake (`modules/oci-compact-environment`: the user and group `horizon-sandbox-lake-benchmark`). These steps are done by hand with an operator's OCI access, and nothing they print is committed:

1. Create a Customer Secret Key for the benchmark user (OCI console or `oci iam customer-secret-key create`), and keep it outside the repository.
2. Upload the files built in step 2 above with an operator identity, since the benchmark identity cannot write:
   `oci os object bulk-upload --bucket-name horizon-lake-sandbox-sa-saopaulo-1 --src-dir ~/m5-ca1-weekly --object-prefix benchmarks/public/m5-ca1-weekly/`
3. Run the harness against the sandbox lake with the benchmark key:

```bash
HORIZON_ENVIRONMENT=sandbox \
HORIZON_S3_ENDPOINT=https://<namespace>.compat.objectstorage.sa-saopaulo-1.oraclecloud.com \
HORIZON_S3_REGION=sa-saopaulo-1 HORIZON_S3_BUCKET=horizon-lake-sandbox-sa-saopaulo-1 \
HORIZON_S3_ACCESS_KEY=<key id> HORIZON_S3_SECRET_KEY=<secret> \
  make bench DATASET=m5-ca1-weekly
```

The run downloads the files, checks them against the pinned `sha256` and stops on a mismatch, the same check as locally. The benchmark user has no listing on OCI (a bucket-wide listing would show tenant ids), so a missing file is refused as access denied rather than reported as missing.

`prepare-m5` writes the same bytes for the same input files: rows are sorted and prices are averaged in whole cents. The CSV formatting comes from polars, so a polars upgrade in `backend/uv.lock` can change the bytes; if `prepare-m5` then prints another sha256, re-upload and update the manifest.
