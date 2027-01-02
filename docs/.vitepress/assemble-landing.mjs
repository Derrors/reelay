// 把定稿的独立营销首页 landing/index.html 装配到 VitePress 产物根：
// - landing/index.html 覆盖文档站首页 dist/index.html（文档子页面与深链保持不变）
// - 静态图片与图标从唯一真源（docs/assets/、web/public/icon-512.png）显式按清单拷贝进 dist/assets/
// 必须在 check-links.mjs 之前运行，以便链接检查覆盖装配后的 dist/index.html 及所有静态资源。
import { access, cp, mkdir, rm } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const docsRoot = path.resolve(here, '..');
const repoRoot = path.resolve(docsRoot, '..');
const dist = path.join(docsRoot, '.vitepress', 'dist');
const distAssets = path.join(dist, 'assets');
const landing = path.join(repoRoot, 'landing');

const landingAssets = [
  { from: path.join(docsRoot, 'assets', 'desk-dark.webp'), to: 'desk-dark.webp' },
  { from: path.join(docsRoot, 'assets', 'desk-light.webp'), to: 'desk-light.webp' },
  { from: path.join(docsRoot, 'assets', 'detail-dark.webp'), to: 'detail-dark.webp' },
  { from: path.join(docsRoot, 'assets', 'library-dark.webp'), to: 'library-dark.webp' },
  { from: path.join(docsRoot, 'assets', 'logo.svg'), to: 'logo.svg' },
  { from: path.join(docsRoot, 'assets', 'social-preview.png'), to: 'social-preview.png' },
  { from: path.join(docsRoot, 'assets', 'subscriptions-dark.webp'), to: 'subscriptions-dark.webp' },
  { from: path.join(repoRoot, 'web', 'public', 'icon-512.png'), to: 'icon-512.png' },
];

const landingIndex = path.join(landing, 'index.html');
await access(landingIndex).catch(() => {
  throw new Error(`缺少介绍页源文件：${path.relative(repoRoot, landingIndex)}`);
});

for (const { from } of landingAssets) {
  await access(from).catch(() => {
    throw new Error(`缺少介绍页静态资源源文件：${path.relative(repoRoot, from)}`);
  });
}

await rm(path.join(dist, 'index.html'), { force: true });
await cp(landingIndex, path.join(dist, 'index.html'));
await mkdir(distAssets, { recursive: true });
for (const { from, to } of landingAssets) {
  await cp(from, path.join(distAssets, to));
}

console.log(`landing 首页已装配到 dist/index.html，${landingAssets.length} 个资源已从真源拷贝到 dist/assets/`);
