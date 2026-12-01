import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import "./index.css";

import "bootstrap/dist/css/bootstrap.min.css";

// Os fluxos que usam modais importam a implementação junto da própria rota.
if (new URLSearchParams(window.location.search).get("diagnostico") === "1") {
  performance.mark("portal:entrada-js");
}

ReactDOM.createRoot(document.getElementById("root")).render(
  <BrowserRouter>
    <App />
  </BrowserRouter>
);
