import path from 'node:path'
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  base: '/static/app/',
  plugins: process.env.VITEST ? [react()] : [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  server: {
    proxy: {
      '/live': 'http://127.0.0.1:8766',
      '/health': 'http://127.0.0.1:8766',
      '/static/vera-icon.png': 'http://127.0.0.1:8766',
    },
  },
  build: {
    outDir: path.resolve(__dirname, '../static/app'),
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    rollupOptions: {
      output: {
        entryFileNames: 'workbench.js',
        chunkFileNames: 'chunks/[name]-[hash].js',
        assetFileNames: (assetInfo) => {
          if (assetInfo.name && assetInfo.name.endsWith('.css')) {
            return 'workbench.css'
          }
          return 'assets/[name]-[hash][extname]'
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    css: false,
    setupFiles: ['./src/__tests__/setup.ts'],
    testTimeout: 15_000,
  },
})
