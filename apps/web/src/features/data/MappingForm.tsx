import { useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Button, Card, TextField } from "../../design-system";
import { ApiError } from "../../lib/apiError";
import { useLoad } from "../../lib/useLoad";
import { findMapping, ingest, listDatasets, type Dataset, type DatasetColumn } from "./api";
import {
  DATE_FORMATS,
  draftOf,
  gaps,
  mappingOf,
  suggested,
  type Bucket,
  type Draft,
  type Source,
} from "./mapping";
import { columnName, datasetName, errorMessage, valueName } from "./messages";
import { SelectField } from "../../lib/SelectField";

interface MappingFormProps {
  uploadId: string;
  header: string[];
  onIngested: () => void;
}

/** What the file holds and what each of its columns is, then its load. */
export function MappingForm({ uploadId, header, onIngested }: MappingFormProps) {
  const intl = useIntl();
  const datasets = useLoad(listDatasets, "datasets");
  const [name, setName] = useState("");
  if (datasets.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (datasets.kind === "failed")
    return <p role="alert">{intl.formatMessage({ id: errorMessage(datasets.code) })}</p>;
  const dataset = datasets.value.find((one) => one.name === name);
  return (
    <Card title={intl.formatMessage({ id: "data.mapping.title" })}>
      <div className="flex flex-col gap-4">
        <SelectField
          label={intl.formatMessage({ id: "data.mapping.dataset" })}
          value={name}
          onChange={setName}
        >
          <option value="" disabled>
            {intl.formatMessage({ id: "data.mapping.choose" })}
          </option>
          {datasets.value.map((one) => (
            <option key={one.name} value={one.name}>
              {datasetName(intl, one.name)}
            </option>
          ))}
        </SelectField>
        {dataset !== undefined && (
          <Prepared
            key={dataset.name}
            uploadId={uploadId}
            header={header}
            dataset={dataset}
            onIngested={onIngested}
          />
        )}
      </div>
    </Card>
  );
}

type PreparedProps = MappingFormProps & { dataset: Dataset };

/** The fields, once it is known whether a mapping is saved for these columns. */
function Prepared(props: PreparedProps) {
  const intl = useIntl();
  const { uploadId, header, dataset } = props;
  const saved = useLoad(() => findMapping(uploadId, dataset.name), `${uploadId}/${dataset.name}`);
  if (saved.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (saved.kind === "failed")
    return <p role="alert">{intl.formatMessage({ id: errorMessage(saved.code) })}</p>;
  return (
    <Fields
      {...props}
      reused={saved.value !== undefined}
      initial={
        saved.value === undefined
          ? suggested(dataset, header)
          : draftOf(dataset, header, saved.value)
      }
    />
  );
}

type FieldsProps = PreparedProps & { initial: Draft; reused: boolean };

function Fields({ uploadId, header, dataset, onIngested, initial, reused }: FieldsProps) {
  const intl = useIntl();
  const [draft, setDraft] = useState(initial);
  const form = useRef<HTMLFormElement>(null);
  const [tried, setTried] = useState(false);
  const [working, setWorking] = useState(false);
  const [code, setCode] = useState<string>();
  const missing = tried ? gaps(dataset, draft) : {};
  const errorOf = (field: string) => {
    const gap = missing[field];
    return gap === undefined ? undefined : intl.formatMessage({ id: `data.mapping.${gap}` });
  };

  async function submit() {
    setTried(true);
    setCode(undefined);
    if (Object.keys(gaps(dataset, draft)).length > 0) {
      // Once the errors are drawn: a long form can have its first one off the screen.
      requestAnimationFrame(() => {
        form.current?.querySelector<HTMLElement>("[aria-invalid=true]")?.focus();
      });
      return;
    }
    setWorking(true);
    try {
      await ingest(uploadId, dataset.name, mappingOf(dataset, draft));
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
      setWorking(false);
    }
    // After a failure too: the API may have made the batch before it, and then the page goes on from the batch.
    onIngested();
  }

  const formats = { [draft.dateFormat]: draft.dateFormat, ...DATE_FORMATS }; // a saved one may be another
  return (
    <form
      ref={form}
      className="flex flex-col gap-6"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <p className="text-sm">
        {intl.formatMessage({ id: reused ? "data.mapping.saved" : "data.mapping.intro" })}
      </p>
      <fieldset disabled={working} className="flex flex-col gap-3">
        <legend className="mb-2 font-medium">
          {intl.formatMessage({ id: "data.mapping.columns" })}
        </legend>
        <div className="grid gap-4 md:grid-cols-2">
          {dataset.columns.map((column) => (
            <ColumnField
              key={column.name}
              column={column}
              required={
                column.required || (dataset.grain?.required_keys.includes(column.name) ?? false)
              }
              header={header}
              source={draft.sources[column.name] ?? { kind: "none" }}
              error={errorOf(column.name)}
              onChange={(source) => {
                setDraft((before) => ({
                  ...before,
                  sources: { ...before.sources, [column.name]: source },
                }));
              }}
            />
          ))}
        </div>
      </fieldset>
      <fieldset disabled={working} className="flex flex-col gap-3">
        <legend className="mb-2 font-medium">
          {intl.formatMessage({ id: "data.mapping.format" })}
        </legend>
        <div className="grid gap-4 md:grid-cols-2">
          <SelectField
            label={intl.formatMessage({ id: "data.mapping.dateFormat" })}
            value={draft.dateFormat}
            onChange={(dateFormat) => {
              setDraft((before) => ({ ...before, dateFormat }));
            }}
          >
            {Object.entries(formats).map(([format, example]) => (
              <option key={format} value={format}>
                {example}
              </option>
            ))}
          </SelectField>
          <SelectField
            label={intl.formatMessage({ id: "data.mapping.decimal" })}
            value={draft.decimalSeparator}
            onChange={(decimalSeparator) => {
              setDraft((before) => ({ ...before, decimalSeparator }));
            }}
          >
            <option value=".">{intl.formatMessage({ id: "data.mapping.decimal.point" })}</option>
            <option value=",">{intl.formatMessage({ id: "data.mapping.decimal.comma" })}</option>
          </SelectField>
          {dataset.grain !== null && (
            <SelectField
              label={intl.formatMessage({ id: "data.mapping.bucket" })}
              value={draft.bucket}
              error={errorOf("bucket")}
              onChange={(bucket) => {
                setDraft((before) => ({ ...before, bucket: bucket as Bucket }));
              }}
            >
              <option value="" disabled>
                {intl.formatMessage({ id: "data.mapping.choose" })}
              </option>
              {dataset.grain.buckets.map((bucket) => (
                <option key={bucket} value={bucket}>
                  {intl.formatMessage({ id: `data.mapping.bucket.${bucket}` })}
                </option>
              ))}
            </SelectField>
          )}
        </div>
      </fieldset>
      {code !== undefined && (
        <p role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(code) })}
        </p>
      )}
      <Button type="submit" className="self-start" disabled={working}>
        {intl.formatMessage({ id: working ? "data.mapping.working" : "data.mapping.action" })}
      </Button>
    </form>
  );
}

