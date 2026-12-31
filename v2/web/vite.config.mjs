import { defineConfig } from "vite";
import tw from "@tailwindcss/vite";
export default defineConfig({
  plugins: [tw()],
  esbuild: { jsx: "automatic" },
  resolve: { alias: { "@": process.cwd() + "/src" } },
});
