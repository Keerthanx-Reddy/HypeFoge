// Dev-server proxy for API calls.
//
// When the frontend is served by `react-scripts start`, requests to /api
// are forwarded to the backend instead of hitting the React dev server
// (which answered login/upload calls with 404s). The target can be
// overridden with BACKEND_PROXY_URL (docker-compose sets it to
// http://backend:8000, where "localhost" would point at the frontend
// container itself). Production builds don't use this file.
const { createProxyMiddleware } = require("http-proxy-middleware");

const target =
  process.env.BACKEND_PROXY_URL ||
  (process.env.REACT_APP_BACKEND_URL || "").replace(/\/api$/, "").replace(/\/+$/, "") ||
  "http://localhost:8000";

module.exports = function setupProxy(app) {
  app.use(
    "/api",
    createProxyMiddleware({
      target,
      changeOrigin: true,
    })
  );
};
