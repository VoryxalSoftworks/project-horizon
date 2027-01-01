import { useState } from "react";
import { useIntl } from "react-intl";
import { TextField } from "@horizon/web-kit/design-system";
import { ActionForm } from "@horizon/web-kit/lib";

import type { SupplierNames } from "./api";
import { supplierError } from "./messages";
import { codeOf } from "./requests";

interface NamesFormProps {
  label: string;
  action: string;
  names?: SupplierNames;
  onSend: (names: SupplierNames) => Promise<void>;
  onClose: () => void;
}

/** The code and the name of a supplier, new or not. */
export function NamesForm({ label, action, names, onSend, onClose }: NamesFormProps) {
  const intl = useIntl();
  const [supplierCode, setSupplierCode] = useState(names?.code ?? "");
  const [name, setName] = useState(names?.name ?? "");
  const [missing, setMissing] = useState({ code: false, name: false });
  const [code, setCode] = useState<string>();
  const required = (isMissing: boolean) =>
    isMissing ? intl.formatMessage({ id: "suppliers.required" }) : undefined;

  async function submit() {
    const sent = { code: supplierCode.trim(), name: name.trim() };
    const lacks = { code: sent.code === "", name: sent.name === "" };
    setMissing(lacks);
    setCode(undefined);
    if (lacks.code || lacks.name) return;
    try {
      await onSend(sent);
    } catch (error) {
      setCode(codeOf(error));
    }
  }

  return (
    <ActionForm
      label={label}
      action={action}
      code={code}
      message={supplierError}
      onSubmit={submit}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "suppliers.code" })}
        hint={intl.formatMessage({ id: "suppliers.codeHint" })}
        autoComplete="off"
        maxLength={64}
        value={supplierCode}
        error={required(missing.code)}
        onChange={(event) => {
          setSupplierCode(event.target.value);
        }}
      />
      <TextField
        label={intl.formatMessage({ id: "suppliers.name" })}
        hint={intl.formatMessage({ id: "suppliers.nameHint" })}
        autoComplete="off"
        maxLength={200}
        value={name}
        error={required(missing.name)}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
    </ActionForm>
  );
}
