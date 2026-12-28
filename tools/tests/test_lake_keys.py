"""Each tenant's lake objects under the tenant's own KMS key (08-multi-tenancy-and-security §6; issue #396).

The policies are read from the Terraform text and evaluated as IAM does: a request needs an allowing statement in the
key's own policy (for an account's role: and in the role's policy), and no statement that denies it. No cloud is asked,
so this shows what the policies say, not that AWS agrees: the first check on `dev` does that (08 §6)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "infra/terraform/modules/aws-environment"
LAKE = (MODULE / "lake.tf").read_text(encoding="utf-8")
TENANT_KEYS = (MODULE / "tenant_keys.tf").read_text(encoding="utf-8")

REGION, ACCOUNT, ENVIRONMENT = "sa-east-1", "123456789012", "dev"
BUCKET = f"horizon-lake-{ENVIRONMENT}-{REGION}"
A, B = "0197a000-0000-7000-8000-00000000000a", "0197a000-0000-7000-8000-00000000000b"
S3 = f"s3.{REGION}.amazonaws.com"
WRITE, READ = "kms:GenerateDataKey", "kms:Decrypt"
LAKE_KEY, S3_KEY = "1a4e0000-lake", "53000000-aws-s3"
ROLES = {name: f"arn:aws:iam::{ACCOUNT}:role/horizon-dev-{name}" for name in ("api", "gateway", "worker", "audit")}
# What the Terraform expressions of the statements stand for.
VALUES = {
    "local.lake_s3": S3,
    "local.kms_keys": f"arn:aws:kms:{REGION}:{ACCOUNT}:key/*",
    "var.environment": ENVIRONMENT,
    "aws_s3_bucket.lake.arn": f"arn:aws:s3:::{BUCKET}",
    "aws_kms_key.lake.arn": f"arn:aws:kms:{REGION}:{ACCOUNT}:key/{LAKE_KEY}",
    "aws_kms_key.lake.key_id": LAKE_KEY,
    "aws_kms_alias.lake.name": "alias/horizon-dev-lake",
    "data.aws_kms_key.s3_managed.id": S3_KEY,
    "local.tenant_key_pattern": f"alias/horizon-{ENVIRONMENT}-tenant-{{tenant_id}}",
}
Context = Mapping[str, str]


def block(text: str, header: str) -> str:
    """The body of the block that starts with `header`."""
    start = text.index(header + " {") + len(header) + 2
    depth, at = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(text[at], 0)
        at += 1
    return text[start : at - 1]


def blocks(text: str, header: str) -> Iterator[str]:
    while f"{header} {{" in text:
        body = block(text, header)
        yield body
        text = text[text.index(f"{header} {{") + len(header) + 2 + len(body) :]


def listed(expression: str, more: Mapping[str, list[str]]) -> list[str]:
    """The strings of a Terraform list, or of a local that `more` names."""
    if expression.strip() in more:
        return more[expression.strip()]
    found = []
    for quoted, name in re.findall(r'"([^"]*)"|([a-z]\w*(?:\.\w+)+)', expression):
        found.append(re.sub(r"\$\{([^}]+)\}", lambda m: VALUES[m.group(1)], quoted) if quoted else VALUES[name])
    assert found, expression
    return found


class Statement:
    def __init__(self, body: str, more: Mapping[str, list[str]]) -> None:
        def field(name: str) -> list[str]:
            found = re.search(rf"^\s+{name}\s*= (\[.*?\])$", body, re.DOTALL | re.MULTILINE)
            assert found, name
            return listed(found.group(1), more)

        sid, effect = (re.search(rf'{name}\s+= "(\w+)"', body) for name in ("sid", "effect"))
        assert sid and effect
        self.sid, self.effect = sid.group(1), effect.group(1)
        self.actions, self.resources = field("actions"), field("resources")
        self.conditions = []
        for condition in blocks(body, "condition"):
            parts = re.search(
                r'test\s+= "([^"]+)"\s+variable\s+= "([^"]+)"\s+values\s+= (.+)', condition.strip(), re.DOTALL
            )
            assert parts
            self.conditions.append((parts.group(1), parts.group(2), listed(parts.group(3), more)))
        assert len(self.conditions) == body.count("condition {")

    def matches(self, action: str, resource: str, context: Context) -> bool:
        return (
            action in self.actions
            and any(fnmatchcase(resource, one) for one in self.resources)
            and all(met(*condition, context) for condition in self.conditions)
        )


def met(test: str, variable: str, values: list[str], context: Context) -> bool:
    held = context.get(variable)
    if test == "Null":
        return (held is None) == (values == ["true"])
    if held is None:  # an absent key fails a condition, but for the negated and the `IfExists` ones
        return test in {"StringNotEquals", "StringEqualsIfExists"}
    match test:
        case "StringEquals" | "StringEqualsIfExists":
            return held in values
        case "StringNotEquals":
            return held not in values
        case "StringLike" | "ArnEquals":
            return any(fnmatchcase(held, one) for one in values)
        case "Bool":
            return held in values
    raise AssertionError(f"this test does not know {test}")


def key_policy(tenant: str) -> list[Statement]:
    """The policy of `tenant`'s key, as the operator job makes it."""
    roles = {
        "local.tenant_key_users": [ROLES["api"], ROLES["audit"], ROLES["worker"]],
        "local.tenant_key_sealers": [ROLES["gateway"]],
        "local.tenant_key_lake": [ROLES["api"], ROLES["gateway"], ROLES["worker"]],
    }
    document = block(TENANT_KEYS, 'data "aws_iam_policy_document" "tenant_key"')
    found = [Statement(body, roles) for body in blocks(document, "statement")]
    for one in found:
        one.conditions = [
            (test, variable, [value.replace("{tenant_id}", tenant) for value in values])
            for test, variable, values in one.conditions
        ]
    return found


