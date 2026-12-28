# Lake access and lifecycle

These files are the one definition of who reaches which lake prefixes, and how long data stays. Every substrate reads them, so they cannot drift.

| File | What | Read by |
|---|---|---|
| `policies/api.json`, `policies/worker.json`, `policies/benchmark.json` | Each runtime's access, in the S3 policy language, and the benchmark harness's read of `benchmarks/public/`. `${bucket}` is the lake bucket. | `tools/lake_local.py` (MinIO users), `modules/aws-environment` (IAM policies). `modules/oci-compact-environment` writes the same prefixes as OCI policy statements, and a test compares them. |
| `policies/offboard.json` | The job that erases a closed tenant: list and delete the objects of tenants. It reads none and may not remove an old version, which the lifecycle does. | As above |
| `policies/certificate.json` | The same job's access to the audit bucket: write a certificate once with its lock, and read it. `${bucket}` is the audit bucket. | As `policies/audit.json` |
| `policies/audit.json` | The audit worker's access to its own audit bucket (not the lake): write each day's digest once with its retention, read it back, delete nothing. `${bucket}` is the audit bucket. | `tools/lake_local.py` (the bucket, made with Object Lock, and its MinIO user), `modules/aws-environment/audit.tf` (IAM policy). `modules/oci-compact-environment/audit.tf` writes the same as OCI statements, and a test checks both. |
| `retention.json` | Lifecycle by data class. Objects carry the tag `horizon-class`. `audit_digests` is the audit bucket's rule, applied in the clouds only (both `audit.tf`). | `tools/lake_local.py` (MinIO, without the infrequent-access transition: MinIO has no tier locally), `modules/aws-environment` (S3 lifecycle on the tag), `modules/oci-compact-environment` (lifecycle on `tenant=*/<class>/*` name patterns). |

**Before a certificate of erasure on OCI:** check on a real bucket that a delete marker goes once its versions are gone. AWS and MinIO have a rule for it (`expired_object_delete_marker`), the OCI lifecycle has none here, and `tenant-certify` refuses while one is left.

**Keys on AWS.** `modules/aws-environment/lake.tf` also reads from these files where each runtime may use tenants' KMS keys: to write where it has `s3:PutObject` under `tenant=*/`, and to read where it has `s3:GetObject`. A prefix added here is added there with it.

The layout and the data classes are in [02-data-platform §3](../../docs/01-architecture/02-data-platform.md#3-lake-layout), and the access matrix is in [08-multi-tenancy-and-security §4.3](../../docs/01-architecture/08-multi-tenancy-and-security.md).
