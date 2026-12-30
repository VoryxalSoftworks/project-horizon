# Data subject requests

| | |
|---|---|
| **Status** | Accepted. The points marked ⚖️ wait for a lawyer ([#121](https://github.com/VoryxalSoftworks/project-horizon/issues/121)) |
| **Last reviewed** | 2026-12-25 |
| **Related** | [ADR-0027](../02-adr/0027-answer-data-subjects-with-operator-commands.md) · [Security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [Tenant offboarding](tenant-offboarding.md) |

A person asks what is held about them, or asks to correct or delete it.

---

## 1. Who answers

The **DPO (Encarregado)** receives the request, decides and signs the answer. An **operator** runs the commands and never decides alone. Nobody is appointed yet (#121): production does not open to customers before someone is.

Keep a **register** outside the product, readable by the DPO and the operators: the request's id (such as `DSR-7`), the user's id, what was asked, the dates and the outcome. No name and no address. The commands take that id as `--reference`.

## 2. Deadlines

Answer everything within **5 days**. The law's limits, counted from the request:

| Request | Limit | Source |
|---|---|---|
| Confirmation or access, simplified | At once. A small-size agent has up to 15 days | LGPD art. 19, I; Resolução CD/ANPD 2/2022, art. 15 ⚖️ |
| Access, complete statement | 15 days | LGPD art. 19, II ⚖️ |
| Correction or deletion | At once, or an answer at once with the reasons it is not possible. No regulation with a number of days was found in force | LGPD art. 18, §§ 3 to 5 ⚖️ |

Resolução 2/2022 (art. 14) doubles some periods for small-size agents. Do not count on it ⚖️. An answer costs the requester nothing.

## 3. Whose data is it?

| The request is about | Horizon is | Do |
|---|---|---|
| The person's own account, as a user of Horizon | The controller | Sections 4 to 8 |
| A person of a supplier, who reads forecasts in the supplier portal | The controller of the account ⚖️ | Sections 4 to 8, with `--realm suppliers` |
| A person inside a customer's data: a client or supplier in a file, a name in a comment | The operator (processor) | Section 9 |

## 4. Confirm who is asking

1. Ask them to reply from the account's verified e-mail address.
2. Confirm by a second channel you already had, not one the request gives: the customer's admin, or a phone number on file.
3. For a new e-mail, the new address never confirms itself. Write to the old one that a change was asked for, and wait 2 days for an objection.
4. A representative shows a power of attorney ⚖️. Do not ask for a copy of an identity document unless the DPO decides that nothing else will do.

Find the user's id in Keycloak's admin console by the e-mail. A person who signs in with a password and through their employer has two accounts: answer for both.

**Tell the requester before running anything:** the request is recorded in the audit log of their organization, whose administrators can read it.

## 5. Export

```bash
python -m horizon.entrypoints.admin user-export --user <id> --reference DSR-7 --output export.json
```

The file is JSON, readable by its owner only, and holds nothing about anybody else: other people appear as `another user`. The command prints the file's SHA-256; note it in the register.

1. Encrypt the file (AES-256, for example with 7-Zip). Send it to the verified address. Give the password by the second channel of section 4.
2. Delete both copies once the requester confirms, or after 7 days.
3. If they ask for their sign-ins of the last 30 days, a realm administrator exports the events of that user only (admin console: the user → Events). The operator's client cannot read them.

The answer also names where the data came from (the person or their organization), what it is used for and the criteria: each part of the file states its purpose ⚖️.

## 6. Correct

Write the new values to a file. Only what changes goes in it.

```json
{"email": "new@example.com", "first_name": "Ana", "last_name": "Silva"}
```

```bash
python -m horizon.entrypoints.admin user-correct --user <id> --reference DSR-7 --changes changes.json
```

A new e-mail is the new sign-in name. It ends the user's sessions, and they confirm it at the next sign-in with the password and second factor they had. Delete the file afterwards. Language and notices are the user's own to change in the app.

## 7. Delete

**Is it due?** ⚖️ LGPD art. 18 gives deletion for data treated by consent (VI) and for unnecessary, excessive or unlawful data (IV). A user whose organization still gives them access is under a contract. The DPO decides, and tells the organization before an active user is removed.

Before the command:

1. **A user who signs in through their employer's identity provider** is removed there first. Otherwise their next sign-in makes a new account.
2. **The last tenant admin** is refused. Ask the customer to name another. If they have not after 5 days, the DPO may decide to go on with `--leave-without-admin`; an operator then makes someone else an admin when the customer names them.

```bash
python -m horizon.entrypoints.admin user-delete --user <id> --reference DSR-7 --email-file email.txt
```

`email.txt` holds the user's current e-mail. If it is not that user's, nothing changes.

| Step | What happens | Can it be undone? |
|---|---|---|
| 1 | Checks | Nothing changed |
| 2 | The user is locked out | Yes: a realm administrator enables the account |
| 3 | About 6 minutes' wait, until the last access token has expired | Yes |
| 4 | Rows deleted and cleared, tenant by tenant | **No** |
| 5 | The account deleted | **No** |

The command ends by printing what is kept, for how long and why. The answer to the requester has that list ([Security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy)).

**If a forecast run was going**, it still leaves a notice with the user's id when it ends. Run the same command again the next day: it deletes that too, and works without the account.

**After a restore from a backup**, before users come back: run `user-delete` again for each deletion of the register made after the restored moment. It also works when the account is already gone.

**A person of a supplier** ([ADR-0036](../02-adr/0036-let-suppliers-in-through-a-door-of-their-own.md)) has an account in the realm `horizon-suppliers`: look for the id there, and give each command `--realm suppliers`. The same person can also have an account as a customer's user: answer for both.

- `user-correct` takes an `email` only, since these accounts have no name.
- `user-delete` ends their access at every customer and clears the address. An invitation that has no account yet stays: the customer ends it, or the person gets a new account. What they opened and when stays as the customers' record, with an id that leads to nobody.
- Rows of customers' users with the same address stay as they are: they are of the other account, and of the other request.
- The request is recorded in the log of each customer that let them in. Tell the requester so.
- The operator job also needs the client `horizon-supplier-accounts` (`HORIZON_SUPPLIER_OIDC_ISSUER`, `HORIZON_KEYCLOAK_SUPPLIER_ACCOUNTS_SECRET`).

## 8. When a command fails

| Message | Meaning | Do |
|---|---|---|
| `account_email_mismatch` | The id and the e-mail are not the same person's | Nothing changed. Find out which is wrong |
| `last_tenant_admin` | A tenant would have no admin | Section 7 |
| `address_taken` | Another account, or another member of the organization, has the new e-mail | Nothing changed. Ask the requester; it may be their second account |
| `federated_user` | The organization's identity provider holds the profile | Nothing changed. The organization corrects it there |
| `user_not_found` | No account and no row has this id | Check the id |
| `identity_provider_unavailable`, `identity provider: …` | Keycloak failed. A deletion may have stopped half-way, with the user locked out | Run the same command again: it completes |
| Any other stop | As above | As above |

The database role is `subject_rt` and the Keycloak client `horizon-provisioner`, in the operator job. As with every role, create it in the environment before the migration that grants to it runs.

## 9. A request about a customer's data

Horizon processes this data for the customer, who answers for it. No command here touches it.

1. **Within 2 working days**, forward the request to the customer's contact for data protection or, without one, to their tenant admin. Send it by a channel already on file, and note the date in the register.
2. Tell the requester that Horizon is not the controller and that the request was passed on (LGPD art. 18, § 4, I ⚖️). Name the customer only if the requester already did. Otherwise ask the lawyer: that a company is a customer is confidential.
3. If nobody knows which customer it concerns, ask the requester which company they dealt with. Do not search the tenants' data for them.
4. Help the customer when they ask, on their written instruction: they correct their master data by a new upload, and a tenant admin deletes a comment on a plan.