def lake_statements(runtime: str) -> list[dict[str, object]]:
    text = (ROOT / f"infra/lake/policies/{runtime}.json").read_text(encoding="utf-8").replace("${bucket}", BUCKET)
    found: list[dict[str, object]] = json.loads(text)["Statement"]
    return found


def tenant_paths(runtime: str, action: str) -> list[str]:
    """`local.lake_tenant_paths[runtime][action]`."""
    return [
        resource
        for statement in lake_statements(runtime)
        if statement["Effect"] == "Allow" and action in statement["Action"]  # type: ignore[operator]
        for resource in statement["Resource"]  # type: ignore[attr-defined]
        if resource.startswith(f"arn:aws:s3:::{BUCKET}/tenant=*/")
    ]


def role_policy(runtime: str) -> list[Statement]:
    """What the runtime's lake policy says of keys."""
    document = block(LAKE, 'data "aws_iam_policy_document" "lake_runtime"')
    found = []
    for body in blocks(document, "statement"):
        found.append(Statement(body, {}))
    for body in blocks(document, 'dynamic "statement"'):
        [action] = set(re.findall(r'\["(s3:\w+)"\]', body))
        if paths := tenant_paths(runtime, action):
            found.append(Statement(block(body, "content"), {"statement.value": paths}))
    return found


def through_s3(path: str, **more: str) -> dict[str, str]:
    """What KMS is told when S3 uses a key for the object at `path`."""
    return {"kms:ViaService": S3, "kms:EncryptionContext:aws:s3:arn": f"arn:aws:s3:::{BUCKET}/{path}", **more}


def may_use(runtime: str, action: str, key_of: str, context: Context) -> bool:
    """Whether `runtime` may use the key of tenant `key_of`: the key's policy and the role's both have to allow it. The
    gateway's role policy is the one `lake_runtimes` gives it once its deployment names it there."""
    key = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/{key_of}"
    asked = {
        **context,
        "aws:PrincipalArn": ROLES[runtime],
        "aws:ResourceTag/horizon:environment": ENVIRONMENT,
        "aws:ResourceTag/horizon:tenant_id": key_of,
    }
    own = any(one.effect == "Allow" and one.matches(action, key, asked) for one in key_policy(key_of))
    return own and any(one.matches(action, key, asked) for one in role_policy(runtime))


