import axios from "axios";

/**
 * Central API client.
 *
 * This module was missing from the repo (an over-broad `lib/` rule in
 * .gitignore swallowed frontend/src/lib/), so every page that imports
 * `../lib/api` failed to compile and login/upload never reached the server.
 *
 * Base URL resolution:
 *  - REACT_APP_BACKEND_URL (e.g. http://localhost:8000 or a deployed origin)
 *    not ending in /api gets "/api" appended; one already ending in /api is
 *    used as-is.
 *  - If the configured URL points at localhost but the page itself is NOT
 *    served from localhost (deployed site / preview host), it is ignored and
 *    relative "/api" is used instead — otherwise the browser would try to
 *    call the visitor's own machine and login/upload fail with network
 *    errors. In dev the CRA proxy (src/setupProxy.js) forwards "/api".
 */
function resolveBackendOrigin() {
  const raw = (process.env.REACT_APP_BACKEND_URL || "").trim().replace(/\/+$/, "");
  if (!raw) return "";

  let origin = raw.endsWith("/api") ? raw.slice(0, -"/api".length) : raw;

  try {
    const url = new URL(origin);
    const isLocalHost = ["localhost", "127.0.0.1", "::1"].includes(url.hostname);
    const pageHost = typeof window !== "undefined" ? window.location.hostname : "";
    const pageIsLocal = ["localhost", "127.0.0.1", "::1", ""].includes(pageHost);
    if (isLocalHost && !pageIsLocal) return "";
    origin = url.origin;
  } catch {
    // Not a parseable absolute URL — ignore it and fall back to relative.
    return "";
  }
  return origin;
}

const BACKEND_ORIGIN = resolveBackendOrigin();

export const API_BASE = BACKEND_ORIGIN ? `${BACKEND_ORIGIN}/api` : "/api";

const TOKEN_KEY = "hf_token";

const api = axios.create({
  baseURL: API_BASE,
  timeout: 30000,
});

// Attach the stored JWT to every request (previously each call site had to
// remember to set the Authorization header by hand).
api.interceptors.request.use((config) => {
  try {
    const token = localStorage.getItem(TOKEN_KEY);
    if (token && !config.headers?.Authorization) {
      config.headers = config.headers || {};
      config.headers.Authorization = `Bearer ${token}`;
    }
  } catch {
    /* localStorage unavailable (SSR/private mode) — send unauthenticated */
  }
  return config;
});

// A 401 means the stored token is expired/invalid: drop it so the app can
// send the user back through login instead of looping on a dead token.
// Login/signup 401s are just wrong credentials and must not be treated here.
api.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    const url = error?.config?.url || "";
    const isAuthAttempt = url.includes("/auth/login") || url.includes("/auth/signup");
    if (status === 401 && !isAuthAttempt) {
      try {
        localStorage.removeItem(TOKEN_KEY);
      } catch {
        /* ignore */
      }
    }
    return Promise.reject(error);
  }
);

/**
 * Turn a backend-relative file path like
 * "/api/files/raw/abc.mp4?token=..." into a URL the browser can load.
 * Returns null for empty input.
 */
export function apiFileUrl(path) {
  if (!path || typeof path !== "string") return null;
  if (/^(https?:)?\/\//i.test(path) || path.startsWith("blob:") || path.startsWith("data:")) {
    return path;
  }
  if (!BACKEND_ORIGIN) return path;
  return `${BACKEND_ORIGIN}${path.startsWith("/") ? path : `/${path}`}`;
}

/**
 * Extract a human-readable message from an axios error (or the synthetic
 * `{ response: { data } }` shape used by the XHR uploader). Handles plain
 * string `detail`, FastAPI 422 validation arrays, network failures and
 * timeouts — all of which previously surfaced as bare "Internal Server
 * Error" / generic failures on the login and upload screens.
 */
export function formatApiError(error, fallback = "Request failed") {
  const data = error?.response?.data;
  const status = error?.response?.status;

  if (data !== undefined && data !== null) {
    const detail = typeof data === "string" ? data : data?.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail
        .map((d) => (typeof d === "string" ? d : d?.msg || JSON.stringify(d)))
        .filter(Boolean)
        .join("; ");
    }
    if (detail && typeof detail === "object") {
      try {
        return JSON.stringify(detail);
      } catch {
        /* fall through */
      }
    }
    if (typeof data === "string" && data.trim()) return data.trim();
  }

  if (status === 413) return "The file is too large for the server to accept.";
  if (status === 503) return "The server is temporarily unavailable. Please try again in a moment.";

  if (error?.code === "ECONNABORTED" || /timeout/i.test(error?.message || "")) {
    return "The server took too long to respond. Please try again.";
  }
  if (!error?.response) {
    return "Cannot reach the server. Check that the backend is running (REACT_APP_BACKEND_URL).";
  }
  return fallback;
}

export default api;
