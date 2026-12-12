import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import "./index.css";
import { App } from "./app/App";
import { applyTheme, storedThemeChoice } from "./app/theme";

const root = document.getElementById("root");
if (root === null) throw new Error("index.html has no #root element");

// Before the first render, so the page never flashes the wrong theme.
applyTheme(storedThemeChoice());

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
