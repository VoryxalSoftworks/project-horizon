"""infra/lake is the one definition of lake access and retention; the local stack and both clouds read it."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAKE = ROOT / "infra/lake"
CLASSES = {"uploads", "raw", "curated", "features", "outputs", "exports"}
MODELS = "arn:aws:s3:::${bucket}/models/*"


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


def test_every_object_grant_is_under_a_tenant_data_class_or_reads_model_weights() -> None:
    for runtime in ("api", "worker", "gateway"):
        for statement in statements(runtime):
            assert statement["Effect"] == "Allow"
            for resource in statement["Resource"]:  # type: ignore[union-attr]
                if resource == MODELS:  # public weights, the same for every tenant: read only
                    assert (runtime, statement["Action"]) == ("worker", ["s3:GetObject"])
                    continue
                assert resource == "arn:aws:s3:::${bucket}" or re.fullmatch(
                    r"arn:aws:s3:::\$\{bucket\}/tenant=\*/(" + "|".join(CLASSES) + r")/\*", resource
                ), (runtime, resource)
            assert not any("*" in a and a != "s3:*" for a in statement["Action"]), "no wildcard actions"  # type: ignore[union-attr]
            assert "s3:*" not in statement["Action"]  # type: ignore[operator]


def test_the_api_writes_uploads_and_reads_exports() -> None:
    assert object_prefixes("api", "s3:PutObject") == {"uploads"}
    assert object_prefixes("api", "s3:GetObject") == {"exports"}
    assert object_prefixes("api", "s3:DeleteObject") == set()


def test_the_gateway_only_writes_uploads() -> None:
    assert object_prefixes("gateway", "s3:PutObject") == {"uploads"}
    for action in ("s3:GetObject", "s3:DeleteObject", "s3:ListBucket"):
        assert not any(action in s["Action"] for s in statements("gateway")), action  # type: ignore[operator]


def test_the_worker_reaches_every_data_class_and_lists_only_tenant_prefixes() -> None:
    for action in ("s3:GetObject", "s3:PutObject"):
        assert object_prefixes("worker", action) == CLASSES
    listing = [s for s in statements("worker") if "s3:ListBucket" in s["Action"]]  # type: ignore[operator]
    assert listing and all(s["Condition"] == {"StringLike": {"s3:prefix": ["tenant=*/*"]}} for s in listing)


def test_only_the_worker_reads_model_weights_and_no_runtime_writes_them() -> None:
    for runtime in ("api", "worker"):
        granted = [s for s in statements(runtime) if MODELS in s["Resource"]]  # type: ignore[operator]
        assert [s["Action"] for s in granted] == ([["s3:GetObject"]] if runtime == "worker" else [])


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
        assert 'toset(["api", "worker", "benchmark", "offboard"])' in text, module
    # The gateway's identity is local only until its deployment adds it to both clouds (#103's follow-up).
    assert {p.stem for p in (LAKE / "policies").glob("*.json")} == {"api", "worker", "benchmark", "gateway", "audit", "offboard", "certificate"}


def test_the_job_that_erases_a_tenant_reads_no_object_and_removes_no_version() -> None:
    granted = {
        (statement["Effect"], action, resource)
        for statement in statements("offboard")
        for action in statement["Action"]  # type: ignore[union-attr]
        for resource in statement["Resource"]  # type: ignore[union-attr]
    }
    assert granted == {
        ("Allow", "s3:GetBucketLocation", "arn:aws:s3:::${bucket}"),
        ("Allow", "s3:ListBucket", "arn:aws:s3:::${bucket}"),
        ("Allow", "s3:ListBucketVersions", "arn:aws:s3:::${bucket}"),
        ("Allow", "s3:ListBucketMultipartUploads", "arn:aws:s3:::${bucket}"),
        ("Allow", "s3:DeleteObject", "arn:aws:s3:::${bucket}/tenant=*/*"),
        ("Deny", "s3:DeleteObjectVersion", "arn:aws:s3:::${bucket}/*"),  # MinIO allows it with the line above
    }
    [listing] = [s for s in statements("offboard") if "s3:ListBucket" in s["Action"]]  # type: ignore[operator]
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["tenant=*/*"]}}


def test_a_certificate_is_written_under_a_lock_and_never_a_digest() -> None:
    for statement in statements("certificate"):
        assert statement["Resource"] == ["arn:aws:s3:::${bucket}/audit/tenant=*/certificate-*"]
    [write] = [s for s in statements("certificate") if "s3:PutObject" in s["Action"]]  # type: ignore[operator]
    [digests] = [s for s in statements("audit") if "s3:PutObject" in s["Action"]]  # type: ignore[operator]
    assert write["Condition"] == digests["Condition"]  # a put without a compliance lock is refused
    for module in ("aws-environment", "oci-compact-environment"):
        text = (ROOT / f"infra/terraform/modules/{module}/audit.tf").read_text(encoding="utf-8")
        assert "policies/certificate.json" in text, module


def test_the_benchmark_identity_reads_only_public_benchmarks() -> None:
    granted = {
        (action, resource)
        for statement in statements("benchmark")
        for action in statement["Action"]  # type: ignore[union-attr]
        for resource in statement["Resource"]  # type: ignore[union-attr]
    }

    assert granted == {
        ("s3:GetBucketLocation", "arn:aws:s3:::${bucket}"),
        ("s3:ListBucket", "arn:aws:s3:::${bucket}"),
        ("s3:GetObject", "arn:aws:s3:::${bucket}/benchmarks/public/*"),
    }
    assert all(statement["Effect"] == "Allow" for statement in statements("benchmark"))
    listing = [s for s in statements("benchmark") if "s3:ListBucket" in s["Action"]]  # type: ignore[operator]
    assert all(s["Condition"] == {"StringLike": {"s3:prefix": ["benchmarks/public/*"]}} for s in listing)


def test_oci_reads_public_benchmarks_by_name_prefix_and_never_lists_them() -> None:
    text = (ROOT / "infra/terraform/modules/oci-compact-environment/lake.tf").read_text(encoding="utf-8")
    # A tenant grant matches "contains /<class>/"; any other grant is the resource's own name prefix.
    assert 'startswith(path, "tenant=*/")' in text
    # OCI cannot limit listing to a prefix: only a listing of tenant prefixes becomes `inspect objects`.
    assert 'startswith(prefix, "tenant=")' in text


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


def test_digests_outlive_the_months_they_prove_in_both_clouds() -> None:
    spec = json.loads((LAKE / "retention.json").read_text(encoding="utf-8"))
    longest_lock = 5 * 366 + 31  # days, never less than five years and the month of the day
    assert spec["audit_digests"]["delete_after_days"] >= longest_lock + 300
    for module in ("aws-environment", "oci-compact-environment"):
        text = (ROOT / f"infra/terraform/modules/{module}/audit.tf").read_text(encoding="utf-8")
        assert "local.lake_retention.audit_digests.delete_after_days" in text, module
