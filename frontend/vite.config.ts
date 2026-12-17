import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// During development the Vite dev server proxies API routes to the local FastAPI
// process so the browser sees a single same-origin (cookies + CSRF origin match).
// Production serves the compiled dist/ directly from FastAPI; the dev server is
// never the production service.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    // Emit hashed bundles under /static/ so the client-side /assets and
    // /assets/:assetId routes are free for the SPA fallback.
    assetsDir: 'static',
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/v1': { target: 'http://127.0.0.1:8787', changeOrigin: false },
      '/health': { target: 'http://127.0.0.1:8787', changeOrigin: false },
      '/api': { target: 'http://127.0.0.1:8787', changeOrigin: false },
    },
  },
});
