// A nicer public address for the MCP server on Modal. Forwards every request as is; passes the
// caller's IP and the public host on, so the rate limit counts callers, not this Worker, and the
// landing page shows this address.
const ORIGIN = "https://lukas-kotol--czech-open-data.us-east.modal.run";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    headers.set("X-Forwarded-For", request.headers.get("CF-Connecting-IP") || "");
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
