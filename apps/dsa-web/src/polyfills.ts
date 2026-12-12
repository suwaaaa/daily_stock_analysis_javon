/**
 * Runtime polyfills for old Android WebView (Chromium < 80).
 *
 * Vite's `build.target` only transpiles syntax; it never polyfills runtime
 * APIs. The Android 10 WebView on the tablet is Chromium 79, which lacks
 * Object.hasOwn / Array.prototype.at / String.prototype.replaceAll /
 * crypto.randomUUID — referencing any of them throws at module init and the
 * page renders blank. This module must be imported before the app.
 */

const g = globalThis as Record<string, unknown>;

if (typeof (Object as unknown as { hasOwn?: unknown }).hasOwn !== 'function') {
  Object.defineProperty(Object, 'hasOwn', {
    value: (obj: unknown, key: PropertyKey) => Object.prototype.hasOwnProperty.call(obj, key),
    configurable: true,
    writable: true,
  });
}

interface AtCapable {
  at?: (index: number) => unknown;
}

const defineAt = (proto: object) => {
  const target = proto as AtCapable;
  if (typeof target.at === 'function') return;
  Object.defineProperty(proto, 'at', {
    value(this: { length: number; [index: number]: unknown }, index: number) {
      const len = this.length;
      const i = Math.trunc(index) || 0;
      const idx = i < 0 ? len + i : i;
      return idx < 0 || idx >= len ? undefined : this[idx];
    },
    configurable: true,
    writable: true,
  });
};

defineAt(Array.prototype);
defineAt(String.prototype);
// Typed arrays share the same surface in practice.
defineAt(Uint8Array.prototype);

if (typeof String.prototype.replaceAll !== 'function') {
  Object.defineProperty(String.prototype, 'replaceAll', {
    value(this: string, search: string | RegExp, replacement: string) {
      if (search instanceof RegExp) {
        return this.replace(
          search.global ? search : new RegExp(search.source, `${search.flags}g`),
          replacement,
        );
      }
      return this.split(String(search)).join(replacement);
    },
    configurable: true,
    writable: true,
  });
}

const cryptoObj = g.crypto as (Crypto & { randomUUID?: () => string }) | undefined;
if (cryptoObj && typeof cryptoObj.randomUUID !== 'function') {
  const bytes = (n: number) => {
    const arr = new Uint8Array(n);
    if (typeof cryptoObj.getRandomValues === 'function') {
      cryptoObj.getRandomValues(arr);
    } else {
      for (let i = 0; i < n; i += 1) arr[i] = Math.floor(Math.random() * 256);
    }
    return arr;
  };
  cryptoObj.randomUUID = () => {
    const b = bytes(16);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const hex = Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  };
}
