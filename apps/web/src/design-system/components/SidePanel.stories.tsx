import type { Meta, StoryObj } from "@storybook/react-vite";

import { SidePanel } from "./SidePanel";

const meta = {
  title: "Components/SidePanel",
  component: SidePanel,
  args: {
    title: "Comentários",
    description: "Bebidas, 04/01/2027",
    closeLabel: "Fechar",
    onClose: () => undefined,
    onReturnFocus: () => undefined,
    children: <p>O pedido da rede entrou nesta semana.</p>,
  },
} satisfies Meta<typeof SidePanel>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Open: Story = {};
export const WithoutDescription: Story = { args: { description: undefined } };
