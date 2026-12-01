import { cwd } from "node:process";
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ command, mode }) => {
  const url = loadEnv(mode, cwd()).VITE_API_URL;
  const apiOrigin = /^https?:\/\//.test(url || "") ? new URL(url).origin : null;
  return {
    plugins: [
      react(),
      {
        name: "preconectar-api",
        apply: "build",
        transformIndexHtml: {
          order: "pre",
          handler() {
            if (command !== "build" || !apiOrigin) return [];
            return [{ tag: "link", attrs: { rel: "preconnect", href: apiOrigin, crossorigin: true }, injectTo: "head-prepend" }];
          },
        },
      },
    ],
    test: {
      environment: "jsdom",
      setupFiles: "./src/test/setup.js",
    },
  };
});
