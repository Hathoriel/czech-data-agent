// A nicer public address for the MCP server on Modal. Forwards every request as is; passes the
// caller's IP on, so the rate limit counts callers, not this Worker, and the
// landing page shows this address.
const ORIGIN = "https://lukas-kotol--czech-open-data.us-east.modal.run";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    // Modal's proxy replaces X-Forwarded-For with this Worker's address, so the caller's IP
    // travels in X-Client-IP, trusted by the server only with the shared secret.
    headers.set("X-Client-IP", request.headers.get("CF-Connecting-IP") || "");
    headers.set("X-Proxy-Secret", env.PROXY_SECRET || "");
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");
    headers.delete("Host");
    return fetch(ORIGIN + url.pathname + url.search, {
      method: request.method,
      headers,
      body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
      redirect: "manual",
    });
  },
};
