import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const target = env.HEADROOM_TARGET || "http://127.0.0.1:8090";
  const adminToken = (env.HEADROOM_ADMIN_TOKEN || "").trim();

  return {
    plugins: [react(), tailwindcss()],
    server: {
      host: "0.0.0.0",
      port: 5173,
      strictPort: true,
      proxy: {
        "/api": {
          target,
          changeOrigin: true,
          timeout: 0,
          proxyTimeout: 0,
          rewrite: (path) => path.replace(/^\/api/, ""),
          configure: (proxy) => {
            proxy.on("proxyReq", (proxyReq, req) => {
              // Inject proxy-side HEADROOM_ADMIN_TOKEN only when the client didn't pass one.
              if (adminToken && !req.headers.authorization) {
                proxyReq.setHeader("Authorization", `Bearer ${adminToken}`);
              }
            });
            proxy.on("proxyRes", (proxyRes) => {
              const ctype = String(proxyRes.headers["content-type"] || "");
              if (ctype.includes("text/event-stream")) {
                proxyRes.headers["cache-control"] = "no-cache";
                proxyRes.headers["x-accel-buffering"] = "no";
              }
            });
          },
        },
      },
    },
  };
});
