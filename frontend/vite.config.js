import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    host: 'localhost',
    port: 5173,
    strictPort: true,
    cors: false,
    proxy: {
      '/api/': {
        target: 'http://127.0.0.1:8000',
        // Django compares Origin with the browser-facing Host, including port.
        changeOrigin: false,
      },
    },
  },
})
