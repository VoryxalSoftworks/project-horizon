import type { Meta, StoryObj } from "@storybook/react-vite";

import { TextField } from "./TextField";

const meta = {
  title: "Components/TextField",
  component: TextField,
  args: { label: "Nome do cenário", placeholder: "Ex.: Black Friday 2027" },
} satisfies Meta<typeof TextField>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
export const WithHint: Story = { args: { hint: "Visível para todo o time de planejamento." } };
export const WithError: Story = {
  args: { defaultValue: "", error: "Informe um nome para o cenário.", required: true },
};
export const Disabled: Story = { args: { disabled: true, defaultValue: "Base 2027" } };
