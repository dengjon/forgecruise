import { defineConfig } from "vite";

const apiOrigin = process.env.FORGECRUISE_API_ORIGIN ?? "http://127.0.0.1:8787";
const usePolling = process.env.FORGECRUISE_WATCH_POLLING === "1";

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    ...(usePolling ? { watch: { usePolling: true, interval: 250 } } : {}),
    proxy: {
      "/v1": {
        target: apiOrigin,
        changeOrigin: false,
      },
      "/healthz": {
        target: apiOrigin,
        changeOrigin: false,
      },
    },
  },
});
