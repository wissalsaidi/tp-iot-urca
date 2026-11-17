import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development (npm run dev) the API is proxied to the platform container.
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://localhost:8070" } },
});
