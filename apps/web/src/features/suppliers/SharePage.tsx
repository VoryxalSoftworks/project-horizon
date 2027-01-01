import { Link } from "@tanstack/react-router";
import { useId, useRef, useState } from "react";
import { useIntl } from "react-intl";
import {
  Button,
  Card,
  cx,
  focusRing,
  SelectField,
  TextField,
} from "@horizon/web-kit/design-system";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import {
  changeShare,
  createShare,
  getShare,
  getSupplier,
  publishedScopes,
  type ShareDetail,
  type ShareTerms,
  type Supplier,
} from "./api";
import { LinesField } from "./LinesField";
import { supplierError } from "./messages";
import { codeOf, useOnce } from "./requests";
import {
  MAX_ITEMS,
  MAX_LINES,
  MAX_LOCATIONS,
  MAX_PERIODS,
  placesOf,
  readItems,
  readLocations,
  writeItems,
  type Places,
  type Written,
} from "./terms";

const PLACES: readonly Places[] = ["all", "some", "each"];
const PERIODS = 8; // that a new one starts with
const SCOPE = "default";

interface SharePageProps {
  supplierId: string;
  /** What to change; something new without it. */
  shareId?: string;
  onSaved: () => void;
}

/** What a supplier gets: which items, where, and how far ahead. */
export function SharePage({ supplierId, shareId, onSaved }: SharePageProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const [isChanged, setIsChanged] = useState(false); // somebody else changed it first
  const loaded = useLoad(
    async () => {
      const [supplier, scopes, read] = await Promise.all([
        getSupplier(supplierId),
        publishedScopes(),
        shareId === undefined ? undefined : getShare(shareId),
      ]);
      return { supplier, scopes, ...read };
    },
    `${supplierId}/${shareId ?? ""}/${String(round)}`,
  );
  const again = () => {
    setRound((before) => before + 1);
  };
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <Link
        to="/suppliers/$supplierId"
        params={{ supplierId }}
        activeOptions={{ exact: true }}
        className="self-start text-sm text-accent underline"
      >
        {intl.formatMessage({ id: "suppliers.toSupplier" })}
      </Link>
      <h1 className="text-2xl font-semibold">
        {intl.formatMessage({
          id: shareId === undefined ? "suppliers.shares.new" : "suppliers.shares.change",
        })}
      </h1>
      {isChanged && (
        <p role="alert" className="font-medium text-warning">
          {intl.formatMessage({ id: "suppliers.shares.changedFirst" })}
        </p>
      )}
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure code={loaded.code} message={supplierError} onRetry={again} />
      )}
      {loaded.kind === "ready" && (
        <ShareForm
          key={loaded.value.version}
          {...loaded.value}
          onSaved={onSaved}
          onChangedFirst={() => {
            setIsChanged(true);
            again();
          }}
        />
      )}
    </div>
  );
}

interface ShareFormProps {
  supplier: Supplier;
  scopes: readonly string[];
  share?: ShareDetail;
  version?: string;
  onSaved: () => void;
  onChangedFirst: () => void;
}

type Wrong = Partial<Record<"name" | "items" | "locations" | "periods", string>>;

