# Infrastructure as code

Horizon runs on two **hosting substrates** behind one platform contract ([hosting substrates](../../docs/01-architecture/13-hosting-substrates-and-sandbox.md), [ADR-0017](../../docs/02-adr/0017-zero-cost-sandbox-on-a-portable-platform-contract.md)):

| Substrate | Environments | Cost |
|---|---|---|
| `oci-compact`: one OKE Basic cluster on OCI Always Free, data services in-cluster | `sandbox` | US$ 0 (quota-enforced) |
| `aws-managed`: EKS + managed data services | `dev`, `staging`, `production` | See [infrastructure §7](../../docs/01-architecture/11-infrastructure.md#7-cost-model) |

| Path | What | Applied by |
|---|---|---|
| `bootstrap/oci/` | Compartment `horizon-sandbox`, Always-Free-only quota, budget alert, state bucket, CI users per GitHub environment | A tenancy administrator, once |
| `bootstrap/aws/` | State bucket, lock table, GitHub OIDC provider, per-environment deploy and infra roles | An AWS administrator, once, when AWS is adopted |
| `modules/oci-compact-environment/` | VCN, OKE Basic cluster, A1 node pool, buckets, vault | Through `envs/sandbox` |
| `modules/aws-environment/` | VPC and EKS for one environment | Through `envs/{dev,staging,production}` |
| `envs/<env>/` | One root module per environment | `.github/workflows/infra-<env>.yml`, via the `infra-<env>` GitHub environment |

Every workflow authenticates as an identity that only one GitHub environment can use, and every environment is restricted to `main`.
- **AWS:** short-lived OIDC credentials; no cloud keys are stored in GitHub.
- **OCI:** an API signing key per GitHub environment, because there is no OIDC trust yet. This is accepted debt, tracked as `p1-sandbox-oidc`.

## Sandbox first-time setup (cloud-devops)

**0. Account.** Create the OCI tenancy with **São Paulo (`sa-saopaulo-1`) as home region**. Always Free capacity only exists in the home region, and the home region cannot be changed later. Then upgrade the tenancy to **Pay As You Go**. This removes idle reclamation of Always Free instances, and spend stays at zero because of the quota applied in step 2. Install Terraform ≥ 1.12 and the OCI CLI, and run `oci setup config` with your administrator user.

> **No company registration (CNPJ) yet?** In Brazil, Oracle's sign-up requires a CNPJ for a *Corporate* account. Never enter someone else's CNPJ or an invented one: billing details must be accurate, or Oracle can close the account.
> - If the form offers an *Individual* customer type, a founder may sign up with their CPF. Treat that tenancy as disposable: when the CNPJ exists, create the company tenancy, run steps 1–5 there, and delete the personal one. That takes under an hour and moves no data, because `sandbox` holds only synthetic data and everything else is code.
> - Otherwise, create the tenancy once the CNPJ is issued. Until then, work that needs no cloud (local stack, platform contract) proceeds locally, and `p0-oci-bootstrap` is released with that reason.
> - Either way: use an email the company will keep, turn on MFA, and add a second founder as an administrator.

**1. CI key pairs**, generated on your machine. Only the public halves go to Terraform.

```powershell
openssl genrsa -out $HOME\.oci\horizon-gha-deploy-sandbox.pem 2048
openssl rsa -in $HOME\.oci\horizon-gha-deploy-sandbox.pem -pubout -out $HOME\.oci\horizon-gha-deploy-sandbox.pub.pem
openssl genrsa -out $HOME\.oci\horizon-gha-infra-sandbox.pem 2048
openssl rsa -in $HOME\.oci\horizon-gha-infra-sandbox.pem -pubout -out $HOME\.oci\horizon-gha-infra-sandbox.pub.pem
```

**2. Bootstrap.** Copy `bootstrap/oci/sandbox.example.tfvars` to `terraform.tfvars` and fill it in, then:

```powershell
cd infra/terraform/bootstrap/oci
terraform init
terraform apply
terraform output -json
```

When it succeeds, move this bootstrap state into the bucket it created. Add `backend "oci" { bucket = "horizon-tfstate", namespace = "<state_namespace>", key = "horizon/bootstrap/terraform.tfstate" }`, then run `terraform init -migrate-state`.

**3. GitHub environment variables.** None of these are secrets.

| GitHub environment | Variable | Value (bootstrap output) |
|---|---|---|
| `sandbox`, `infra-sandbox` | `OCI_TENANCY_OCID`, `OCI_REGION` | `tenancy_ocid`, `region` |
| `sandbox` | `OCI_USER_OCID`, `OCI_KEY_FINGERPRINT` | `ci_user_ocids.deploy`, `ci_key_fingerprints.deploy` |
| `infra-sandbox` | `OCI_USER_OCID`, `OCI_KEY_FINGERPRINT` | `ci_user_ocids.infra`, `ci_key_fingerprints.infra` |
| `infra-sandbox` | `OCI_COMPARTMENT_OCID`, `TF_STATE_BUCKET`, `OCI_NAMESPACE` | `compartment_ocid`, `state_bucket`, `state_namespace` |
| `infra-sandbox` | `OCI_DEPLOY_USER_OCID` | `ci_user_ocids.deploy` (bound to namespace `horizon` by the infra run) |
| `sandbox` | `OKE_CLUSTER_ID` | `cluster_id` output of the first **infra-sandbox** run |

**4. GitHub environment secrets.** You set these yourself. Piping the file, or typing at the prompt `gh` shows, keeps the value out of shell history.

```powershell
Get-Content $HOME\.oci\horizon-gha-deploy-sandbox.pem -Raw | gh secret set OCI_API_PRIVATE_KEY --env sandbox -R VoryxalSoftworks/project-horizon
Get-Content $HOME\.oci\horizon-gha-infra-sandbox.pem -Raw | gh secret set OCI_API_PRIVATE_KEY --env infra-sandbox -R VoryxalSoftworks/project-horizon
gh secret set GHCR_PULL_TOKEN --env sandbox -R VoryxalSoftworks/project-horizon
```

Then delete the private `.pem` files from your machine, or keep them in a password manager. Rotate both keys every 90 days: add the new public key, update the secret, then delete the old key.

**5. Provision.** Run **infra-sandbox** from the Actions tab. It runs terraform apply, waits for nodes Ready, then creates the `horizon` namespace and the deploy user's role binding. A successful run is the completion evidence for `p0-infra-sandbox`. Set `OKE_CLUSTER_ID` from its output. From then on, every merge to `main` deploys to `sandbox`.

## AWS first-time setup (when a graduation trigger fires)

See [hosting substrates §7](../../docs/01-architecture/13-hosting-substrates-and-sandbox.md#7-graduation-from-sandbox-to-aws) for when.

1. With administrator credentials for the Horizon AWS account:
   ```bash
   cd infra/terraform/bootstrap/aws
   terraform init && terraform apply
   ```
   Then move the bootstrap state into the bucket it created (`terraform init -migrate-state` with an `s3` backend block).
2. Record the outputs as GitHub **environment variables** (not secrets; they are not sensitive):

   | GitHub environment | Variable | Value |
   |---|---|---|
   | `infra-<env>` | `AWS_INFRA_ROLE_ARN` | `infra_role_arns[<env>]` |
   | `infra-<env>`, `<env>` | `TF_STATE_BUCKET`, `TF_LOCK_TABLE` | bootstrap outputs |
   | `<env>` | `AWS_DEPLOY_ROLE_ARN` | `deploy_role_arns[<env>]` |
   | `<env>` | `EKS_CLUSTER` | `horizon-<env>` |

3. Run **infra-dev** and **infra-staging** from the Actions tab. Each successful run (apply + cluster smoke check) is the completion evidence for its infrastructure work item.
4. An org admin sets the repository variable `HORIZON_AWS_DELIVERY` to `enabled`. From the next merge, the deploy chain is `sandbox → dev → staging`.
5. Once the workload roles exist, and before the first tenant, name them in `tenant_key_roles`, `clickhouse_password_roles` and `provisioner_role` of the environment, in one change, and apply again: until then no tenant can be created, and nothing signs in to ClickHouse ([workers §2](../../docs/04-operations/workers.md#2-the-secret-of-each-worker), [the provisioner §3](../../docs/04-operations/provisioner.md#3-turn-it-on-in-an-environment)).
