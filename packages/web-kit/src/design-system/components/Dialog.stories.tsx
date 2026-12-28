import type { Meta, StoryObj } from "@storybook/react-vite";

import { Button } from "./Button";
import { Dialog } from "./Dialog";

const meta = {
  title: "Components/Dialog",
  component: Dialog,
  args: {
    trigger: <Button variant="secondary">Publicar plano</Button>,
    title: "Publicar o plano de janeiro?",
    description: "O plano fica visível para todas as áreas e entra no ciclo de S&OP.",
    closeLabel: "Fechar",
    children: (
      <div className="flex justify-end gap-2">
        <Button variant="secondary">Cancelar</Button>
        <Button>Publicar</Button>
      </div>
    ),
  },
} satisfies Meta<typeof Dialog>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Closed: Story = {};
export const Open: Story = { args: { defaultOpen: true } };
export const WithoutDescription: Story = { args: { defaultOpen: true, description: undefined } };
