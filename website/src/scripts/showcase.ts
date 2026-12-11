/** A presentation of the existing page: no cloned content, IDs, or second copy of product facts. */
const controls = document.querySelector<HTMLElement>('#showcase-controls')!;
const main = document.querySelector<HTMLElement>('#main')!;
const chapterButtons = [...controls.querySelectorAll<HTMLButtonElement>('[data-showcase-chapter]')];
const scenes = chapterButtons.map((button) => document.getElementById(button.dataset.showcaseChapter!)!);
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const compact = matchMedia('(max-width: 760px)');
const zh = document.documentElement.lang === 'zh-CN';
const toggle = controls.querySelector<HTMLButtonElement>('[data-showcase-toggle]')!;
const speed = controls.querySelector<HTMLSelectElement>('#showcase-speed')!;
const demoVideo = document.querySelector<HTMLVideoElement>('#demo-video')!;
const demoPicture = document.querySelector<HTMLElement>('[data-enlarge]')!;
const imageDialog = document.querySelector<HTMLDialogElement>('.image-dialog')!;
const notice = controls.querySelector<HTMLElement>('[data-showcase-notice]')!;
let active = false;
let playing = false;
let current = 0;
let elapsed = 0;
let lastTick = 0;
let frame = 0;
let part = -1;
let savedScroll = 0;
let returnFocus: HTMLElement | null = null;
let entryAnimation: Animation | undefined;
let exitAnimation: Animation | undefined;
let outgoing: HTMLElement | undefined;
let videoOwned = false;
let originalMuted = false;
let videoAttempt = 0;
let videoController: AbortController | undefined;
let lastVideoTime = 0;
let stalledFor = 0;

function cancelVideoAttempt() {
  videoAttempt++;
  videoController?.abort();
  videoController = undefined;
}

// A quick opening; denser diagrams and multi-tab sections get more reading time.
const automaticSeconds: Record<string, number> = {
  overview: 6,
  design: 12,
  harness: 10,
  autonomy: 7,
  demo: 8,
  applications: 8,
  evolution: 8,
  ecosystem: 10,
  'get-started': 10,
};
const duration = () => {
  const seconds = speed.value === 'auto' ? automaticSeconds[scenes[current].id] : Number(speed.value);
  const base = (seconds || 8) * 1000;
  // Let the existing demo finish instead of cutting it off at a chapter boundary.
  return scenes[current].id === 'demo' &&
    videoOwned &&
    !demoVideo.hidden &&
    Number.isFinite(demoVideo.duration)
    ? Math.max(base, (demoVideo.duration / Math.max(0.1, demoVideo.playbackRate)) * 1000 + 1000)
    : base;
};
const label = (key: 'play' | 'pause' | 'playing' | 'paused') =>
  ({
    play: zh ? '播放' : 'Play',
    pause: zh ? '暂停' : 'Pause',
    playing: zh ? '播放中' : 'Playing',
    paused: zh ? '已暂停' : 'Paused',
  })[key];

function setUrl(enabled: boolean) {
  const url = new URL(location.href);
  if (enabled) url.searchParams.set('showcase', '1');
  else url.searchParams.delete('showcase');
  history.replaceState(history.state, '', url);
}

function fit() {
  if (!active) return;
  const container = scenes[current].querySelector<HTMLElement>(':scope > .container')!;
  const scale = compact.matches
    ? 1
    : Math.min((main.clientWidth - 96) / 1280, (main.clientHeight - 32) / container.offsetHeight);
  scenes[current].style.setProperty('--scene-scale', String(Math.max(0.1, scale)));
}

function reservePanelSpace(scene: HTMLElement) {
  scene.querySelectorAll<HTMLElement>('[data-tab-group]').forEach((group) => {
    group.style.removeProperty('min-height');
    if (compact.matches) return;
    const panels = [...group.querySelectorAll<HTMLElement>('[data-panel]')];
    const hidden = panels.map((panel) => panel.hidden);
    let height = 0;
    panels.forEach((panel) => {
      panels.forEach((other) => {
        other.hidden = other !== panel;
      });
      height = Math.max(height, group.offsetHeight);
    });
    panels.forEach((panel, i) => {
      panel.hidden = hidden[i];
    });
    group.style.minHeight = `${height}px`;
  });
}

function updatePlayback() {
  toggle.setAttribute('aria-label', label(playing ? 'pause' : 'play'));
  toggle.title = `${label(playing ? 'pause' : 'play')}${zh ? '（空格）' : ' (Space)'}`;
  controls.querySelector<HTMLElement>('[data-showcase-pause-icon]')!.hidden = !playing;
  controls.querySelector<HTMLElement>('[data-showcase-play-icon]')!.hidden = playing;
  controls.querySelector<HTMLElement>('[data-showcase-state]')!.textContent = document.hidden
    ? zh
      ? '后台暂停'
      : 'In background'
    : label(playing ? 'playing' : 'paused');
  document.documentElement.classList.toggle('showcase-paused', !playing || document.hidden);
}