function ShareForm({
  supplier,
  scopes,
  share,
  version = "",
  onSaved,
  onChangedFirst,
}: ShareFormProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const group = useId();
  const once = useOnce();
  const [name, setName] = useState(share?.name ?? "");
  const [scope, setScope] = useState(
    share?.scope ?? (scopes.includes(SCOPE) ? SCOPE : (scopes[0] ?? SCOPE)),
  );
  const [items, setItems] = useState(share === undefined ? "" : writeItems(share.items));
  const [places, setPlaces] = useState<Places>(share === undefined ? "all" : placesOf(share));
  const [locations, setLocations] = useState(share?.locations?.join("\n") ?? "");
  const [periods, setPeriods] = useState(String(share?.periods ?? PERIODS));
  const [wrong, setWrong] = useState<Wrong>({});
  const [code, setCode] = useState<string>();
  const [saving, setSaving] = useState(false);
  const nameField = useRef<HTMLInputElement>(null);
  const itemsField = useRef<HTMLTextAreaElement>(null);
  const locationsField = useRef<HTMLTextAreaElement>(null);
  const periodsField = useRef<HTMLInputElement>(null);
  const choices = [...new Set([...scopes, scope])].sort();

  const listProblem = (
    { found, repeated }: Written<unknown>,
    most: number,
    none: "suppliers.shares.noItems" | "suppliers.shares.noLocations",
  ) => {
    if (found.length === 0) return intl.formatMessage({ id: none });
    if (repeated !== undefined)
      return intl.formatMessage({ id: "suppliers.shares.repeated" }, { code: repeated });
    if (found.length > most)
      return intl.formatMessage(
        { id: "suppliers.shares.tooMany" },
        { most: number(most), count: number(found.length) },
      );
    return undefined;
  };

  /** What is asked for, or what is wrong with it. */
  const read = (): { terms: ShareTerms; problems: Wrong } => {
    const listed = readItems(items);
    const where = places === "all" ? undefined : readLocations(locations);
    const ahead = Number(periods);
    const lines = places === "each" ? listed.found.length * (where?.found.length ?? 0) : 0;
    const problems: Wrong = {
      name: name.trim() === "" ? intl.formatMessage({ id: "suppliers.required" }) : undefined,
      items: listProblem(listed, MAX_ITEMS, "suppliers.shares.noItems"),
      locations:
        where &&
        (listProblem(where, MAX_LOCATIONS, "suppliers.shares.noLocations") ??
          (lines > MAX_LINES
            ? intl.formatMessage(
                { id: "suppliers.shares.tooManyLines" },
                { most: number(MAX_LINES), count: number(lines) },
              )
            : undefined)),
      periods:
        !Number.isInteger(ahead) || ahead < 1 || ahead > MAX_PERIODS
          ? intl.formatMessage({ id: "suppliers.shares.badPeriods" }, { most: MAX_PERIODS })
          : undefined,
    };
    return {
      problems,
      terms: {
        name: name.trim(),
        scope,
        items: listed.found,
        locations: where?.found ?? null,
        by_location: places === "each",
        periods: ahead,
      },
    };
  };

  async function save() {
    if (saving) return;
    const { terms, problems } = read();
    setWrong(problems);
    setCode(undefined);
    const wrongField = [
      problems.name !== undefined && nameField,
      problems.items !== undefined && itemsField,
      problems.locations !== undefined && locationsField,
      problems.periods !== undefined && periodsField,
    ].find((field) => field !== false);
    if (wrongField !== undefined) {
      wrongField.current?.focus();
      return;
    }
    setSaving(true);
    try {
      if (share === undefined) await once(terms, (key) => createShare(supplier.id, terms, key));
      else await changeShare(share.id, version, terms);
      onSaved();
    } catch (error) {
      const refused = codeOf(error);
      if (refused === "precondition_failed") onChangedFirst();
      else setCode(refused);
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card>
      <form
        noValidate
        aria-label={intl.formatMessage({
          id: share === undefined ? "suppliers.shares.new" : "suppliers.shares.change",
        })}
        className="flex flex-col gap-5"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <p>{intl.formatMessage({ id: "suppliers.shares.for" }, { name: supplier.name })}</p>
        <TextField
          ref={nameField}
          label={intl.formatMessage({ id: "suppliers.shares.name" })}
          hint={intl.formatMessage({ id: "suppliers.shares.nameHint" })}
          autoComplete="off"
          maxLength={200}
          value={name}
          error={wrong.name}
          onChange={(event) => {
            setName(event.target.value);
          }}
        />
        {choices.length > 1 && (
          <SelectField
            label={intl.formatMessage({ id: "suppliers.shares.scope" })}
            value={scope}
            onChange={setScope}
          >
            {choices.map((choice) => (
              <option key={choice}>{choice}</option>
            ))}
          </SelectField>
        )}
        <LinesField
          ref={itemsField}
          label={intl.formatMessage({ id: "suppliers.shares.items" })}
          hint={intl.formatMessage({ id: "suppliers.shares.itemsHint" })}
          rows={8}
          value={items}
          error={wrong.items}
          onChange={setItems}
        />
        <fieldset>
          <legend className="mb-2 text-sm font-medium">
            {intl.formatMessage({ id: "suppliers.shares.places" })}
          </legend>
          <div className="flex flex-col gap-2">
            {PLACES.map((choice) => (
              <label key={choice} className="flex items-start gap-2 text-sm">
                <input
                  type="radio"
                  name={group}
                  className={cx("mt-1 accent-accent", focusRing)}
                  checked={places === choice}
                  onChange={() => {
                    setPlaces(choice);
                  }}
                />
                {intl.formatMessage({ id: `suppliers.shares.places.${choice}` })}
              </label>
            ))}
          </div>
          <p role="status" className="mt-2 text-sm font-medium text-warning">
            {places === "each" && intl.formatMessage({ id: "suppliers.shares.eachWarning" })}
          </p>
        </fieldset>
        {places !== "all" && (
          <LinesField
            ref={locationsField}
            label={intl.formatMessage({ id: "suppliers.shares.locations" })}
            hint={intl.formatMessage({ id: "suppliers.shares.locationsHint" })}
            rows={5}
            value={locations}
            error={wrong.locations}
            onChange={setLocations}
          />
        )}
        <TextField
          ref={periodsField}
          label={intl.formatMessage({ id: "suppliers.shares.periods" })}
          hint={intl.formatMessage({ id: "suppliers.shares.periodsHint" })}
          type="number"
          min={1}
          max={MAX_PERIODS}
          value={periods}
          error={wrong.periods}
          onChange={(event) => {
            setPeriods(event.target.value);
          }}
        />
        {share !== undefined && (
          <p className="text-fg-muted">
            {intl.formatMessage({ id: "suppliers.shares.changeAbout" })}
          </p>
        )}
        {code !== undefined && (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: supplierError(code) })}
          </p>
        )}
        <div>
          <Button type="submit" aria-disabled={saving}>
            {intl.formatMessage({ id: "suppliers.save" })}
          </Button>
        </div>
      </form>
    </Card>
  );
}