def bucket_refuses(path: str, **headers: str) -> str | None:
    """The statement of the bucket's policy that refuses a TLS write with these headers, if one does."""
    names = {
        "encryption": "s3:x-amz-server-side-encryption",
        "key": "s3:x-amz-server-side-encryption-aws-kms-key-id",
    }
    context = {"aws:SecureTransport": "true"} | {names[name]: value for name, value in headers.items()}
    document = block(LAKE, 'data "aws_iam_policy_document" "lake_bucket"')
    for body in blocks(document, "statement"):
        actions = re.sub(r'"s3:\*"', '"s3:PutObject"', body)
        one = Statement(actions, {})
        assert one.effect == "Deny"
        if one.matches("s3:PutObject", f"arn:aws:s3:::{BUCKET}/{path}", context):
            return one.sid
    return None


WRITTEN = [("api", "uploads/u/f.csv"), ("worker", "raw/sales/p.parquet"), ("worker", "exports/e/x.csv")]


@pytest.mark.parametrize(("runtime", "path"), WRITTEN)
def test_a_tenants_key_works_through_s3_for_its_own_prefix_only(runtime: str, path: str) -> None:
    own, others = through_s3(f"tenant={A}/{path}"), through_s3(f"tenant={B}/{path}")

    for action in (WRITE, READ):
        assert may_use(runtime, action, A, own)
        assert not may_use(runtime, action, A, others)  # B's object under A's key
        assert not may_use(runtime, action, B, own)
        assert not may_use(runtime, action, A, {**own, "kms:ViaService": f"ec2.{REGION}.amazonaws.com"})
        direct = {name: value for name, value in own.items() if name != "kms:ViaService"}
        assert not may_use(runtime, action, A, direct)  # a call to KMS that S3 did not make
        # With an S3 Bucket Key, KMS is told the bucket and no object.
        bucket_key = {**own, "kms:EncryptionContext:aws:s3:arn": f"arn:aws:s3:::{BUCKET}"}
        assert not may_use(runtime, action, A, bucket_key)


def test_a_write_under_another_key_is_refused() -> None:
    path = f"tenant={A}/raw/sales/part-00000.parquet"
    kms = "aws:kms"
    # What the adapter sends, by the alias, and the same key by its ARN.
    assert bucket_refuses(path, encryption=kms, key=f"alias/horizon-dev-tenant-{A}") is None
    assert bucket_refuses(path, encryption=kms, key=f"arn:aws:kms:{REGION}:{ACCOUNT}:key/{A}") is None
    # Another tenant's: KMS refuses it, whoever asks.
    for runtime in ("api", "worker"):
        assert not may_use(runtime, WRITE, B, through_s3(path))
    # What KMS would let through, or is never asked: the bucket refuses.
    assert bucket_refuses(path, encryption="AES256") == "DenyTenantObjectsWithoutKms"
    assert bucket_refuses(path, encryption="aws:kms:dsse", key=A) == "DenyTenantObjectsWithoutKms"
    assert bucket_refuses(path, encryption=kms) == "DenyTenantObjectsUnderAnUnnamedKey"
    for shared, alias in ((S3_KEY, "alias/aws/s3"), (LAKE_KEY, "alias/horizon-dev-lake")):
        for name in (shared, alias):
            for given in (name, f"arn:aws:kms:{REGION}:{ACCOUNT}:{name if name == alias else 'key/' + name}"):
                assert bucket_refuses(path, encryption=kms, key=given) == "DenyTenantObjectsUnderASharedKey", given
    # A part of an upload names no encryption, and other prefixes keep the bucket's default.
    assert bucket_refuses(path) is None
    assert bucket_refuses("models/m/1/weights.bin", encryption="AES256") is None


@pytest.mark.parametrize("runtime", ["api", "worker"])
def test_no_runtime_encrypts_under_the_environments_key(runtime: str) -> None:
    """So a write that names no encryption, which takes that key, is refused."""
    key = VALUES["aws_kms_key.lake.arn"]
    context = through_s3(f"tenant={A}/uploads/u/f.csv", **{"aws:ResourceTag/managed_by": "terraform"})
    assert not any(one.matches(WRITE, key, context) for one in role_policy(runtime))


