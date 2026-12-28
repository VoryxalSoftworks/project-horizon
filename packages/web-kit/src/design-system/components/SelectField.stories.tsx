import type { Meta, StoryObj } from "@storybook/react-vite";

import { SelectField } from "./SelectField";

const meta = {
  title: "Components/SelectField",
  component: SelectField,
  args: {
    label: "Plano",
    value: "profissional",
    onChange: () => undefined,
    children: (
      <>
        <option value="essencial">Essencial</option>
        <option value="profissional">Profissional</option>
      </>
    ),
  },
} satisfies Meta<typeof SelectField>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
export const WithError: Story = { args: { error: "Escolha um plano." } };
export const Disabled: Story = { args: { disabled: true } };
