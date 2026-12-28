# apps/bridge-agent

Horizon's Bridge Agent: a single static Go binary that a customer runs inside their network to send data to Horizon. It connects **outbound only**, over HTTPS, to the ingestion gateway ([03 Integrations §3](../../docs/01-architecture/03-integrations.md#3-bridge-agent), [ADR-0012](../../docs/02-adr/0012-bridge-agent-in-go.md), [ADR-0022](../../docs/02-adr/0022-agent-enrolment-and-agent-ca.md)).

## Commands

| Command | Does |
|---|---|
| `horizon-agent enrol --gateway https://agents.… --code <code>` | Makes the agent's key, spends the one-time code a tenant admin created (`POST /v1/agents`, valid 24 h) for its first certificate, and saves the identity and settings. `HORIZON_AGENT_CODE` may hold the code instead, which keeps it out of the process list. Options: `--ca-bundle` (a PEM of the CAs that sign the gateway's certificate, for networks that inspect TLS) and `--update-window HH:MM-HH:MM` |
| `horizon-agent run` | Heartbeat every minute, a new certificate once fewer than 10 of its 30 days are left, and updates within the window. Beside them it sends the files that wait. A revoked agent stops |
| `horizon-agent upload --dataset demand_history <file>` | Sends one CSV, XLSX or Parquet file (`--content-type`): the bytes go straight to the store, whole or in parts, then inspection and ingestion. A tenant admin maps the file's columns once, in the app. If the gateway is busy or away, or other files wait already, the command keeps a copy and says so, and `horizon-agent run` sends it. Run it as the agent's own account, so that the agent can read and remove that copy |
| `horizon-agent plan` | Gets the agent's signed job plan, checks it and prints what it reads: tables, columns and datasets. It reads no database yet (#104) |
| `horizon-agent trust <fingerprint>` | Trusts another key to sign job plans. The enrolment code brings the first one, and the ids of the agent and its tenant. Needed once on an agent enrolled before that (`GET /v1/agent-plan-key` shows the fingerprint; compare the ids that the command prints with those in Horizon), and before the key is replaced. The last two stay trusted, and so does the key of the stored plan |
| `horizon-agent version` | The version |

Every command takes `--data <folder>`. The default is `%ProgramData%\Horizon Agent` on Windows and `/var/lib/horizon-agent` on Linux.

## What it keeps

- **`agent.json`:** the settings, with no secret. The `update` block holds `window`, `pin` (stay on one version), `disabled`, and `manifest_url` (the release channel; by default this repository's latest release). `plan_keys`, `tenant_id` and `agent_id` say which key may sign its job plan, and for whom.
- **`plan.json`:** the last job plan it took, as Horizon signed it. Its version is what stops an older plan from coming back, so a file that does not verify stops the agent from taking any plan. Remove it only if that happens, and check `horizon-agent plan` afterwards.
- **`identity.pem`:** the private key (ECDSA P-256, made on this machine, never sent) and the certificate chain. Only the agent's account, SYSTEM and administrators can read it: the folder's access list on Windows drops what `ProgramData` grants every user, and the file is mode 0600 on Linux.
- **`queue/`:** the extracts that could not be sent, one folder each, with a copy of the file and how far it got. See below.

## What waits to be sent

An extract that gets `429` or a `5xx`, or no answer, waits in `queue/`, and the running agent sends it later, the oldest first ([03 Integrations §3.2](../../docs/01-architecture/03-integrations.md#32-flow)). A file above 16 MiB goes in parts, and goes on from the last one after a broken link or a restart.

Two settings in `agent.json` bound the queue. They apply when the agent starts:

```json
"buffer": { "max_mb": 5120, "max_age_hours": 168 }
```

These are the defaults, 5 GiB and 7 days. When a bound is hit, the oldest extract is dropped first, with the log line `extract dropped`: the extract's id, dataset, size and age. Those rows reach Horizon only when they are sent again, so watch for that line.

**The queue holds customer data**, not encrypted by the agent:

- Only the agent's account, SYSTEM and administrators can read it on Windows, and only its owner on Linux. Encrypt the disk (BitLocker, LUKS), and leave the folder out of backups.
- An extract is deleted once Horizon accepts it, or when it is dropped. A new enrolment empties the queue.
- An agent that is stopped or was revoked keeps its queue. When you remove the agent, delete the data folder.

## Updates

The `agent-release` workflow runs on a tag `agent-vMAJOR.MINOR.PATCH`, which a person pushes. It publishes three things:

- static binaries for `linux/amd64`, `linux/arm64` and `windows/amd64`;
- `agent-manifest.json`, which holds each binary's URL and SHA-256;
- a cosign `sign-blob` signature for each file, made with the release key (the secrets `AGENT_RELEASE_KEY` and `AGENT_RELEASE_KEY_PASSWORD`).

The public key is built into each release binary. The agent applies a release only if all of these hold:

- the manifest's signature verifies against the built-in key;
- the downloaded binary's SHA-256 matches the manifest;
- the version is newer, or is the pinned one;
- the local time is inside the window.

A development build has no key and never updates itself.

## Development

Go is the current stable version (`go.mod`). From this folder:

```sh
go vet ./... && go test ./...     # or, from the repository root: uv run --project backend tools/check.py agent
go build -o bin/horizon-agent ./cmd/horizon-agent
```

**Against the local gateway.** `tools/devedge` stands in for the gateway's edge: it ends TLS, verifies the agent's certificate and forwards it as the edge does. It makes a throwaway agent CA each run and never ships.

1. `go run ./tools/devedge -dir <folder>` writes `agent-ca.crt`, `agent-ca.key` and `edge.crt` into the folder, then serves `https://127.0.0.1:8443` in front of `http://127.0.0.1:8001`.
2. Run the gateway (development-workflow §5) with `HORIZON_GATEWAY_AGENT_CA` set to the contents of `agent-ca.crt` and `HORIZON_GATEWAY_AGENT_CA_KEY` set to the contents of `agent-ca.key`.
3. `horizon-agent enrol --gateway https://127.0.0.1:8443 --ca-bundle <folder>/edge.crt --data <data>`

`backend/tests/migrations/test_bridge_agent_binary.py` runs this whole path against a throwaway database (it needs Go).

**Layout:**
- `cmd/horizon-agent`: the command line.
- `internal/agent`: enrolment, the run loop and the sender of what waits.
- `internal/gateway`: the HTTPS client, and uploads that can be resumed.
- `internal/identity`: the key, the CSR and the protected file.
- `internal/queue`: the extracts that wait on disk.
- `internal/plan`: the checks of the signed job plan, and its format. `testdata/plan.json` is an example that the backend's tests check too.
- `internal/update`: the signed manifest and the binary swap.
- `internal/config`: the settings.
- `internal/fakegateway`: a test stand-in, imported by tests only.

`outbound_test.go` fails if shipped code opens a listening socket.
