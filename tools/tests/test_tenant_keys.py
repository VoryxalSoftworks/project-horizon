"""Who may use and create tenants' KMS keys (08-multi-tenancy-and-security §6), read from the Terraform text, and the
key names the runtimes are given. `terraform validate` checks the syntax; nothing here needs terraform."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "infra/terraform/modules/aws-environment"
TENANT_KEYS = (MODULE / "tenant_keys.tf").read_text(encoding="utf-8")
PASSWORDS = (MODULE / "clickhouse_passwords.tf").read_text(encoding="utf-8")
MAKERS = {"operator", "migrations"}  # the jobs that create tenants or prepare their stores
SEAL = {"kms:GenerateDataKey"}
USE = SEAL | {"kms:Decrypt"}
# What each runtime's role may do with tenant keys (08 §4.3). The gateway starts workflows and opens no payload:
# backend/tests/migrations/test_ingestion_gateway.py shows that a start unwraps no data key. The job that runs
# `admin projection-redrive` does the same: test_projection_retention.py, beside it.
ROLES = {"api": USE, "workers": USE, "audit_worker": USE, "gateway": SEAL, "redrive": SEAL}
# Each set of actions: the list of its roles, their statement in a key's own policy, and their IAM policy.
GRANTS = [
    pytest.param(USE, "tenant_key_users", "RuntimesUseTheKeyForItsTenant", "tenant_keys_use", id="use"),
    pytest.param(SEAL, "tenant_key_sealers", "SealersSealForItsTenant", "tenant_keys_seal", id="seal"),
]
# Those that use a key; the last is the lake's (test_lake_keys.py).
RUNTIMES = {"RuntimesUseTheKeyForItsTenant", "SealersSealForItsTenant", "S3UsesTheKeyUnderItsTenantsPrefix"}
AWS_ENVIRONMENTS = ("dev", "staging", "production")


def block(text: str, header: str) -> str:
    """The body of the block that starts with `header`."""
    start = text.index(header + " {") + len(header) + 2
    depth, at = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(text[at], 0)
        at += 1
    return text[start : at - 1]


def statements(document: str) -> dict[str, str]:
    """The statements of a policy document by sid."""
    body = block(TENANT_KEYS, f'data "aws_iam_policy_document" "{document}"')
    found = {}
    for part in body.split("  statement {")[1:]:
        sid = re.search(r'sid\s+= "(\w+)"', part)
        assert sid
        found[sid.group(1)] = part
    return found


def actions(statement: str) -> set[str]:
    listed = re.search(r"\bactions\s*= \[(.*?)\]", statement, re.DOTALL)
    assert listed
    return set(re.findall(r'"([^"]+)"', listed.group(1)))


def conditions(statement: str) -> dict[str, tuple[str, str]]:
    """Condition key → (operator, values)."""
    found = re.findall(r'condition \{\s*test\s*= "([^"]+)"[^\n]*\s*variable\s*= "([^"]+)"\s*values\s*= (.+)', statement)
    assert len(found) == statement.count("condition {")
    return {variable: (test, values) for test, variable, values in found}


@pytest.mark.parametrize(("allowed", "roles", "statement", "policy"), GRANTS)
def test_a_role_gets_exactly_its_actions_on_this_environments_tenant_keys(
    allowed: set[str], roles: str, statement: str, policy: str
) -> None:
    [granted] = statements(policy).values()

    assert actions(granted) == allowed
    assert conditions(granted) == {
        "kms:RequestAlias": ("StringLike", "[local.tenant_key_aliases]"),
        "kms:EncryptionContext:horizon:key_ref": ("StringLike", "[local.tenant_key_aliases]"),
        # Another environment's tag is refused; a tag KMS has not applied yet passes.
        "aws:ResourceTag/horizon:environment": ("StringEqualsIfExists", "[var.environment]"),
    }


@pytest.mark.parametrize(("allowed", "roles", "statement", "policy"), GRANTS)
def test_a_keys_own_policy_lets_the_named_roles_use_it_for_its_tenant_only(
    allowed: set[str], roles: str, statement: str, policy: str
) -> None:
    granted = statements("tenant_key")[statement]

    assert actions(granted) == allowed
    assert conditions(granted) == {
        "aws:PrincipalArn": ("ArnEquals", f"local.{roles}"),
        "kms:EncryptionContext:horizon:key_ref": ("StringEquals", "[local.tenant_key_pattern]"),
    }


def test_each_runtimes_role_is_in_the_list_of_what_it_may_do() -> None:
    declared = block((MODULE / "variables.tf").read_text(encoding="utf-8"), 'variable "tenant_key_roles"')
    fields = re.search(r"type = object\(\{(.*?)\}\)", declared, re.DOTALL)

    assert fields and set(re.findall(r"^\s+(\w+)\s+=", fields.group(1), re.MULTILINE)) == set(ROLES)
    for allowed, roles in ((USE, "tenant_key_users"), (SEAL, "tenant_key_sealers")):
        [listed] = re.findall(
            rf"^  {roles}\s+= var\.tenant_key_roles == null \? \[\] : (.+)$", TENANT_KEYS, re.MULTILINE
        )
        named = re.findall(r"var\.tenant_key_roles\.(\w+)", listed)
        assert sorted(named) == sorted(role for role, may in ROLES.items() if may == allowed)


def test_the_roles_are_single_roles_and_each_that_only_seals_is_its_own() -> None:
    """`ArnEquals` matches wildcards, and a role in both lists would open payloads for the gateway or the re-drive."""
    declared = block((MODULE / "variables.tf").read_text(encoding="utf-8"), 'variable "tenant_key_roles"')
    arn = re.search(r'can\(regex\("([^"]+)", arn\)\)', declared)

    assert arn and declared.count("validation {") == 2
    for one in ("horizon-dev-gateway", "path/horizon-dev-worker_x"):
        assert re.search(arn.group(1), f"arn:aws:iam::123456789012:role/{one}")
    for refused in ("role/*", "role/horizon-?", "root", "user/someone", "role/"):
        assert not re.search(arn.group(1), f"arn:aws:iam::123456789012:{refused}"), refused
    checked = re.search(r"for arn in concat\((.+)\) :", declared)
    assert checked and set(re.findall(r"var\.tenant_key_roles\.(\w+)", checked.group(1))) == set(ROLES)
    # The gateway's is none of the runtimes that open payloads, and the re-drive's is none of all the others.
    for role, others in (("gateway", set(ROLES) - {"gateway", "redrive"}), ("redrive", set(ROLES) - {"redrive"})):
        refused_in = re.search(rf"!contains\(concat\((.+)\), var\.tenant_key_roles\.{role}\)", declared)
        assert refused_in and set(re.findall(r"var\.tenant_key_roles\.(\w+)", refused_in.group(1))) == others
    assert "length(var.tenant_key_roles.workers) > 0" in declared


def test_no_key_can_be_made_before_the_roles_are_named() -> None:
    """A key keeps the policy it was made with, and the operator job that makes it needs this output."""
    outputs = (MODULE / "outputs.tf").read_text(encoding="utf-8")
    declared = block((MODULE / "variables.tf").read_text(encoding="utf-8"), 'variable "tenant_key_roles"')

    policy = "var.tenant_key_roles == null ? null : data.aws_iam_policy_document.tenant_key.json"
    assert re.search(rf"value\s+= {re.escape(policy)}\n", block(outputs, 'output "tenant_key_policy"'))
    assert re.search(r"^  default = null$", declared, re.MULTILINE) and "optional(" not in declared


@pytest.mark.parametrize("document", ["tenant_key", "tenant_keys_provision"])
def test_nobody_else_can_use_a_key(document: str) -> None:
    others = {sid: text for sid, text in statements(document).items() if sid not in RUNTIMES}
    using = re.compile(r"kms:(\*|.*Encrypt.*|Decrypt|GenerateDataKey.*|CreateGrant|GenerateMac|Sign)")

    assert others
    for sid, statement in others.items():
        assert not [action for action in actions(statement) if using.fullmatch(action)], sid


def test_the_provisioner_reaches_only_tagged_keys_and_tenant_aliases_and_deletes_none() -> None:
    found = statements("tenant_keys_provision")

    assert set(found) == {"CreateTaggedKeys", "TagTheKeysItCreates", "FinishAndCheckTenantKeys", "NameTenantKeys"}
    assert conditions(found["CreateTaggedKeys"]).keys() == {"aws:RequestTag/horizon:environment"}
    # A tag KMS has not applied yet passes; another environment's, or a key of Terraform's, does not.
    assert conditions(found["FinishAndCheckTenantKeys"]) == {
        "aws:ResourceTag/horizon:environment": ("StringEqualsIfExists", "[var.environment]"),
        "aws:ResourceTag/managed_by": ("Null", '["true"]'),
    }
    tagging = conditions(found["TagTheKeysItCreates"])  # a key that has tags already is somebody's: never this one's
    assert tagging["aws:ResourceTag/horizon:environment"] == ("Null", '["true"]')
    assert tagging["aws:ResourceTag/managed_by"] == ("Null", '["true"]')
    assert "${local.tenant_key_aliases}" in found["NameTenantKeys"]
    assert not {
        "kms:PutKeyPolicy",
        "kms:ScheduleKeyDeletion",
        "kms:UpdateAlias",
        "kms:DeleteAlias",
        "kms:UntagResource",
    } & set().union(*(actions(statement) for statement in found.values()))


def test_the_provisioner_creates_keys_and_uses_none() -> None:
    """The always-on process that creates tenants (ADR-0031) has the operator job's policy, and is in no key's policy."""
    granted = set().union(*(actions(statement) for statement in statements("tenant_keys_provision").values()))
    assert granted == {
        "kms:CreateAlias",
        "kms:CreateKey",
        "kms:DescribeKey",
        "kms:EnableKeyRotation",
        "kms:ListResourceTags",
        "kms:TagResource",
    }

    assert "clickhouse_password_roles" not in TENANT_KEYS  # the lists of those that use keys take nobody from there
    described = re.search(r'description = "Create tenant keys, and use none: ([^"]+)"', TENANT_KEYS)
    assert described and "the provisioner" in described.group(1)


def test_a_role_that_creates_keys_is_none_that_uses_them() -> None:
    """Terraform refuses the plan: a key keeps the policy it was made with, so a mistake would stay."""
    makers = re.search(r"tenant_makers = var\.clickhouse_password_roles == null \? \[\] : \[(.*?)\]", PASSWORDS, re.DOTALL)
    assert makers and set(re.findall(r"clickhouse_password_roles\.(\w+)", makers.group(1))) == MAKERS

    check = block(block(PASSWORDS, 'resource "aws_kms_key" "clickhouse_passwords"'), "precondition")
    users = "concat(local.tenant_key_users, local.tenant_key_sealers, local.tenant_key_lake)"
    assert f"condition     = length(setintersection(local.tenant_key_strangers, {users})) == 0" in check
    # Not skipped in silence while the roles that create keys are not named.
    named = "(var.clickhouse_password_roles != null && var.provisioner_role != null)"
    assert f"condition     = var.tenant_key_roles == null || {named}" in PASSWORDS
    strangers = "concat(local.tenant_makers, var.provisioner_role == null ? [] : [var.provisioner_role])"
    assert f"tenant_key_strangers = {strangers}" in PASSWORDS
    lists = re.findall(r"^  (tenant_key_\w+)\s+= var\.tenant_key_roles == null", TENANT_KEYS, re.MULTILINE)
    assert sorted(re.findall(r"local\.(tenant_key_\w+)", users)) == sorted(lists)  # every list of the keys' policy


def test_only_named_roles_make_the_macs_of_clickhouse_passwords() -> None:
    """Whoever makes them can sign in as any tenant's ClickHouse user."""
    document, key = PASSWORDS.split('resource "aws_kms_key" "clickhouse_passwords"')
    account, named = document.split('dynamic "statement" {')

    assert not re.search(r"kms:(\*|\w*Mac)\b", account)
    assert actions(named) == {"kms:GenerateMac"}
    assert re.findall(r"identifiers = (.+)", named) == ["local.clickhouse_password_makers"]
    assert conditions(named) == {"kms:MacAlgorithm": ("StringEquals", '["HMAC_SHA_256"]')}
    assert 'key_usage                = "GENERATE_VERIFY_MAC"' in key and 'customer_master_key_spec = "HMAC_256"' in key

    declared = block((MODULE / "variables.tf").read_text(encoding="utf-8"), 'variable "clickhouse_password_roles"')
    fields = re.search(r"type = object\(\{(.*?)\}\)", declared, re.DOTALL)
    assert fields and set(re.findall(r"^\s+(\w+)\s+=", fields.group(1), re.MULTILINE)) == {"api", "workers"} | MAKERS
    # All of them are in the key's policy, and each is one role, without wildcards.
    listed = re.search(r"clickhouse_password_makers = (.+?\n  \)\))", PASSWORDS, re.DOTALL)
    assert listed and set(re.findall(r"clickhouse_password_roles\.(\w+)", listed.group(1))) == {"api", "workers"}
    assert "local.tenant_makers" in listed.group(1)
    checked = re.search(r"for arn in concat\((.+)\) :", declared)
    assert checked and set(re.findall(r"clickhouse_password_roles\.(\w+)", checked.group(1))) == {"api", "workers"} | MAKERS
    assert re.search(r"^  default = null$", declared, re.MULTILINE) and "optional(" not in declared


