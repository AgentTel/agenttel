import { afterEach } from 'vitest';
import '@testing-library/jest-dom/vitest';

// jsdom has no matchMedia. The theme and reduced-motion hooks and the sidebar
// (useMediaQuery) read it, so give every test a quiet one: listeners are
// accepted and ignored, a min-width query matches as jsdom's 1024 px window
// would (so the sidebar is shown, as from md up), and no other query matches.
if (!window.matchMedia) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string): MediaQueryList => {
      const minWidth = /^\(min-width: (\d+)px\)$/.exec(query);
      return {
        matches: minWidth != null && Number(minWidth[1]) <= window.innerWidth,
        media: query,
        onchange: null,
        addEventListener: () => {},
        removeEventListener: () => {},
        addListener: () => {},
        removeListener: () => {},
        dispatchEvent: () => false,
      };
    },
  });
}

// Node 22+ has its own localStorage global, which shadows jsdom's and, without
// --localstorage-file, has no methods. Give tests a working in-memory Storage
// when that happens, so local runs behave like CI (Node 20).
function memoryStorage(): Storage {
  let items = new Map<string, string>();
  return {
    get length() { return items.size; },
    clear: () => { items = new Map(); },
    getItem: (key: string) => items.get(key) ?? null,
    key: (index: number) => Array.from(items.keys())[index] ?? null,
    removeItem: (key: string) => { items.delete(key); },
    setItem: (key: string, value: string) => { items.set(key, String(value)); },
  };
}

for (const name of ['localStorage', 'sessionStorage'] as const) {
  let works = false;
  try {
    globalThis[name].setItem('__probe', '1');
    globalThis[name].removeItem('__probe');
    works = true;
  } catch { /* replaced below */ }
  if (!works) {
    const storage = memoryStorage();
    Object.defineProperty(globalThis, name, { configurable: true, value: storage });
    Object.defineProperty(window, name, { configurable: true, value: storage });
  }
}

// Components keep UI state (collapsed panels, chosen tabs) in storage; never let
// one test's clicks decide how the next test's component starts.
afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