function stopVideo() {
  cancelVideoAttempt();
  if (!videoOwned && scenes[current].id !== 'demo') return;
  demoVideo.pause();
  demoVideo.hidden = true;
  demoPicture.hidden = false;
  if (videoOwned) demoVideo.muted = originalMuted;
  videoOwned = false;
}

function videoFallback() {
  demoVideo.pause();
  demoVideo.hidden = true;
  demoPicture.hidden = false;
  notice.textContent = zh
    ? '视频未能播放，可点击「播放演示」重试。'
    : 'Video unavailable. Select “Play demo” to retry.';
}

async function startVideo() {
  if (!active || !playing || document.hidden || scenes[current].id !== 'demo') return;
  if (!videoOwned) {
    originalMuted = demoVideo.muted;
    videoOwned = true;
    const source = demoVideo.querySelector('source')!;
    if (!source.hasAttribute('src')) {
      source.src = source.dataset.src!;
      demoVideo.load();
    }
    demoVideo.currentTime = 0;
  }
  demoVideo.muted = true;
  if (demoVideo.networkState === HTMLMediaElement.NETWORK_NO_SOURCE || demoVideo.error) demoVideo.load();
  demoVideo.hidden = false;
  demoPicture.hidden = true;
  stalledFor = 0;
  lastVideoTime = demoVideo.currentTime;
  cancelVideoAttempt();
  const attempt = videoAttempt;
  const controller = new AbortController();
  videoController = controller;
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const failure = new Promise<never>((_, reject) => {
    const fail = () => reject(new Error('Video unavailable'));
    demoVideo.addEventListener('error', fail, { signal: controller.signal });
    demoVideo.querySelector('source')!.addEventListener('error', fail, { signal: controller.signal });
    controller.signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')), {
      once: true,
    });
    timeout = setTimeout(fail, 8000);
  });
  try {
    await Promise.race([demoVideo.play(), failure]);
    if (attempt !== videoAttempt || !playing || !active || document.hidden) demoVideo.pause();
  } catch {
    if (attempt !== videoAttempt) return;
    videoFallback();
  } finally {
    clearTimeout(timeout);
    controller.abort();
    if (videoController === controller) videoController = undefined;
  }
}

function setPlaying(value: boolean) {
  playing = value;
  cancelAnimationFrame(frame);
  lastTick = performance.now();
  updatePlayback();
  if (value && !document.hidden) {
    notice.textContent = '';
    void startVideo();
    frame = requestAnimationFrame(tick);
  } else {
    cancelVideoAttempt();
    if (videoOwned) demoVideo.pause();
  }
}

function choreograph(progress: number) {
  const scene = scenes[current];
  const group = scene.querySelector<HTMLElement>('[data-tab-group]');
  const count = group?.querySelectorAll('[role=tab]').length || 0;
  const index = count
    ? Math.min(count - 1, Math.floor(progress * count))
    : Math.min(4, Math.floor(progress * 5));
  if (index === part) return;
  part = index;
  scene.dataset.beat = String(index);
  // Automatic changes never move keyboard focus. A visitor's interaction pauses the tour.
  if (group && !group.contains(document.activeElement)) {
    group.dispatchEvent(new CustomEvent('showcase:tab', { detail: index }));
    fit();
  }
}

function tick(now: number) {
  if (!active || !playing || document.hidden) return;
  const delta = Math.min(now - lastTick, 250);
  elapsed += delta;
  lastTick = now;
  let waitingForVideo = videoOwned && !demoVideo.hidden && !demoVideo.ended;
  if (waitingForVideo) {
    stalledFor = demoVideo.currentTime > lastVideoTime ? 0 : stalledFor + delta;
    lastVideoTime = demoVideo.currentTime;
    if (stalledFor >= 8000) {
      cancelVideoAttempt();
      videoFallback();
      waitingForVideo = false;
    }
  }
  // Buffering time must not shorten the clip; stalled media must not trap an unattended display.
  if (elapsed >= duration() && !waitingForVideo) show(current + 1);
  const progress = waitingForVideo
    ? Number.isFinite(demoVideo.duration)
      ? demoVideo.currentTime / demoVideo.duration
      : 0
    : Math.min(1, elapsed / duration());
  chapterButtons[current].style.setProperty('--chapter-progress', String(progress));
  if (!reducedMotion.matches) choreograph(progress);
  frame = requestAnimationFrame(tick);
}

