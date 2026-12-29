import type { Meta, StoryObj } from "@storybook/react-vite";

import { Button } from "./Button";
import { Tooltip } from "./Tooltip";

const meta = {
  title: "Components/Tooltip",
  component: Tooltip,
  args: {
    content: "Erro percentual absoluto médio das últimas 8 semanas",
    children: <Button variant="ghost">MAPE</Button>,
  },
} satisfies Meta<typeof Tooltip>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
export const Open: Story = { args: { defaultOpen: true } };
