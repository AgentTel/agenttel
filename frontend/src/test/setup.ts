import '@testing-library/jest-dom/vitest';

// jsdom has no matchMedia. The theme and reduced-motion hooks read it, so give
// every test a quiet one: no query matches, listeners are accepted and ignored.
if (!window.matchMedia) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string): MediaQueryList => ({
      matches: false,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}
