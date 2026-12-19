// 把定稿的独立营销首页 landing/ 装配到 VitePress 产物根：
// - landing/index.html 覆盖文档站首页 dist/index.html（文档子页面与深链保持不变）
// - landing/assets/* 合并进 dist/assets/（文件名固定，与 VitePress 哈希产物不冲突）
// 必须在 check-links.mjs 之后运行：链接检查针对的是 VitePress 原始文档首页。
import { cp, mkdir, rm } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const docsRoot = path.resolve(here, '..');
const repoRoot = path.resolve(docsRoot, '..');
const dist = path.join(docsRoot, '.vitepress', 'dist');
const landing = path.join(repoRoot, 'landing');

await rm(path.join(dist, 'index.html'), { force: true });
await cp(path.join(landing, 'index.html'), path.join(dist, 'index.html'));
await mkdir(path.join(dist, 'assets'), { recursive: true });
await cp(path.join(landing, 'assets'), path.join(dist, 'assets'), { recursive: true });

console.log('landing 首页已装配到 dist/index.html，资源已合并到 dist/assets/');
