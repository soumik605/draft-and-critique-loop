import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In dev, API calls go through Vite's proxy to the FastAPI backend, so no CORS setup is needed.
const API = process.env.API_URL || "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/solve": API,
      "/health": API,
      "/examples": API,
    },
  },
});
