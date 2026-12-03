import { defineConfig } from "vite";

/** Origin of the API server started by `python -m gitscope`. */
const API_ORIGIN = "http://127.0.0.1:8767";

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": API_ORIGIN,
      "/healthz": API_ORIGIN,
    },
  },
});
