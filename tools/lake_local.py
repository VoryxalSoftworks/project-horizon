"""Create the local lake on the MinIO of the local stack: `make up` runs it, and so do the integration tests.

- The bucket `HORIZON_S3_BUCKET`, versioned and encrypted at rest (MinIO's KMS key from compose), with no
  bucket policy, so anonymous requests are refused.
- The lifecycle of infra/lake/retention.json on the `horizon-class` tag, as far as MinIO takes it (`lifecycle`).
- One user per runtime with its infra/lake/policies/<runtime>.json, so each process reaches only its
  prefixes (08-multi-tenancy-and-security §4.3), and `horizon-benchmark` for the benchmark harness, which reads
  only benchmarks/public/. Credentials: horizon.core.settings.local_lake_credentials.
- The audit bucket (`LOCAL_AUDIT_BUCKET`), made with Object Lock and versioned, whose only user is the audit
  worker's (infra/lake/policies/audit.json): it writes each sealed day's digest once and can delete nothing
  (08 §10). Its default retention is one day in compliance mode, so a volume reset still empties it.

Idempotent. Only for a store on this machine: it refuses any other endpoint.

    uv run --project backend tools/lake_local.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.exceptions import ClientError
from minio.credentials import StaticProvider
from minio.error import MinioAdminException
from minio.minioadmin import MinioAdmin

from horizon.core.db_roles import ADMIN, API, AUDITOR, INGEST, OFFBOARD, WORKER
from horizon.core.lake import CLASS_TAG
from horizon.core.settings import (
    LOCAL_AUDIT_BUCKET,
    LOCAL_BENCHMARK_LAKE_USER,
    LOCAL_LAKE_USERS,
    Settings,
    load_settings,
    local_lake_credentials,
    local_lake_user_credentials,
)

LAKE = Path(__file__).resolve().parents[1] / "infra/lake"
RUNTIMES = {"api": API, "worker": WORKER, "gateway": INGEST, "offboard": OFFBOARD}  # policy file → database role
AUDIT_DEFAULT_RETENTION_DAYS = 1  # locally; deployed, the audit log's retention (02-data-platform §6)
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def retention() -> dict[str, Any]:
    return dict(json.loads((LAKE / "retention.json").read_text(encoding="utf-8")))


def lifecycle(*, minio: bool) -> dict[str, Any]:
    """infra/lake/retention.json as an S3 lifecycle configuration (the shape AWS and MinIO take).

    MinIO takes neither the infrequent-access transition (no tier locally) nor the incomplete-upload rule:
    it drops stale multipart uploads itself, after 24 hours (`api.stale_uploads_expiry`).
    """
    spec = retention()
    rules: list[dict[str, Any]] = []
    for data_class, rule in sorted(spec["classes"].items()):
        entry: dict[str, Any] = {
            "ID": f"class-{data_class}",
            "Status": "Enabled",
            "Filter": {"Tag": {"Key": CLASS_TAG, "Value": data_class}},
            "Expiration": {"Days": rule["delete_after_days"]},
        }
        if not minio and "infrequent_access_after_days" in rule:
            entry["Transitions"] = [{"Days": rule["infrequent_access_after_days"], "StorageClass": "GLACIER_IR"}]
        rules.append(entry)
    every: dict[str, Any] = {
        "ID": "every-object",
        "Status": "Enabled",
        "Filter": {"Prefix": ""},
        "NoncurrentVersionExpiration": {"NoncurrentDays": spec["noncurrent_version_after_days"]},
        "Expiration": {"ExpiredObjectDeleteMarker": True},  # a delete marker left alone once its versions expire
    }
    if not minio:
        every["AbortIncompleteMultipartUpload"] = {
            "DaysAfterInitiation": spec["incomplete_multipart_upload_after_days"]
        }
    rules.append(every)
    return {"Rules": rules}


def policy(runtime: str, bucket: str) -> dict[str, Any]:
    text = (LAKE / "policies" / f"{runtime}.json").read_text(encoding="utf-8")
    return dict(json.loads(text.replace("${bucket}", bucket)))


def bootstrap(settings: Settings) -> None:
    endpoint = urlsplit(settings.s3_endpoint or "")
    if not settings.is_local or endpoint.hostname not in _LOOPBACK or settings.s3_bucket is None:
        raise SystemExit("the local lake is created only on this machine's MinIO, in a local environment")
    bucket = settings.s3_bucket
    root = local_lake_credentials(ADMIN)
    assert root is not None
    root_user, root_secret = root
    s3 = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=root_user,
        aws_secret_access_key=root_secret,
    )
    try:
        s3.create_bucket(Bucket=bucket)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
            raise
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_bucket_lifecycle_configuration(Bucket=bucket, LifecycleConfiguration=lifecycle(minio=True))  # type: ignore[arg-type]
    s3.delete_bucket_policy(Bucket=bucket)  # no anonymous access

    admin = MinioAdmin(
        endpoint=endpoint.netloc, credentials=StaticProvider(root_user, root_secret), secure=endpoint.scheme == "https"
    )
    users = {f"horizon-lake-{runtime}": local_lake_credentials(role) for runtime, role in RUNTIMES.items()}
    users["horizon-lake-benchmark"] = local_lake_user_credentials(LOCAL_BENCHMARK_LAKE_USER)
    for name, credentials in users.items():
        _user(admin, name, credentials, policy(name.removeprefix("horizon-lake-"), bucket))
    _audit_bucket(s3)
    _user(
        admin, "horizon-certificate", local_lake_credentials(OFFBOARD), policy("certificate", LOCAL_AUDIT_BUCKET)
    )
    _user(admin, "horizon-lake-audit", local_lake_credentials(AUDITOR), policy("audit", LOCAL_AUDIT_BUCKET))


def _audit_bucket(s3: Any) -> None:
    """Object Lock can be enabled only when a bucket is made, so an older bucket without it is refused."""
    try:
        s3.create_bucket(Bucket=LOCAL_AUDIT_BUCKET, ObjectLockEnabledForBucket=True)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
            raise
    try:
        s3.put_object_lock_configuration(
            Bucket=LOCAL_AUDIT_BUCKET,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": AUDIT_DEFAULT_RETENTION_DAYS}},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "InvalidBucketState":
            raise SystemExit(f"{LOCAL_AUDIT_BUCKET} was made without Object Lock: remove it, then run this again")
        raise
    s3.put_bucket_encryption(
        Bucket=LOCAL_AUDIT_BUCKET,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.delete_bucket_policy(Bucket=LOCAL_AUDIT_BUCKET)  # no anonymous access


def _user(admin: MinioAdmin, name: str, credentials: tuple[str, str] | None, document: dict[str, Any]) -> None:
    assert credentials is not None
    user, secret = credentials
    admin.policy_add(name, policy=document)
    admin.user_add(user, secret)
    try:
        admin.attach_policy([name], user=user)
    except MinioAdminException as exc:
        if "already" not in str(exc).lower():  # attaching twice is refused; the policy is in place
            raise


def main() -> int:
    settings = load_settings(local_database_role=ADMIN)
    bootstrap(settings)
    users = sorted([*LOCAL_LAKE_USERS.values(), LOCAL_BENCHMARK_LAKE_USER])
    print(f"lake ready: buckets {settings.s3_bucket} and {LOCAL_AUDIT_BUCKET}, users {', '.join(users)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