interface ColumnFieldProps {
  column: DatasetColumn;
  required: boolean;
  header: string[];
  source: Source;
  error?: string;
  onChange: (source: Source) => void;
}

const CONSTANT = "constant";
const COLUMN = "column:"; // before the file's column name, which can be any text

function ColumnField({ column, required, header, source, error, onChange }: ColumnFieldProps) {
  const intl = useIntl();
  const name = columnName(intl, column.name);
  const constantLabel = intl.formatMessage({ id: "data.mapping.constantFor" }, { column: name });
  const setConstant = (value: string) => {
    onChange({ kind: "constant", value });
  };
  return (
    <div className="flex flex-col gap-2">
      <SelectField
        label={
          required ? intl.formatMessage({ id: "data.mapping.required" }, { column: name }) : name
        }
        value={
          source.kind === "column"
            ? COLUMN + source.name
            : source.kind === "constant"
              ? CONSTANT
              : ""
        }
        error={source.kind === "constant" ? undefined : error}
        onChange={(chosen) => {
          if (chosen === CONSTANT) setConstant("");
          else if (chosen === "") onChange({ kind: "none" });
          else onChange({ kind: "column", name: chosen.slice(COLUMN.length) });
        }}
      >
        <option value="">
          {intl.formatMessage({ id: required ? "data.mapping.choose" : "data.mapping.none" })}
        </option>
        {header.map((one) => (
          <option key={one} value={COLUMN + one}>
            {one}
          </option>
        ))}
        <option value={CONSTANT}>{intl.formatMessage({ id: "data.mapping.constant" })}</option>
      </SelectField>
      {source.kind === "constant" &&
        (column.allowed.length > 0 ? (
          <SelectField
            label={constantLabel}
            value={source.value}
            error={error}
            onChange={setConstant}
          >
            <option value="" disabled>
              {intl.formatMessage({ id: "data.mapping.choose" })}
            </option>
            {column.allowed.map((value) => (
              <option key={value} value={value}>
                {valueName(intl, value)}
              </option>
            ))}
          </SelectField>
        ) : (
          <TextField
            label={constantLabel}
            value={source.value}
            error={error}
            maxLength={255}
            onChange={(event) => {
              setConstant(event.target.value);
            }}
          />
        ))}
    </div>
  );
}
