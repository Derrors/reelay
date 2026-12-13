# 管理台设计规范 · 胶片检片台（Screening Desk）

黑曜胶片暗房（深色默认）+ 放映机灯丝琥珀主操作色（`#e5a93c` 配深墨文字）+ 品牌胶片青（`#49c9b6`）状态色；同时提供冲印室暖白浅色主题，支持随时切换。新页面与改动请遵循本规范，保证全站气质一致。

## 导航与页面结构

- **桌面端顶部电影片头栏（56px）**：取消常驻左侧边栏，左侧放置官方胶片接力徽标 `BrandMark` 与衬线字标 `REELAY`，中间排列主航道（检片台、任务流水、媒体库、追剧订阅、115 目录、设置 + 更多菜单），右侧收纳「系统脉搏」浮层（Worker/连接状态与通知队列）及 `⌘K` 全局命令检索。
- **首页即检片台（`/dashboard`）**：桌面端采用非对称主从分诊工作台（左 36% 胶片片条队列 + 右 64% 大画幅检片舞台 + 底部 35mm 胶片接力轨），支持 `J/K` 切条与 `Enter` 快捷转存；队列清空时切换为当日吞吐与链路健康静默台。
- **其余标准页面**：使用 `components/app/Page`（衬线页标题、单行紧凑页头、最大宽度 `1360px`），块内容用 `components/app/Panel` 或单层表面分组（禁止面板内嵌套带边框子卡片），追剧订阅页使用 35mm 编号季集连续轨（`EpisodeProgress`），批量待审批页采用 35mm 规格卡与实底吸顶批处理条，详情与编辑用实底右侧抽屉 `Sheet`（不透底层文字）。
- **过片与入轨动效**：`J / K` 切帧沿切换方向短程到位（220ms）并伴随左侧 35mm 片门指示条平滑滑移；批准转存后任务立即乐观入轨至底部「正在接力转存」并触发青蓝脉冲（`animate-reel-dock`），顶栏浮层从触发点方向展开（`animate-popover-in`）；全部动效服从 `prefers-reduced-motion`。
- **居中弹窗**：只用于确认（`lib/confirm.ts` 的 `confirmDialog`）以及「左边填、右边看结果」的工具与预览弹窗；其余长表单放在页面或 `Sheet` 中。

## 加载、空状态与出错

- 加载中用 `ui/skeleton`；没有数据用 `EmptyState`，说明之后会出现什么。
- 读取失败用 `ErrorState`（原因 + 重试），不要显示成「还没有数据」或一直转圈；已有数据时刷新失败，用 `RefreshError` 在内容上方提示一行，数据照常显示。自动刷新失败不要反复弹 toast。
- toast 只用于用户刚做的操作的结果。

## 颜色

- 只使用语义变量：`bg-background`/`bg-card`/`bg-muted`/`bg-sidebar`、`text-foreground`/`text-muted-foreground`/`text-faint`、`border-border`、`primary`/`success`/`warning`/`destructive`/`info` 及其 `*-ink` 变体。
- 深色模式（默认）：底色 `#0e0f11`、队列面 `#15171b`、舞台面 `#1a1d22`、暖象牙文字 `#f3efe6`、琥珀主色 `#e5a93c`（按钮文字 `#171207`）、胶片青 `#49c9b6`、安全灯红 `#e05a52`。
- 浅色模式：暖白纸面 `#f5f2eb`、次级面 `#ebe6dc`、主面 `#fcfbf8`、深炭墨字 `#191714`、锻金琥珀 `#d99520`、深松石青 `#167a6e`。
- 状态色统一走 `lib/status.ts` 的 `Tone` 与 `TONE_CLASS`：任务状态用 `StatusBadge`，连接与凭证状态用 `connectionMeta`，其他徽标用 `ToneBadge`。
- 不写死 `bg-white`、`text-gray-*` 或十六进制颜色（品牌图标与海报高对比角标除外），改动后须在深色与浅色两种模式下检查对比度。

## 文字与几何语言

- 展示标题与片名用衬线体 `font-serif`（22–28px 粗体）；块标题 14px 半粗；正文 13.5–14px；辅助信息 12px `text-muted-foreground` 或 `text-faint`（确保小字对比度 ≥ 4.5:1）。
- 季集码、体积、置信度、落盘路径、版本号统一用等宽字体 `font-mono` 与 `tabular-nums`。
- 圆角收紧为 35mm 胶片切角比例：标签 `rounded-sm`（3px）、控件 `rounded-md`（4px）、卡片与面板 `rounded-lg`（6px）、浮层 `rounded-xl`（8px）。分组优先用空间、色调表面与 1px 细线，避免多层边框卡片嵌套。
- 图标统一 lucide，常规尺寸 `size-4`。

## 表单与媒体内容

- 表单用 `components/app/Field`、`app/Select`、`ui/switch`、`Segmented`；界面只出现中文标签，不暴露后端内部枚举值。
- 有未保存修改时给出明确提示与保存入口，离开页面前确认；危险操作使用 `destructive` 并在必要时二次确认。
- 媒体库与海报使用 `PosterCard` 与 `MediaCover`（TMDB 海报缺失时自动生成文字封面）；时间默认显示相对时间，悬停 `title` 显示完整时间。

## 响应式

- 桌面端（`lg` 及以上）使用顶部 56px 电影片头栏，吸顶条使用 `lg:top-14` 或 `lg:top-[4.25rem]` 避让顶栏。
- 移动端（`< lg`）使用顶栏 + 底部浮动 Dock + 左侧「全部页面」抽屉；可点击区域不小于 36px（`min-h-9 sm:min-h-8`），页面底部预留 Dock 与安全区留白。