function show(index: number, manual = false) {
  const direction = index < current ? -1 : 1;
  entryAnimation?.cancel();
  exitAnimation?.cancel();
  outgoing?.classList.remove('is-outgoing');
  const previous = scenes[current].classList.contains('is-current') ? scenes[current] : undefined;
  stopVideo();
  if (scenes[current].contains(document.activeElement)) toggle.focus({ preventScroll: true });
  scenes[current].classList.remove('is-current');
  scenes[current].inert = true;
  current = (index + scenes.length) % scenes.length;
  elapsed = 0;
  part = -1;
  const scene = scenes[current];
  if (previous && previous !== scene && !reducedMotion.matches) {
    outgoing = previous;
    previous.classList.add('is-outgoing');
    exitAnimation = previous.animate(
      [
        { opacity: 1, transform: 'translateX(0)' },
        { opacity: 0, transform: `translateX(${-direction * 16}px)` },
      ],
      { duration: 220, easing: 'ease-out', fill: 'forwards' },
    );
    exitAnimation.onfinish = () => previous.classList.remove('is-outgoing');
  }
  scene.classList.add('is-current');
  scene.inert = false;
  scene.scrollTop = 0;
  notice.textContent = '';
  chapterButtons.forEach((button, i) => {
    if (i === current) button.setAttribute('aria-current', 'step');
    else button.removeAttribute('aria-current');
    button.classList.toggle('is-complete', i < current);
    button.style.setProperty('--chapter-progress', '0');
  });
  controls.querySelector('[data-showcase-count]')!.textContent =
    `${String(current + 1).padStart(2, '0')} / 09`;
  controls.querySelector('[data-showcase-title]')!.textContent = chapterButtons[current]
    .querySelector('.chapter-label')!
    .textContent!.slice(2);
  reservePanelSpace(scene);
  fit();
  entryAnimation = scene.animate(
    reducedMotion.matches
      ? [{ opacity: 0.6 }, { opacity: 1 }]
      : [
          { opacity: 0, transform: `translateX(${direction * 40}px)`, clipPath: 'inset(0 3% 0 3%)' },
          { opacity: 1, transform: 'translateX(0)', clipPath: 'inset(0 0 0 0)' },
        ],
    { duration: reducedMotion.matches ? 120 : 650, easing: 'cubic-bezier(.16,1,.3,1)' },
  );
  if (manual) {
    setPlaying(false);
    document.querySelector('#announcer')!.textContent =
      `${current + 1} / 9 · ${controls.querySelector('[data-showcase-title]')!.textContent}`;
  } else if (playing) void startVideo();
}

function enter(trigger?: HTMLElement) {
  if (active) return;
  savedScroll = window.scrollY;
  returnFocus = trigger || (document.activeElement as HTMLElement);
  active = true;
  demoVideo.pause();
  controls.hidden = false;
  document.documentElement.classList.add('is-showcase');
  scenes.forEach((scene) => {
    scene.inert = true;
  });
  setUrl(true);
  show(0);
  toggle.focus({ preventScroll: true });
  setPlaying(!reducedMotion.matches);
  if (reducedMotion.matches)
    notice.textContent = zh
      ? '已减少动态效果，点击播放可开始。'
      : 'Reduced motion is on. Press play to start.';
}

function exit() {
  if (!active) return;
  setPlaying(false);
  stopVideo();
  active = false;
  entryAnimation?.cancel();
  exitAnimation?.cancel();
  document.documentElement.classList.remove('is-showcase', 'showcase-paused');
  scenes.forEach((scene) => {
    scene.classList.remove('is-current', 'is-outgoing');
    scene.inert = false;
    delete scene.dataset.beat;
    scene.style.removeProperty('--scene-scale');
    scene
      .querySelectorAll<HTMLElement>('[data-tab-group]')
      .forEach((group) => group.style.removeProperty('min-height'));
  });
  controls.hidden = true;
  setUrl(false);
  if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
  window.scrollTo({ top: savedScroll, behavior: 'instant' });
  returnFocus?.focus({ preventScroll: true });
}

async function fullscreen() {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    notice.textContent = zh
      ? '浏览器未允许全屏，可以使用浏览器菜单进入全屏。'
      : 'Fullscreen is unavailable. Try the fullscreen option in your browser menu.';
  }
}

