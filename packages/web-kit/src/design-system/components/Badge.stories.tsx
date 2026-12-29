import type { Meta, StoryObj } from "@storybook/react-vite";

import { Badge } from "./Badge";

const meta = {
  title: "Components/Badge",
  component: Badge,
  args: { children: "Rascunho" },
  argTypes: {
    tone: {
      control: "inline-radio",
      options: ["neutral", "accent", "success", "warning", "danger"],
    },
  },
} satisfies Meta<typeof Badge>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Neutral: Story = {};
export const Accent: Story = { args: { tone: "accent", children: "Em revisão" } };
export const Success: Story = { args: { tone: "success", children: "Aprovado" } };
export const Warning: Story = { args: { tone: "warning", children: "Estoque baixo" } };
export const Danger: Story = { args: { tone: "danger", children: "Falhou" } };
