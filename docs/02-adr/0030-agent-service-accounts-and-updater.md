# ADR-0030: Run the Bridge Agent with few rights, and update it from a separate privileged part

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-28 |
| **Deciders** | Platform and security code owners |
| **Related** | [ADR-0012](0012-bridge-agent-in-go.md) · [ADR-0022](0022-agent-enrolment-and-agent-ca.md) · [Integrations §3](../01-architecture/03-integrations.md#3-bridge-agent) · [#327](https://github.com/VoryxalSoftworks/project-horizon/issues/327) |

## Context

The packages install the agent as a service on a customer's server. Administrators run the same binary, to enrol it and to list databases. The agent also updates itself from signed releases. Three questions follow:

- Which account does the service run as, and how does it read what an administrator wrote?
- Who may replace the binary?
- What does an uninstall do with the data folder, which holds the agent's private key, the databases' passwords and extracts that were not sent yet?

## Decision

1. **An account of its own.** The service runs as the system user `horizon-agent` on Linux and as the virtual account `NT SERVICE\HorizonAgent` on Windows, which has no password. The data folder is open to that account and to administrators only.
   - On Linux, a command that root starts on a folder that belongs to another user switches to that user first, for good. Its files then belong to the service, and root never writes in a folder that a lesser account controls.
   - On Windows, the access list of the default folder names the service, whoever runs the command. The installer refuses a folder that an ordinary user made there before.
2. **The service cannot write its binary.** If it could, whoever took it over would run code as root or administrator at the next `source add`.
3. **A separate updater, as root or LocalSystem.** A systemd timer with a one-shot unit, or a second Windows service. It listens to nothing and takes nothing from Horizon. It reads the release channel within the customer's window, checks the signature and the SHA-256 as the agent does, starts the new binary once to see its version, replaces the old one and restarts the agent.
   - It only goes forward. The settings, with the pinned version, are in a folder that the service account can write, so a pin to an older version is not followed. Going back means installing the older package.
4. **An uninstall keeps the data folder unless its removal is asked for**, because nothing brings it back.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| The service updates itself | One part, no privileged code of ours | The service account must be able to write a binary that administrators run | A way from a small account to the whole server |
| The service runs as root or LocalSystem | Simplest | Every bug in reading a customer's database has the whole server | Least privilege is a requirement (03 §3.1) |
| Updates only through apt, yum or the customer's tools | Nothing privileged of ours stays running | Needs package repositories, and most installations would stay on old versions | Automatic updates are a requirement; a customer that wants this sets `update.disabled` |
| The updater installs the new package | The package database stays exact | The updater replaces itself through a second installer in the middle of its own run, with locks and reboots to handle on Windows | More that can fail without anyone there |

## Consequences

- **Positive:** a taken-over agent holds what the agent may read, and not the server. Installing takes the package and `enrol`.
- **Negative:**
  - A part of ours runs with full rights on customers' servers. What bounds it is the release key: whoever holds that key can run code there.
  - After an update, `dpkg --verify` and `rpm --verify` report the binary as changed.
- **Follow-ups:** package repositories, if customers ask for them.
