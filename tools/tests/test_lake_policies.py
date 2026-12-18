"""infra/lake is the one definition of lake access and retention; the local stack and both clouds read it."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAKE = ROOT / "infra/lake"
CLASSES = {"uploads", "raw", "curated", "features", "outputs", "exports"}


def statements(runtime: str) -> list[dict[str, object]]:
    return list(json.loads((LAKE / "policies" / f"{runtime}.json").read_text(encoding="utf-8"))["Statement"])


def object_prefixes(runtime: str, action: str) -> set[str]:
    found = set()
    for statement in statements(runtime):
        if action in statement["Action"]:  # type: ignore[operator]
            for resource in statement["Resource"]:  # type: ignore[union-attr]
                m = re.fullmatch(r"arn:aws:s3:::\$\{bucket\}/tenant=\*/(\w+)/\*", resource)
                if m:
                    found.add(m.group(1))
    return found


def test_every_object_grant_is_under_a_tenant_data_class() -> None:
    for runtime in ("api", "worker"):
        for statement in statements(runtime):
            assert statement["Effect"] == "Allow"
            for resource in statement["Resource"]:  # type: ignore[union-attr]
                assert resource == "arn:aws:s3:::${bucket}" or re.fullmatch(
                    r"arn:aws:s3:::\$\{bucket\}/tenant=\*/(" + "|".join(CLASSES) + r")/\*", resource
                ), (runtime, resource)
            assert not any("*" in a and a != "s3:*" for a in statement["Action"]), "no wildcard actions"  # type: ignore[union-attr]
            assert "s3:*" not in statement["Action"]  # type: ignore[operator]


def test_the_api_writes_uploads_and_reads_exports() -> None:
    assert object_prefixes("api", "s3:PutObject") == {"uploads"}
    assert object_prefixes("api", "s3:GetObject") == {"exports"}
    assert object_prefixes("api", "s3:DeleteObject") == set()


def test_the_worker_reaches_every_data_class_and_lists_only_tenant_prefixes() -> None:
    for action in ("s3:GetObject", "s3:PutObject"):
        assert object_prefixes("worker", action) == CLASSES
    listing = [s for s in statements("worker") if "s3:ListBucket" in s["Action"]]  # type: ignore[operator]
    assert listing and all(s["Condition"] == {"StringLike": {"s3:prefix": ["tenant=*/*"]}} for s in listing)


def test_retention_covers_the_classes_that_expire() -> None:
    spec = json.loads((LAKE / "retention.json").read_text(encoding="utf-8"))
    assert set(spec["classes"]) <= CLASSES
    assert spec["classes"]["raw"] == {"infrequent_access_after_days": 395, "delete_after_days": 1095}
    assert spec["classes"]["uploads"]["delete_after_days"] == 30
    assert spec["classes"]["exports"]["delete_after_days"] == 7


def test_both_clouds_read_the_same_definitions() -> None:
    for module in ("aws-environment", "oci-compact-environment"):
        text = (ROOT / f"infra/terraform/modules/{module}/lake.tf").read_text(encoding="utf-8")
        assert '"${path.module}/../../../lake/retention.json"' in text, module
        assert '"${path.module}/../../../lake/policies/${' in text, module
        assert 'toset(["api", "worker"])' in text, module
    assert {p.stem for p in (LAKE / "policies").glob("*.json")} == {"api", "worker", "audit"}


def test_bucket_names_follow_the_naming_rule() -> None:
    for module in ("aws-environment", "oci-compact-environment"):
        text = (ROOT / f"infra/terraform/modules/{module}/lake.tf").read_text(encoding="utf-8")
        assert re.search(r'lake_bucket\s+= "horizon-lake-\$\{var\.environment\}-\$\{', text), module


# The audit bucket (08 §10; issue #213): its own bucket, written once by the audit worker.


def test_the_audit_worker_writes_and_reads_digests_and_deletes_nothing() -> None:
    granted = {action for statement in statements("audit") for action in statement["Action"]}  # type: ignore[union-attr]
    assert granted == {
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:ListBucketVersions",
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:GetObjectRetention",
        "s3:PutObject",
        "s3:PutObjectRetention",
    }
    for statement in statements("audit"):
        assert statement["Effect"] == "Allow"
        for resource in statement["Resource"]:  # type: ignore[union-attr]
            assert resource in {"arn:aws:s3:::${bucket}", "arn:aws:s3:::${bucket}/audit/tenant=*"}
        if "s3:ListBucket" in statement["Action"]:  # type: ignore[operator]
            assert statement["Condition"] == {"StringLike": {"s3:prefix": ["audit/tenant=*"]}}
        if "s3:PutObject" in statement["Action"]:  # type: ignore[operator]
            assert statement["Condition"] == {  # a put without a compliance lock is refused
                "StringEquals": {"s3:object-lock-mode": "COMPLIANCE"},
                "Null": {"s3:object-lock-retain-until-date": "false"},
            }


def test_both_clouds_lock_the_audit_bucket() -> None:
    aws = (ROOT / "infra/terraform/modules/aws-environment/audit.tf").read_text(encoding="utf-8")
    assert "object_lock_enabled = true" in aws
    assert re.search(r'mode\s+= "COMPLIANCE"', aws)
    assert '"${path.module}/../../../lake/policies/audit.json"' in aws
    oci = (ROOT / "infra/terraform/modules/oci-compact-environment/audit.tf").read_text(encoding="utf-8")
    assert "retention_rules" in oci and "time_rule_locked" in oci
    assert "OBJECT_OVERWRITE" not in oci and "OBJECT_DELETE" not in oci
    assert 'versioning     = "Disabled"' in oci  # OCI refuses retention rules on a versioned bucket
    for text in (aws, oci):
        assert re.search(r'audit_bucket\s+= "horizon-audit-\$\{var\.environment\}-\$\{', text)