def test_the_provisioner_makes_no_clickhouse_password() -> None:
    """The process that creates tenants reads none of them (#608)."""
    document, _ = PASSWORDS.split('resource "aws_kms_key" "clickhouse_passwords"')
    makers = document[document.index("clickhouse_password_makers =") : document.index('data "aws_iam_policy_document"')]
    assert "provisioner_role" not in makers and "strangers" not in makers
    refused = '!contains(local.clickhouse_password_makers, coalesce(var.provisioner_role, "none"))'
    assert f"condition     = var.provisioner_role == null || {refused}" in PASSWORDS
    for environment in ("dev", "staging", "production"):
        text = (MODULE.parents[1] / "envs" / environment / "main.tf").read_text(encoding="utf-8")
        assert re.search(r"^  provisioner_role += +var\.provisioner_role$", text, re.MULTILINE)


def test_the_alias_of_the_password_key_is_not_a_tenants() -> None:
    """A tenant's alias would let the policies on tenants' keys reach it."""
    assert re.findall(r'name\s+= "(alias/[^"]+)"', PASSWORDS) == ["alias/${local.name}-clickhouse"]


def test_the_grant_key_lets_an_issuer_make_macs_and_a_verifier_check_them() -> None:
    """The re-drive job issues the grant of the workflow it starts, so its role is an issuer (08 §4.3)."""
    grants = (MODULE / "grants.tf").read_text(encoding="utf-8")
    account, *runtimes = grants.split('dynamic "statement" {')

    assert not re.search(r"kms:(\*|\w*Mac)\b", account)
    for statement, action, roles in zip(
        runtimes, ("GenerateMac", "VerifyMac"), ("tenant_grant_issuers", "tenant_grant_verifiers"), strict=True
    ):
        assert actions(statement) == {f"kms:{action}"}
        assert re.findall(r"identifiers = (.+)", statement) == [f"var.{roles}"]
        assert conditions(statement) == {"kms:MacAlgorithm": ("StringEquals", '["HMAC_SHA_256"]')}


