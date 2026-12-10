# Infrastructure as code

| Path | What | Applied by |
|---|---|---|
| `bootstrap/` | State bucket, lock table, GitHub OIDC provider, per-environment deploy and infra roles | A cloud administrator, once per AWS account |
| `modules/environment/` | VPC and EKS for one environment | Through `envs/*` |
| `envs/{dev,staging,production}/` | One root module per environment | `.github/workflows/infra-<env>.yml` via the `infra-<env>` GitHub environment |

No cloud keys are stored in GitHub. Workflows get short-lived AWS credentials through OIDC, and each IAM role trusts exactly one GitHub environment of this repository.

## First-time setup (cloud-devops)

1. With administrator credentials for the Horizon AWS account:
   ```bash
   cd infra/terraform/bootstrap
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

3. Run **infra-staging** from the Actions tab. When it succeeds (apply + cluster smoke check), close the staging infrastructure work item: its completion evidence is that workflow run.
