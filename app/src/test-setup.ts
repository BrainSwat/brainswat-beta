// Newer Node versions have a `navigator` of their own that cannot be assigned; the tests put a stand-in there.
Object.defineProperty(globalThis, "navigator", { value: globalThis.navigator, writable: true, configurable: true });