def test_the_grant_keys_alias_is_not_a_tenants() -> None:
    grants = (MODULE / "grants.tf").read_text(encoding="utf-8")
    alias = re.search(r'name\s+= "alias/\$\{local\.name\}-tenant-(\w+)"', grants)
    wildcard = re.search(
        r'tenant_key_aliases = replace\(local\.tenant_key_pattern, "\{tenant_id\}", "([?-]+)"\)', TENANT_KEYS
    )

    assert alias and wildcard
    assert [len(part) for part in wildcard.group(1).split("-")] == [8, 4, 4, 4, 12]  # a UUID's
    assert len(alias.group(1)) != len(wildcard.group(1))


@pytest.mark.parametrize("environment", AWS_ENVIRONMENTS)
def test_the_runtimes_are_given_the_name_terraform_gives_the_keys(environment: str) -> None:
    assert 'tenant_key_pattern = "alias/${local.name}-tenant-{tenant_id}"' in TENANT_KEYS
    assert 'name = "horizon-${var.environment}"' in (MODULE / "main.tf").read_text(encoding="utf-8")
    main = (ROOT / f"infra/terraform/envs/{environment}/main.tf").read_text(encoding="utf-8")

    assert re.search(rf'environment\s+= "{environment}"\n', main)
    assert re.search(r"tenant_key_roles\s+= var.tenant_key_roles", main)
    assert "clickhouse_password_roles = var.clickhouse_password_roles" in main
    for output in ("clickhouse_key", "tenant_key_pattern", "tenant_grant_key", "tenant_key_policy", "tenant_keys_policy_arns"):
        assert f"module.environment.{output}" in block(main, f'output "{output}"')
    for role in ("api", "worker"):
        values = (ROOT / f"infra/environments/{environment}/{role}.values.yaml").read_text(encoding="utf-8")
        assert re.findall(r'^  tenantKeyPattern: "(.+)"$', values, re.MULTILINE) == [
            f"alias/horizon-{environment}-tenant-{{tenant_id}}"
        ]


def test_the_plan_key_only_signs_and_only_for_its_signers() -> None:
    plans = (MODULE / "agent_plans.tf").read_text(encoding="utf-8")
    values = (ROOT / "infra/helm/horizon/charts/api/values.yaml").read_text(encoding="utf-8")

    assert 'customer_master_key_spec = "ECC_NIST_P256"' in plans and 'key_usage                = "SIGN_VERIFY"' in plans
    assert re.findall(r"identifiers = (var\.\w+)", plans) == ["var.agent_plan_signers"] * 2
    account = plans.split("dynamic ")[0]
    assert not {"kms:Sign", "kms:GetPublicKey", "kms:*"} & set(re.findall(r'"(kms:[\w*]+)"', account))
    assert 'name          = "alias/${local.name}-agent-plans"' in plans  # no tenant's: those are `-tenant-<uuid>`
    assert re.search(r'^planKey: ""$', values, re.MULTILINE)
    for chart in (ROOT / "infra/helm/horizon/charts").iterdir():
        if chart.name != "api":  # the gateway above all
            assert not any("PLAN_KEY" in one.read_text(encoding="utf-8") for one in chart.rglob("*.yaml"))
