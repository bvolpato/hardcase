import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

// FastAPI serves index.html at / and the bundle under /static, so the build replaces ../static.
export default defineConfig({
  plugins: [react()],
  base: '/static/',
  build: {
    outDir: '../static',
    emptyOutDir: true,
    // Dependencies change less often than the app, so they get their own cacheable chunk.
    rolldownOptions: { output: { codeSplitting: { groups: [{ name: 'vendor', test: /node_modules/ }] } } },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8420',
        // The control API accepts mutations only from its own origin.
        headers: { origin: 'http://127.0.0.1:8420' },
      },
    },
  },
  test: { environment: 'node', include: ['src/**/*.test.{ts,tsx}'] },
});
