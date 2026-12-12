/**
 * The shell's strings, in pt-BR (the `lang` of index.html). #84 moves them into the FormatJS
 * catalogues; until then they live here, never inline in components.
 */
export const messages = {
  productName: "Horizon",
  skipToContent: "Pular para o conteúdo",
  mainNavigation: "Navegação principal",
  apiVersion: "Versão da API",
  theme: { label: "Tema", light: "Claro", dark: "Escuro", system: "Sistema" },
  home: {
    navLabel: "Início",
    title: "Bem-vindo ao Horizon",
    intro:
      "Previsão de demanda e S&OP para o seu negócio. As telas de dados, previsão e planejamento chegam aqui.",
  },
} as const;
