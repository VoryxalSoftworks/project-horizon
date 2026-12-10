# infra

- Validate only: `terraform fmt -check -recursive`, `terraform init -backend=false && terraform validate`, `helm lint`. Never `apply`, `destroy`, or run `infra-*` / deploy workflows: a human does.
- The application depends on the platform contract, never on a substrate (13-hosting-substrates-and-sandbox §3). Every sandbox change stays inside the Always Free budgets (§5–6). Say the budget impact in the PR.
- No secret values in code, values files or outputs. Secrets come from External Secrets.
- Image versions match between `infra/docker/compose.yaml`, the sandbox data services and CI service containers.
