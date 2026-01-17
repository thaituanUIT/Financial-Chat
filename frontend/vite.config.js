import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss(), "@tailwindcss/postcss"],
  server: {
    allowedHosts: ['superperfect-harris-bounceably.ngrok-free.dev']
}
});
