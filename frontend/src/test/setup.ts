import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

// Browser APIs antd uses that jsdom doesn't have.
window.matchMedia = (query: string) =>
  ({
    matches: false,
    media: query,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }) as unknown as MediaQueryList;
window.ResizeObserver = class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

afterEach(cleanup);
