import path from 'node:path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

// 部署在子路径时（如反代到 /reelay/）构建前设置 VITE_BASE_PATH；路由与 API 前缀都取 import.meta.env.BASE_URL。
export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: process.env.VITE_BASE_PATH || '/',
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, 'src'),
    },
  },
  build: {
    rolldownOptions: {
      output: {
        // 稳定第三方依赖独立分包：发版更新业务代码时，浏览器直接命中 /assets/* 的 immutable 强缓存。
        codeSplitting: {
          groups: [
            {
              name: 'vendor-react',
              test: /node_modules\/(react|react-dom|scheduler|react-router|react-router-dom)\//,
              priority: 20,
            },
            {
              name: 'vendor-ui',
              test: /node_modules\/(@radix-ui|lucide-react|sonner|next-themes|class-variance-authority|clsx|tailwind-merge|react-error-boundary)\//,
              priority: 10,
            },
          ],
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': {
        // 开发时可用 VITE_API_TARGET 指向其他后端（如演示数据实例）
        target: process.env.VITE_API_TARGET || 'http://127.0.0.1:28080',
        changeOrigin: true,
      },
    },
  },
});
