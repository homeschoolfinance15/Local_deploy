import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// `npm run dev` proxies API calls to a dev box (`uv run boxd serve --dev` on :8081).
// `npm run build` writes straight into boxd's package so boxd serves it.
const devBox = process.env.BOX_URL ?? "http://127.0.0.1:8081";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../../packages/boxd/src/boxd/static",
    emptyOutDir: true,
  },
  server: {
    // About imports Open WebUI's reviewed license files from build/open-webui/licenses.
    fs: { allow: [".", "../../build/open-webui/licenses"] },
    proxy: {
      "/api": devBox,
      "/v1": devBox,
      "/healthz": devBox,
    },
  },
});
