// 역할: 프론트엔드 개발 서버와 빌드 설정 파일.
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  base: './',
  plugins: [
    react(),
    {
      name: 'quant-terminal-home',
      configureServer(server) {
        server.middlewares.use((request, response, next) => {
          const host = request.headers.host?.split(':')[0]
          if (request.method === 'GET' && request.url === '/' &&
              (host === '127.0.0.1' || host === 'localhost') && request.headers.accept?.includes('text/html')) {
            response.writeHead(302, { Location: 'http://127.0.0.1:8010', 'Cache-Control': 'no-store' })
            response.end()
            return
          }
          next()
        })
      },
    },
  ],
  server: {
    proxy: {
      '/api': 'http://localhost:8000',
      '/ws': {
        target: 'ws://localhost:8000',
        ws: true,
      },
    },
  },
})
