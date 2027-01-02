import { h } from 'vue';
import { useData } from 'vitepress';
import DefaultTheme from 'vitepress/theme';
import type { Theme } from 'vitepress';
import logo from '../../assets/logo.svg';
import { base } from '../site.mjs';
import MermaidDiagram from './MermaidDiagram.vue';
import './custom.css';

export default {
  extends: DefaultTheme,
  Layout: () => {
    const { lang } = useData();
    return h(DefaultTheme.Layout, null, {
      'home-hero-image': () => h('div', { class: 'reelay-hero-mark' }, [
        h('img', { src: logo, alt: 'Reelay', width: 208, height: 208 }),
        h('p', lang.value === 'en' ? 'From messages to your media library' : '从消息流，到媒体库'),
      ]),
    });
  },
  enhanceApp({ app, router }) {
    app.component('MermaidDiagram', MermaidDiagram);
    if (typeof window !== 'undefined') {
      // 中文首页由 landing/index.html 装配为独立静态页，不在 VitePress 路由表中；
      // 拦截站内跳往站点根路径的 SPA 导航，改为整页加载静态首页。
      const landingPaths = new Set([base, base.replace(/\/$/, ''), `${base}index.html`]);
      router.onBeforeRouteChange = (to) => {
        const target = new URL(to, window.location.origin);
        if (target.origin === window.location.origin && landingPaths.has(target.pathname)) {
          window.location.assign(to);
          return false;
        }
      };
    }
  },
} satisfies Theme;
