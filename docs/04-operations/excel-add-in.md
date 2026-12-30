# The add-in for Excel

With the add-in, a planner reads a plan version into a sheet, changes numbers and sends the changes to the plan (#143). How the edits work is in [planning engine §5.3](../01-architecture/05-planning-engine.md#53-concurrency-and-conflicts), and the sign-in in [frontend §2.1](../01-architecture/10-frontend.md#21-sign-in-and-route-guards).

> **It was not tried in a real Excel yet.** The automatic tests run its pages against the real API and Keycloak, with a stand-in in the place of Excel. Go through [the list below](#to-try-in-a-real-excel) before the first customer gets it.

## What it needs

- **An environment with a public HTTPS address.** Excel opens an add-in from HTTPS only. The first will be the sandbox (#68).
- **Excel** of Microsoft 365, on the web, Windows or Mac, or another version with `ExcelApi 1.5`. Not Excel on an iPad.
- The app's address in the redirect URIs and the post-logout redirect URIs of the Keycloak client `horizon-web`, as the web app already needs.
- The user's computer reaches `officeapis.public.onecdn.static.microsoft`, from which Microsoft serves Office.js.

## Installing it

Each environment gives its own manifest, at `https://<the app's address>/excel/manifest.xml`. It is in no store. The customer's Microsoft 365 administrator installs it:

1. Download the manifest from the address of the environment.
2. In the Microsoft 365 admin center, open **Settings > Integrated apps > Upload custom apps**, choose an Office add-in and give it the file.
3. Choose who gets it. It can take up to a day to appear, in the **Home** tab of Excel.

A new version of Horizon needs no new manifest: Excel opens the pages of the environment. Install it again only when `apps/web/public/excel/manifest.xml` changes, which then has a higher `Version`.

## What a planner sees

- **Reading.** They choose a plan version, one or two levels for the rows, a filter and the periods. The numbers go to a new sheet, as a table. A sheet takes up to 2,000 rows and 100,000 numbers.
- **Changing.** They type over numbers of periods. They can sort, filter and move the table, and add columns of their own. Rows are found by their codes and periods by their titles.
- **Sending.** **Review changes** shows each change before it is sent, up to 50 at a time, with one reason for all. Each cell is an edit of its own, under the planner's name.
- **What is not sent,** with the reason beside it: an empty cell, a text, a negative number, a row that the sheet did not have or has twice, and a column whose title changed.

The workbook keeps the plan's id, what was read and the numbers as they were read, so that changes are known after it was saved. It keeps no token and no name of a person. **Whoever gets the file can read its numbers,** as with any export. To send changes they need their own sign-in and permission.

## When something is wrong

| What happens | Why, and what to do |
|---|---|
| The pane is empty, on the web only | Excel's page is at an address that `infra/docker/web/excel-origins.inc` does not have. The browser's console names it. Add it there and nowhere else |
| The sign-in window does not open | The browser blocks windows of Excel's page. Allow them |
| The sign-in ends in "was cancelled or took too long" | The window was closed, or the redirect address is not registered in the client `horizon-web` |
| "The open sheet did not come from a Horizon plan" | It is another sheet, or a copy: only the sheet that the add-in made is known |
| "Excel did not answer as expected" | A cell is being edited, or the sheet is protected |

## To try in a real Excel

By a person, in Excel on the web, on Windows and on Mac, with synthetic data (#602). A stand-in cannot answer these:

- [ ] The administrator's upload takes the manifest, and the button appears in the Home tab with its icon.
- [ ] The pane opens in Excel on the web: the list of addresses that may frame it is Microsoft's undocumented one.
- [ ] Office.js loads and works under the Content-Security-Policy: no blocked request in the console that matters.
- [ ] The sign-in works, with a password and a one-time code, with a company's own provider, and with an account of two organizations.
- [ ] Signing out ends the session, and the next sign-in asks for the password.
- [ ] A code such as `007` stays so, and a name that starts with `=` is a text.
- [ ] A sheet of 2,000 rows is written and updated, in how long.
- [ ] Changes are found after sorting, after filtering, and in a workbook that was saved, closed and opened again, also in the other kind of Excel.
- [ ] Updating the numbers keeps formulas and changes that were not sent, also in rows that a filter hides.
- [ ] The add-in in Portuguese, English and Spanish.
