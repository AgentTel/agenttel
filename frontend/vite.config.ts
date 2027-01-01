/// <reference types="vitest/config" />
import path from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: [
      { find: '@extensions', replacement: path.resolve(__dirname, 'src/extensions/index.ts') },
      { find: /^@\//, replacement: path.resolve(__dirname, 'src') + '/' },
    ],
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/health': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/ws': {
        target: 'ws://localhost:8000',
        ws: true,
      },
    },
  },
  build: {
    sourcemap: false,
    outDir: 'dist',
    rollupOptions: {
      output: {
        // Each chunk stays under Vite's 500 kB warning (src/__tests__/bundle-chunks.test.ts): ECharts'
        // series and components apart from its core, and Markdown rendering apart from the app.
        // 'echarts' holds echarts-for-react's core only: its full entry imports all of 'echarts', series
        // included, and in this chunk that would make 'echarts' and 'echarts-parts' import each other.
        manualChunks: {
          'echarts': ['echarts/core', 'echarts/renderers', 'echarts-for-react/lib/core'],
          'echarts-parts': ['echarts/charts', 'echarts/components'],
          'markdown': ['react-markdown', 'remark-gfm'],
          'react-vendor': ['react', 'react-dom', 'react-router-dom'],
        },
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    css: true,
    include: ['src/**/*.test.{ts,tsx}'],
  },
})
