import type { Meta, StoryObj } from "@storybook/react-vite";
import { useState } from "react";

import { ThemeToggle, type ThemeChoice } from "./ThemeToggle";

const labels = { label: "Tema", light: "Claro", dark: "Escuro", system: "Sistema" };

const meta = {
  title: "Components/ThemeToggle",
  component: ThemeToggle,
  args: { value: "system", labels, onValueChange: () => undefined },
} satisfies Meta<typeof ThemeToggle>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {
  render: function Render(args) {
    const [value, setValue] = useState<ThemeChoice>(args.value);
    return <ThemeToggle {...args} value={value} onValueChange={setValue} />;
  },
};
export const Dark: Story = { args: { value: "dark" } };