document.querySelectorAll<HTMLButtonElement>('[data-showcase-start]').forEach((button) => {
  button.hidden = false;
  button.addEventListener('click', () => enter(button));
});
controls.querySelector('[data-showcase-exit]')!.addEventListener('click', exit);
controls.querySelector('[data-showcase-prev]')!.addEventListener('click', () => show(current - 1, true));
controls.querySelector('[data-showcase-next]')!.addEventListener('click', () => show(current + 1, true));
toggle.addEventListener('click', () => setPlaying(!playing));
chapterButtons.forEach((button, i) => button.addEventListener('click', () => show(i, true)));
controls.querySelector('[data-showcase-home]')!.addEventListener('click', (event) => {
  event.preventDefault();
  show(0, true);
});
const fullscreenButton = controls.querySelector<HTMLButtonElement>('[data-showcase-fullscreen]')!;
fullscreenButton.hidden = !document.fullscreenEnabled;
fullscreenButton.addEventListener('click', () => void fullscreen());
document.addEventListener('fullscreenchange', () => {
  fullscreenButton.setAttribute(
    'aria-label',
    document.fullscreenElement ? (zh ? '退出全屏' : 'Exit fullscreen') : zh ? '进入全屏' : 'Enter fullscreen',
  );
  fullscreenButton.title = `${fullscreenButton.getAttribute('aria-label')}${zh ? '（F）' : ' (F)'}`;
  fit();
});
speed.addEventListener('change', () => {
  elapsed = 0;
  part = -1;
  chapterButtons[current].style.setProperty('--chapter-progress', '0');
});

// Normal reading and product controls take precedence over the unattended tour.
main.addEventListener(
  'pointerdown',
  (event) => {
    if (!active) return;
    setPlaying(false);
    // A manual video/screenshot action takes ownership from the tour.
    if (videoOwned && (event.target as HTMLElement).closest('#demo')) {
      videoOwned = false;
      demoVideo.muted = originalMuted;
    }
  },
  { capture: true },
);
main.addEventListener('focusin', () => {
  if (active) setPlaying(false);
});
main.addEventListener(
  'wheel',
  () => {
    if (active) setPlaying(false);
  },
  { passive: true },
);
main.addEventListener(
  'touchstart',
  () => {
    if (active) setPlaying(false);
  },
  { passive: true },
);
main.addEventListener('click', (event) => {
  if (!active) return;
  const anchor = (event.target as HTMLElement).closest<HTMLAnchorElement>('a[href^="#"]');
  if (!anchor) return;
  const index = scenes.findIndex((scene) => `#${scene.id}` === anchor.getAttribute('href'));
  if (index >= 0) {
    event.preventDefault();
    show(index, true);
  }
});
document.addEventListener('keydown', (event) => {
  if (!active || imageDialog.open || event.altKey || event.metaKey || event.ctrlKey) return;
  const target = event.target as HTMLElement;
  if (event.key === 'Escape') {
    event.preventDefault();
    exit();
    return;
  }
  if (target.closest('input, select, textarea, [role=tab], [contenteditable=true], video')) return;
  if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
    event.preventDefault();
    show(current + (event.key === 'ArrowRight' ? 1 : -1), true);
  } else if (event.code === 'Space' && (!target.closest('button, a') || target === toggle)) {
    event.preventDefault();
    setPlaying(!playing);
  } else if (event.key.toLowerCase() === 'f') {
    event.preventDefault();
    void fullscreen();
  }
});
document.addEventListener('visibilitychange', () => {
  if (!active) return;
  cancelAnimationFrame(frame);
  updatePlayback();
  if (document.hidden) {
    cancelVideoAttempt();
    demoVideo.pause();
  } else if (playing) {
    lastTick = performance.now();
    void startVideo();
    frame = requestAnimationFrame(tick);
  }
});
window.addEventListener('pagehide', () => {
  cancelAnimationFrame(frame);
  cancelVideoAttempt();
  demoVideo.pause();
});
window.addEventListener('pageshow', () => {
  if (active && playing) setPlaying(true);
});
window.addEventListener('resize', () => {
  if (active) reservePanelSpace(scenes[current]);
  fit();
});
reducedMotion.addEventListener('change', () => {
  if (reducedMotion.matches) {
    entryAnimation?.finish();
    exitAnimation?.finish();
    if (active) setPlaying(false);
  }
});
const resizeObserver = new ResizeObserver(fit);
scenes.forEach((scene) => resizeObserver.observe(scene.querySelector(':scope > .container')!));
void document.fonts.ready.then(fit);

// Diagram activity stops outside the viewport and when the document is hidden.
const diagram = document.querySelector<HTMLElement>('.agent-diagram')!;
new IntersectionObserver(([entry]) => diagram.classList.toggle('motion-visible', entry.isIntersecting), {
  threshold: 0.2,
}).observe(diagram);
document.addEventListener('visibilitychange', () =>
  document.documentElement.classList.toggle('page-hidden', document.hidden),
);
if (new URLSearchParams(location.search).get('showcase') === '1') enter();
