# MS-Agent website

Bilingual project website: [中文](https://modelscope.github.io/ms-agent/) · [English](https://modelscope.github.io/ms-agent/en/).

## Development

Use Node.js 24 and the public npm registry configured in `.npmrc`.

```bash
cd website
npm ci
npm run build
npm run check
npm run preview -- --port 4321
```

Open `http://127.0.0.1:4321/ms-agent/`. For live updates, use `npm run dev -- --port 4321`.

Edit bilingual copy in `src/data/content.ts`, sections in `src/components/`, and styling in `src/styles/global.css`. Media files and captions are in `public/media/`; `manifest.json` records their provenance. The site is static and requires no model credentials or backend service.

## Showcase / 展台模式

Use **Showcase** in the navigation or the tour button below the introduction. You can also open `/ms-agent/?showcase=1` (Chinese) or `/ms-agent/en/?showcase=1` (English). Ordinary visits keep the scrolling website. The tour reuses its nine sections and fits them to a landscape display; smaller screens retain scrollable chapters.

- Chapters loop automatically, with 12, 20 (default), or 30 seconds per chapter. The muted product video is allowed to finish before advancing.
- Use the chapter rail or arrow keys to navigate, the play button or Space to pause/resume, F for fullscreen, and Escape or **Exit showcase** to return to the original reading position. In fullscreen, the browser may consume the first Escape to leave fullscreen.
- Interacting with content pauses the tour until explicitly resumed. Background tabs suspend the timer and video. Reduced-motion preferences start the tour paused and remove moving transitions and diagram loops.
- Presentation layout and motion live in `src/styles/showcase.css`; playback and lifecycle handling live in `src/scripts/showcase.ts`. No second copy of the product content is maintained.

点击导航栏的 **展台模式**，或首页介绍下方的导览按钮进入。也可以直接打开 `/ms-agent/?showcase=1`（中文）或 `/ms-agent/en/?showcase=1`（英文）。普通访问保持原来的滚动网页；展示模式复用九个章节，适配横屏显示器，手机端的长章节仍可滚动阅读。

- 默认每章停留 20 秒，可选 12 或 30 秒，末章后自动循环。产品演示视频静音完整播放后再切章。
- 通过底部章节栏或方向键切换，播放按钮或空格暂停/继续，F 进入全屏，Esc 或 **退出展示** 返回原来的阅读位置。全屏时浏览器可能先用一次 Esc 退出全屏。
- 操作内容会暂停轮播，需要主动恢复；切到后台时计时与视频暂停。系统开启“减少动态效果”时默认暂停自动播放，移除移动转场及循环图示动画。

### Browser regression checks / 浏览器回归检查

Build the site and serve the production preview in one terminal. 在一个终端中构建并启动生产预览：

```bash
npm run build
npm run preview -- --port 4322
```

Run the checks in another terminal. 在另一个终端中运行检查：

```bash
npx playwright install chromium
npm run test:showcase
```

To use an installed Chrome, run `PLAYWRIGHT_CHANNEL=chrome npm run test:showcase`. `SHOWCASE_URL` can override the default `http://127.0.0.1:4322/ms-agent/`. The checks cover playback, pause, wraparound, keyboard controls, exit restoration, reduced motion, video fallback, both languages, and desktop/mobile layouts. These browser checks are local; the Pages workflow continues to run the build and static checks.

如已安装 Chrome，可运行 `PLAYWRIGHT_CHANNEL=chrome npm run test:showcase`；用 `SHOWCASE_URL` 可覆盖默认预览地址。检查覆盖播放、暂停、循环、键盘操作、退出恢复、减少动态效果、视频回退、中英文及桌面/手机布局。浏览器检查在本地运行，Pages 工作流仍执行构建与静态检查。

## Deployment

The official repository maintains this site on the long-lived `website` branch. Open website pull requests against that branch. `.github/workflows/website-pages.yml` builds and checks pull requests; pushes to `website` build and publish only `website/dist` to GitHub Pages.

Pages uses GitHub Actions as its build source. The `github-pages` environment permits deployment only from the `website` branch. This workflow does not publish Python packages or container images. Website updates do not need to be merged into `main`.

Before publishing, run the build and checks, review both languages on desktop and mobile, and check tabs, navigation, copying, image enlargement, and video playback. Keep local research, capture files, credentials, and review records out of commits and public assets.

See [THIRD_PARTY.md](THIRD_PARTY.md) for licenses and attribution.
