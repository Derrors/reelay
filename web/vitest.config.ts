import path from 'node:path';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  resolve: { alias: { '@': path.resolve(import.meta.dirname, 'src') } },
  // 默认 node 环境：组件测试（*.test.tsx）用 react-dom/server 渲染成 HTML 断言；
  // 未安装 jsdom / happy-dom，需要真实 DOM 时先加依赖，再在文件顶部写 `// @vitest-environment jsdom`。
  test: { environment: 'node', include: ['src/**/*.test.{ts,tsx}'] },
});
