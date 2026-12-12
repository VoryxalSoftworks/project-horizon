import type { Meta, StoryObj } from "@storybook/react-vite";

import { Badge } from "./Badge";
import { Button } from "./Button";
import { Card } from "./Card";

const meta = {
  title: "Components/Card",
  component: Card,
  args: {
    title: "Acurácia da previsão",
    children: "MAPE de 12,4 % nas últimas 8 semanas, 1,1 ponto melhor que o ciclo anterior.",
  },
} satisfies Meta<typeof Card>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
export const WithActions: Story = {
  args: {
    actions: (
      <Button size="sm" variant="secondary">
        Ver detalhes
      </Button>
    ),
  },
};
export const WithBadge: Story = {
  args: { title: "Ciclo de S&OP de janeiro", actions: <Badge tone="success">Aprovado</Badge> },
};
export const Untitled: Story = { args: { title: undefined } };
