import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// `npm run dev` proxies API calls to a dev Command Center (`uv run cc-api serve --dev`, :9000).
// `npm run build` writes into cc-api's package so cc-api serves it.
const cc = process.env.CC_URL ?? "http://127.0.0.1:9000";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../../packages/cc-api/src/cc_api/static",
    emptyOutDir: true,
  },
  server: {
    port: 5174,
    proxy: { "/api": cc, "/device": cc, "/healthz": cc },
  },
});
