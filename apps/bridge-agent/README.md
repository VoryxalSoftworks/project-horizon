# apps/bridge-agent

Horizon's Bridge Agent: a single static Go binary that a customer runs inside their network to send data to Horizon. It reads the databases that the customer's IT lists on this machine, and connects **outbound only**: to them, and over HTTPS to the ingestion gateway ([03 Integrations §3](../../docs/01-architecture/03-integrations.md#3-bridge-agent), [ADR-0012](../../docs/02-adr/0012-bridge-agent-in-go.md), [ADR-0022](../../docs/02-adr/0022-agent-enrolment-and-agent-ca.md)).

## Installing

Each release has an MSI for Windows (x64) and a `.deb` and `.rpm` for Linux (amd64 and arm64, with systemd). They install the binary, the service and the data folder. The service starts with the machine and waits until the agent is enrolled.

| | Install | Then, once |
|---|---|---|
| Windows | `msiexec /i horizon-agent-<version>-x64.msi` | In a new administrator terminal: `horizon-agent enrol …` |
| Debian, Ubuntu | `sudo apt install ./horizon-agent_<version>_amd64.deb` | `sudo horizon-agent enrol …` |
| RHEL, Rocky Linux | `sudo dnf install ./horizon-agent-<version>-1.x86_64.rpm` | `sudo horizon-agent enrol …` |

| | Windows | Linux |
|---|---|---|
| Service, and its account | `HorizonAgent`, as `NT SERVICE\HorizonAgent` | `horizon-agent.service`, as `horizon-agent` |
| Updater, with full rights | `HorizonAgentUpdater` | `horizon-agent-update.timer` and `.service` |
| Log | Event Viewer, Application, source `HorizonAgent` | `journalctl -u horizon-agent -u horizon-agent-update` |
| Proxy | The system variable `HTTPS_PROXY`, then restart both services | `HTTPS_PROXY=…` in `/etc/horizon-agent/environment`, then restart the service |

- **Run every command as an administrator or with `sudo`.** On Windows the access list lets the service read what the command wrote. On Linux the command switches to the service's account first, so a file that it is given (`--ca-bundle`, `--password-file`, an upload) must be one that this account can read. Keep files that stay in use out of `/tmp`, which the service does not see.
- **Restart the service** after you change `agent.json` or enrol again.
- **Upgrade** by installing the newer package. To go back, install the older one (`dnf downgrade` on RHEL), and set `update.pin` to its version first.
- **Check a file** before you install it: `cosign verify-blob --insecure-ignore-tlog --key cosign.pub --signature <file>.sig <file>`. A release that was signed with the package key has `horizon-agent-packages.asc`: after `rpm --import` of it, `rpm -K` works too. So does the MSI's digital signature, for one that was signed with a certificate.

**Uninstalling keeps the data folder**: it holds the agent's private key, the databases' passwords and the extracts that were not sent. Nothing brings it back, so it goes only when you ask:

| | Keeps the data | Removes it too |
|---|---|---|
| Windows | Settings, or `msiexec /x <msi>` | `msiexec /x <msi> DELETEDATA=1` |
| Debian, Ubuntu | `sudo apt remove horizon-agent` | `sudo apt purge horizon-agent` |
| RHEL, Rocky Linux | `sudo dnf remove horizon-agent` | `sudo systemctl stop horizon-agent`, `sudo horizon-agent remove-data --yes`, then `dnf remove` |

If the MSI stops because the data folder belongs to somebody else, an ordinary user made `%ProgramData%\Horizon Agent` before it. Look at what is in it and remove it.

## Commands

| Command | Does |
|---|---|
| `horizon-agent enrol --gateway https://agents.… --code <code>` | Makes the agent's key, spends the one-time code a tenant admin created (`POST /v1/agents`, valid 24 h) for its first certificate, and saves the identity and settings. `HORIZON_AGENT_CODE` may hold the code instead, which keeps it out of the process list. Options: `--ca-bundle` (a PEM of the CAs that sign the gateway's certificate, for networks that inspect TLS) and `--update-window HH:MM-HH:MM` |
| `horizon-agent run` | Heartbeat every minute, a new certificate once fewer than 10 of its 30 days are left, and updates within the window (an installed service leaves those to its [updater](#updates)). Beside them it runs the jobs of its plan when they are due, one at a time, and sends the files that wait. A revoked agent stops |
| `horizon-agent upload --dataset demand_history <file>` | Sends one CSV, XLSX or Parquet file (`--content-type`): the bytes go straight to the store, whole or in parts, then inspection and ingestion. A tenant admin maps the file's columns once, in the app. If the gateway is busy or away, or other files wait already, the command keeps a copy and says so, and `horizon-agent run` sends it. Run it as an administrator or with `sudo`, so that the agent can read and remove that copy |
| `horizon-agent plan` | Gets the agent's signed job plan, checks it and prints what it reads: tables, columns and datasets |
| `horizon-agent source add <name> --host … --database … --user … --table schema.table` | Lists a database that the agent may read ([below](#reading-a-database)). `source list`, `source remove <name>` and `source check <name>` show, remove and try one. `source preview <mapping.json>` shows what a mapping gives, month by month, and sends nothing |
| `horizon-agent trust <fingerprint>` | Trusts another key to sign job plans. The enrolment code brings the first one, and the ids of the agent and its tenant. Needed once on an agent enrolled before that (`GET /v1/agent-plan-key` shows the fingerprint; compare the ids that the command prints with those in Horizon), and before the key is replaced. The last two stay trusted, and so does the key of the stored plan |
| `horizon-agent remove-data --yes` | Deletes what the agent keeps in its data folder. The service must be stopped |
| `horizon-agent version` | The version |

Every command takes `--data <folder>`. The default is `%ProgramData%\Horizon Agent` on Windows and `/var/lib/horizon-agent` on Linux.

## What it keeps

- **`agent.json`:** the settings, with no secret. The `update` block holds `window`, `pin` (stay on one version), `disabled`, and `manifest_url` (the release channel; by default this repository's latest release). `plan_keys`, `tenant_id` and `agent_id` say which key may sign its job plan, and for whom.
- **`plan.json`:** the last job plan it took, as Horizon signed it. Its version is what stops an older plan from coming back, so a file that does not verify stops the agent from taking any plan. Remove it only if that happens, and check `horizon-agent plan` afterwards.
- **`identity.pem`:** the private key (ECDSA P-256, made on this machine, never sent) and the certificate chain. Only the agent's account, SYSTEM and administrators can read it: the folder's access list on Windows drops what `ProgramData` grants every user, and the file is mode 0600 on Linux.
- **`sources.json`:** the databases it may read, with their passwords. Only the agent's account, SYSTEM and administrators can read it. On Windows each password is also encrypted for this machine (DPAPI). Horizon can neither read nor change this file.
- **`jobs/`:** for each mapping, up to where it was read, and a digest and the row count of each period that was sent. No value from the database. If it is lost, everything is read again.
- **`work/`:** the file that a job is sending now, gone when it ends.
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
- An agent that is stopped or was revoked keeps its queue. When you remove the agent for good, [remove its data too](#installing).

## Reading a database

PostgreSQL so far. SQL Server and Oracle are the rest of [#104](https://github.com/VoryxalSoftworks/project-horizon/issues/104).

1. The DBA creates a user that can only read, and only what Horizon needs. The agent refuses an administrator, the table's owner, and a user that can change the table.

   ```sql
   CREATE ROLE horizon_reader LOGIN PASSWORD '…';
   GRANT USAGE ON SCHEMA erp TO horizon_reader;
   GRANT SELECT ON erp.orders TO horizon_reader;
   ```

2. IT lists the database on the agent's machine, as an administrator or with `sudo`. The name is what the mappings call it. The command asks for the password without showing it, or reads it from a pipe; `--password-file` names a file that is read at each connection instead.

   ```sh
   horizon-agent source add erp --host db.example --database erp --user horizon_reader \
     --table erp.orders:item,branch,day,quantity,flag,changed_at --hours 20:00-06:00
   horizon-agent source check erp
   ```

   Without a list of columns, all columns of the table may be read. TLS with a verified certificate is the default: `--ca-file` names the CAs of the server's certificate, and `--tls unverified` or `--tls off` weakens it.
3. `horizon-agent source preview mapping.json` shows the rows and totals of each month. Compare them with a report of the ERP **before** a tenant admin approves the mapping: one that forgets the filter of the cancelled rows is valid, and wrong.
4. After the approval, `horizon-agent run` takes the new plan within 5 minutes and reads everything since `history_from`, a year at a time.

What it does to the database: one connection, one query at a time without parallel workers, read-only transactions, at most 30 minutes a query, and a query starts only within `--hours`. A run between two full reads is quick if the date column and the watermark column have an index. `source preview` and the log say when one is missing; the agent never creates one.

Why a run sent nothing is in the log and in `GET /v1/source-mappings`, as a code:

| Code | What to do |
|---|---|
| `source_unknown`, `table_not_allowed`, `column_not_allowed` | List it on this machine, with `source add` |
| `source_can_write` | Give the agent a user that can only read |
| `connection_failed`, `query_failed` | `source check` shows the database's own message, which is never logged |
| `table_not_found`, `column_not_found`, `unsupported_type`, `unsupported_filter`, `unsupported_watermark`, `time_zone_required`, `invalid_value` | Correct the mapping, or read a view that gives the column another type. Names are compared with their case |
| `no_rows` | The table, or what the filters leave of it, is empty |
| `rows_dropped` | A period has under half of the rows it had, or the source answers none. If that is right, approve the mapping again |
| `batch_quarantined`, `batch_failed` | See the batch in Horizon |
| `gateway_unavailable`, `batch_pending` | Nothing: it is tried again |

## Updates

The `agent-release` workflow runs on a tag `agent-vMAJOR.MINOR.PATCH`, which a person pushes. It publishes:

- static binaries for `linux/amd64`, `linux/arm64` and `windows/amd64`;
- the MSI, `.deb` and `.rpm` packages (`packaging/`);
- `agent-manifest.json`, which holds each binary's URL and SHA-256;
- `THIRD_PARTY_NOTICES.txt`, the licences of the modules in the binaries (`tools/notices`);
- a cosign `sign-blob` signature for each file, made with the release key (the secrets `AGENT_RELEASE_KEY` and `AGENT_RELEASE_KEY_PASSWORD`).

The public key is built into each release binary. The agent applies a release only if all of these hold:

- the manifest's signature verifies against the built-in key;
- the downloaded binary's SHA-256 matches the manifest;
- the version is newer, or is the pinned one;
- the local time is inside the window.

A development build has no key and never updates itself.

**An installed agent** cannot write its own binary, because administrators run it too ([ADR-0030](../../docs/02-adr/0030-agent-service-accounts-and-updater.md)). Its updater does this, every 15 minutes within the window: a window shorter than that can be missed. It starts the new binary once before it replaces the old one, and then restarts the service. It never goes back to an older version, not even to a pinned one.

**Signing keys** are made or bought by a person. The workflow's header says how each is stored.

| Key | Signs | Without it |
|---|---|---|
| Release key (cosign) | Every file, and what agents check before an update | No release is made |
| Package key (OpenPGP) | The `.deb` and `.rpm` | They have the cosign signature only |
| Windows code-signing certificate | The MSI and the Windows binary | They have the cosign signature only, and Windows shows "Unknown publisher" |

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

**Packages.** `packaging/build.sh`, `linux/package.sh`, `windows/package.ps1` and `sign.sh` make a release; `agent-release` and `ci` run the same ones. `packaging/packaging_test.go` installs, updates and removes them, so it runs only in `ci` (`agent-linux`, `agent-windows`) and in the throwaway containers of `packaging/test-linux.sh`. Do not set `HORIZON_AGENT_TEST_PACKAGES` on your own machine.

**Layout:**
- `cmd/horizon-agent`: the command line, and the service on each system.
- `packaging`: the packages, their units and scripts, and their test.
- `internal/agent`: enrolment, the run loop and the sender of what waits.
- `internal/gateway`: the HTTPS client, and uploads that can be resumed.
- `internal/identity`: the key, the CSR and the protected file.
- `internal/queue`: the extracts that wait on disk.
- `internal/plan`: the checks of the signed job plan, and its format. `testdata/plan.json` is an example that the backend's tests check too.
- `internal/source`: the customer's databases: the list on this machine, and the reader of each kind. `databases_test.go` needs a PostgreSQL (`HORIZON_AGENT_TEST_POSTGRES`); without it those tests are skipped here, and the job `agent-databases` of `ci` runs them.
- `internal/extract`: what a job reads and when: periods, the watermark, the Parquet file, and what was sent.
- `internal/update`: the signed manifest and the binary swap.
- `internal/config`: the settings.
- `internal/fakegateway`: a test stand-in, imported by tests only.

`outbound_test.go` fails if shipped code opens a listening socket.