@pytest.mark.parametrize("runtime", ["api", "worker"])
def test_the_runtimes_still_decrypt_under_the_environments_key(runtime: str) -> None:
    """Objects written before each tenant had a key, and models/. Their context is the bucket: it had a Bucket Key."""
    key = VALUES["aws_kms_key.lake.arn"]
    context = {"kms:ViaService": S3, "kms:EncryptionContext:aws:s3:arn": f"arn:aws:s3:::{BUCKET}"}
    assert any(one.matches(READ, key, context) for one in role_policy(runtime))
    assert not any(one.matches(READ, key, {}) for one in role_policy(runtime))  # through S3 only


@pytest.mark.parametrize("runtime", ["api", "worker", "gateway"])
def test_a_key_that_is_no_tenants_is_refused(runtime: str) -> None:
    """A key made by hand may let every role of the account use it: only the operator job's tag opens one."""
    key = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/by-hand"
    context = through_s3(f"tenant={A}/uploads/u/f.csv")
    tag = "aws:ResourceTag/horizon:environment"

    assert any(one.matches(WRITE, key, {**context, tag: ENVIRONMENT}) for one in role_policy(runtime))
    for tags in ({}, {tag: "production"}, {"aws:ResourceTag/managed_by": "terraform"}):
        assert not any(one.matches(WRITE, key, {**context, **tags}) for one in role_policy(runtime))


def test_each_runtime_uses_keys_only_where_its_lake_policy_reaches() -> None:
    allowed = {
        (runtime, action, area)
        for runtime in ("api", "worker", "gateway")
        for action in (WRITE, READ)
        for area in ("uploads", "raw", "curated", "features", "outputs", "exports", "other")
        if may_use(runtime, action, A, through_s3(f"tenant={A}/{area}/x"))
    }
    everywhere = ("uploads", "raw", "curated", "features", "outputs", "exports")

    assert allowed == {
        ("api", WRITE, "uploads"),
        ("api", READ, "uploads"),  # the parts of an upload; its lake policy has no GetObject there
        ("api", READ, "exports"),
        ("gateway", WRITE, "uploads"),
        ("gateway", READ, "uploads"),
        *(("worker", action, area) for action in (WRITE, READ) for area in everywhere),
    }
    for runtime in ("benchmark", "offboard"):  # neither reads nor writes a tenant's object
        assert [one.sid for one in role_policy(runtime)] == ["ReadUnderTheLakeKey"]


def test_the_gateway_still_opens_no_payload() -> None:
    """Its role may decrypt through S3, for the parts of an upload. A payload's data key is never S3's to open."""
    gateway = {"aws:PrincipalArn": ROLES["gateway"]}
    payload = {**gateway, "kms:EncryptionContext:horizon:key_ref": f"alias/horizon-dev-tenant-{A}"}
    key = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/{A}"
    policy = key_policy(A)

    assert any(one.matches(WRITE, key, payload) for one in policy)
    assert not any(one.matches(READ, key, payload) for one in policy)
    upload = {**gateway, **through_s3(f"tenant={A}/uploads/u/f.csv")}
    assert all(any(one.matches(action, key, upload) for one in policy) for action in (WRITE, READ))
    assert tenant_paths("gateway", "s3:PutObject") == [f"arn:aws:s3:::{BUCKET}/tenant=*/uploads/*"]
    assert tenant_paths("gateway", "s3:GetObject") == []


def test_the_audit_worker_and_the_redrive_reach_no_object() -> None:
    [roles] = re.findall(r"^  tenant_key_lake\s+= .+$", TENANT_KEYS, re.MULTILINE)
    assert set(re.findall(r"var\.tenant_key_roles\.(\w+)", roles)) == {"api", "gateway", "workers"}


def test_the_tenants_paths_are_read_from_the_lake_policies() -> None:
    """`tenant_paths` here follows the expression in lake.tf: an edit of one has to look at the other."""
    expression = LAKE[LAKE.index("lake_tenant_paths = {") : LAKE.index("# The account's own key for S3")]

    assert 'for action in ["s3:PutObject", "s3:GetObject"]' in expression
    assert "lake/policies/${runtime}.json" in expression
    assert 'if startswith(resource, "arn:aws:s3:::${local.lake_bucket}/tenant=*/")' in expression
    assert 'if statement.Effect == "Allow" && contains(statement.Action, action)' in expression
