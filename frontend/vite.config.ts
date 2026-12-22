import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import fs from 'fs';
import path from 'path';

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // Check if SSL certificates exist for HTTPS in development
  const certPath = path.resolve(__dirname, '../backend/certs/localhost+2.pem');
  const keyPath = path.resolve(__dirname, '../backend/certs/localhost+2-key.pem');
  const hasSSL = fs.existsSync(certPath) && fs.existsSync(keyPath);

  return {
    plugins: [react()],
    server: {
      port: 3000,
      // Enable HTTPS in development if certificates exist
      ...(mode === 'development' && hasSSL
        ? {
            https: {
              cert: fs.readFileSync(certPath),
              key: fs.readFileSync(keyPath),
            },
          }
        : {}),
      // Proxy API requests to backend
      proxy: {
        '/api': {
          target: 'https://127.0.0.1:8000',
          changeOrigin: true,
          secure: false, // Allow self-signed certificates
        },
      },
    },
    build: {
      outDir: 'dist',
      // Source maps in dev only — they're a source-code disclosure risk in prod.
      sourcemap: mode !== 'production',
      // Just above the largest chunk, so growth gets noticed.
      chunkSizeWarningLimit: 700,
      rolldownOptions: {
        output: {
          codeSplitting: {
            // Libraries change far less often than the app, so they get their
            // own chunks and stay cached across releases. entriesAware keeps
            // what only some pages use (tables, drag and drop, pickers) out of
            // the chunk the login page loads.
            groups: [
              {
                name: 'react',
                test: /node_modules\/(react|react-dom|react-router|scheduler|@tanstack)\//,
                priority: 1,
              },
              {
                name: 'vendor',
                test: /node_modules/,
                entriesAware: true,
                entriesAwareMergeThreshold: 20_000,
              },
            ],
          },
        },
      },
    },
    test: {
      environment: 'jsdom',
      setupFiles: './src/test/setup.ts',
      restoreMocks: true,
      // antd is slow to render under jsdom on a busy CI runner.
      testTimeout: 20_000,
    },
    resolve: {
      alias: {
        '@': path.resolve(__dirname, './src'),
      },
    },
  };
});
