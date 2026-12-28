export const ROUTES = { "sign-in": "/", status: "/", people: "/people", "people-passwords": "/people", "account-form": "/people", "account-form-saved": "/people", "account-form-refused": "/people", "pairing-not-connected": "/people", "pairing-not-accepted": "/people", "pairing-accepted": "/people", exports: "/exports", imports: "/imports", exceptions: "/exceptions", "exceptions-on-it": "/exceptions?state=on_it", "exceptions-export": "/exceptions?type=possible_duplicate&export=1", "compare-export": "/exceptions?compare=1&type=possible_duplicate&export=1", "exception-detail": "/exceptions/hold/9", browser: "/browser", "browser-opening": "/browser?sign_in=1", "browser-failed": "/browser?sign_in=1", "browser-closed": "/browser", "browser-waiting": "/browser", "browser-loading": "/browser?sign_in=1", "browser-two": "/browser?sign_in=1", "browser-refused": "/browser", transfer: "/transfer", "immich-check": "/immich-check", settings: "/settings", logs: "/logs", manage: "/manage",
  "setup-welcome": "/setup", "setup-address": "/setup", "setup-sign-in": "/setup", "setup-immich": "/setup", "setup-immich-refused": "/setup", "setup-people": "/setup",
  "setup-accounts": "/setup", "setup-pixels": "/setup", "setup-alerts": "/setup", "setup-done": "/setup", "setup-closed": "/setup" };
export const SIGNED_OUT_PAGES = ["sign-in"];
export const routeOf = (name) => ROUTES[name] ?? `/${name}`;

export const httpUrlOf = (url) => url.replace(/^ws(s?):/i, "http$1:");

export const LOOPBACK_HOSTS = ["127.0.0.1", "localhost"];

export function sameServer(url, base) {
  const own = new URL(base);
  return url.protocol === own.protocol && url.port === own.port && LOOPBACK_HOSTS.includes(url.hostname);
}

export function allowedRequest(url, base) {
  let u;
  try { u = new URL(url); } catch { return false; }
  return ["data:", "blob:", "about:"].includes(u.protocol) || sameServer(u, base);
}
