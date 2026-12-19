import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

// The existing panel loads one local, precompiled script. No Node server or CDN at runtime.
export default defineConfig({
  plugins: [vue(), tailwindcss()],
  build: {
    outDir: 'build',
    lib: { entry: 'src/main.ts', formats: ['iife'], name: 'DeskPierOverview', fileName: () => 'overview.js' },
  },
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
})
