// A nicer public address for the MCP server: the Oracle VM, with Modal as the fallback.
// Answers what does not depend on the data itself (the MCP handshake, the tool list, the
// landing page) from static.json, so directory crawlers and health probes never reach the
// server; forwards tool calls and anything else as is, passing the caller's IP on, so the rate
// limit counts callers, not this Worker.
// static.json is written from the server's code by `czech-data-agent publish-worker`.
import STATIC from "./static.json";
// The page of the úřední desky server, which runs in the same Modal container at /uredni-desky/mcp.
import DESKY_PAGE from "./uredni-desky.html";
import DESKY_VIDEO from "./desky/video.mp4";
import DESKY_POSTER from "./desky/poster.jpg";
import DESKY_WHO_VIDEO from "./desky/who.mp4";
import DESKY_WHO_POSTER from "./desky/who.jpg";
import DESKY_CARD from "./desky/card.png";

// Tool calls go to env.ORIGIN (the always-on Oracle VM, deploy/oracle) when it is set, and to
// Modal when it is not or when the VM does not answer (down, restarting after a nightly push).
const MODAL = "https://lukas-kotol--czech-open-data.us-east.modal.run";
const PUBLIC = "https://mcp.czech-open-data.workers.dev";

// A2A discovery (https://a2a-protocol.org): crawlers and agent clients ask for this card. The
// server speaks MCP, not A2A, so the card describes the skills and points to the MCP endpoint.
// Served here, so a probe does not wake the Modal container.
const AGENT_CARD = {
  name: "Czech Open Data",
  description:
    "Search ~30 000 Czech open datasets (data.gov.cz, the National Open Data Catalog) and query " +
    "their data with SQL. Free, no key. Speaks MCP (streamable HTTP) at the url below, not A2A.",
  url: `${PUBLIC}/mcp`,
  version: "0.3.0",
  iconUrl: `${PUBLIC}/icon.png`,
  provider: { organization: "Hathoriel", url: "https://github.com/Hathoriel/czech-data-agent" },
  documentationUrl: "https://huggingface.co/spaces/Hathoriel/czech-open-data",
  capabilities: { streaming: false, pushNotifications: false },
  defaultInputModes: ["text/plain", "application/json"],
  defaultOutputModes: ["application/json"],
  skills: [
    {
      id: "search_datasets",
      name: "Find datasets",
      description: "Semantic search over the Czech open data catalog, in Czech or English.",
      tags: ["open-data", "czechia", "search", "catalog"],
      examples: ["dopravní nehody podle krajů", "population by municipality"],
    },
    {
      id: "query_data",
      name: "Query data with SQL",
      description: "Load a CSV, Excel, JSON or ZIP distribution and query it with DuckDB SQL.",
      tags: ["sql", "duckdb", "statistics"],
    },
    {
      id: "area_report",
      name: "Report on a place",
      description: "About 20 key figures for a Czech municipality, district or region (population, ageing, unemployment, municipal budget, housing, land use, turnout), compared with its region and Czechia.",
      tags: ["region", "municipality", "demographics"],
      examples: ["Kraj Vysočina", "Brno"],
    },
    {
      id: "csu_query",
      name: "ČSÚ statistics by place and year",
      description: "Fetch just the territories, years and indicators needed from ČSÚ DataStat.",
      tags: ["statistics", "czso", "datastat"],
      examples: ["index stáří Vysočina 2015–2025"],
    },
    {
      id: "catalog_changes",
      name: "What changed in the catalog",
      description: "Datasets added or updated in data.gov.cz recently.",
      tags: ["catalog", "updates"],
    },
  ],
  additionalInterfaces: [{ url: `${PUBLIC}/mcp`, transport: "MCP-streamable-http" }],
};

// The server's icon (assets/icon.png), for server.json and the MCP serverInfo.
const ICON_PNG = Uint8Array.from(atob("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"), (c) => c.charCodeAt(0));

const ROBOTS = `User-agent: *
Allow: /

# MCP server (streamable HTTP): ${PUBLIC}/mcp
# Agent card: ${PUBLIC}/.well-known/agent-card.json
`;

// The JSON-RPC message of a POST to the MCP endpoint, or null when it is not one.
async function rpcMessage(request) {
  try {
    return await request.clone().json();
  } catch {
    return null; // not JSON: forwarded anyway, the server answers the error
  }
}

// One log line per request (Workers Logs, `wrangler tail`): who is calling and whether Modal
// was woken. No IP is kept; the network's owner (ASN organization) and country are enough to
// tell crawlers from people.
function logRequest(request, url, body, answeredBy) {
  const cf = request.cf || {};
  const entry = {
    method: request.method,
    path: url.pathname,
    ua: request.headers.get("User-Agent"),
    country: cf.country,
    network: cf.asOrganization,
    asn: cf.asn,
    by: answeredBy,
  };
  const message = Array.isArray(body) ? body[0] : body;
  if (message && typeof message === "object") {
    entry.rpc = message.method;
    if (message.method === "tools/call") entry.tool = message.params?.name;
    if (message.method === "initialize") entry.client = message.params?.clientInfo;
  }
  console.log(JSON.stringify(entry));
}

const isMcpPath = (path) => path === "/mcp" || path === "/mcp/";
// Short addresses of the úřední desky server; all of them mean /uredni-desky/mcp.
const DESKY_ALIASES = new Set(["/desky", "/desky/", "/desky/mcp", "/desky/mcp/", "/uredni-desky", "/uredni-desky/"]);
const isDeskyPath = (path) => ["/uredni-desky", "/uredni-desky/", "/uredni-desky/mcp", "/uredni-desky/mcp/"].includes(path);

// What the server's GET routes answer (hosting.py): MCP clients asking /mcp for an event
// stream are declined, browsers and link previews get the page, health checks get JSON.
function page(request, url) {
  const accept = request.headers.get("Accept") || "";
  if (isMcpPath(url.pathname) && accept.includes("text/event-stream")) {
    return new Response(null, { status: 405, headers: { Allow: "POST" } });
  }
  if (isMcpPath(url.pathname) || accept.includes("text/html")) {
    return new Response(STATIC.landing_html, { headers: { "Content-Type": "text/html; charset=utf-8" } });
  }
  return Response.json(STATIC.health);
}

// MCP methods whose answer depends on the server, so they go to Modal unless static.json has
// it. Any other method is not MCP (crawlers send server/discover, subscriptions/listen, ...):
// the server would only say "Method not found", so the Worker says it without waking Modal.
const MCP_METHODS = new Set([
  "initialize", "ping", "tools/list", "tools/call", "resources/list", "resources/templates/list",
  "resources/read", "resources/subscribe", "resources/unsubscribe", "prompts/list", "prompts/get",
  "completion/complete", "logging/setLevel",
]);

// What the server says to a client that will not take JSON (the server answers in JSON only).
const NOT_ACCEPTABLE = {
  jsonrpc: "2.0",
  id: null,
  error: { code: -32600, message: "Not Acceptable: Client must accept application/json" },
};

// Whether the Accept header allows a JSON answer; no header, */* and application/* do.
function acceptsJson(request) {
  const accept = request.headers.get("Accept");
  if (!accept) return true;
  return /application\/json|\*\/\*|application\/\*/.test(accept);
}

// The answer to a handshake, list or non-MCP request, as the stateless server gives it, or
// null to forward the message to Modal (tool calls, batches, cursors, unknown protocol versions).
// snapshot: STATIC (czech-data-agent at /mcp) or STATIC.desky (úřední desky at /uredni-desky/mcp).
function staticAnswer(request, message, snapshot) {
  if (!message || typeof message !== "object" || Array.isArray(message)) return null;
  if (message.jsonrpc !== "2.0" || typeof message.method !== "string") return null;
  if (!(request.headers.get("Content-Type") || "").includes("application/json")) return null;
  if (!acceptsJson(request)) return Response.json(NOT_ACCEPTABLE, { status: 406 });
  const version = request.headers.get("mcp-protocol-version");
  if (version && !snapshot.protocol_versions.includes(version)) return null;

  if (!("id" in message)) {
    // A notification (initialized, cancelled): a stateless server only acknowledges it.
    return message.method.startsWith("notifications/") ? new Response(null, { status: 202 }) : null;
  }
  if (!MCP_METHODS.has(message.method)) {
    const error = { code: -32601, message: "Method not found", data: message.method };
    return Response.json({ jsonrpc: "2.0", id: message.id, error });
  }
  let result = null;
  if (message.method === "initialize") {
    const asked = message.params?.protocolVersion;
    const agreed = snapshot.protocol_versions.includes(asked) ? asked : snapshot.latest_protocol_version;
    result = { ...snapshot.initialize, protocolVersion: agreed };
  } else if (message.method === "ping") {
    result = {};
  } else if (message.method in snapshot.results && !message.params?.cursor) {
    result = snapshot.results[message.method];
  }
  return result && Response.json({ jsonrpc: "2.0", id: message.id, result });
}

// Crawlers, checkers and directory indexers: they connect but are not about to call a tool for
// someone, so they do not wake Modal (the same words as _PROBE_CLIENT in usage.py).
const PROBE = /probe|checker|harness|collector|indexer|crawler|spider|bot\b|scout|verif|mcpyp|mcp-index|concierge|inspector|scanner|monitor|uptime/i;
const WAKE_EVERY_MS = 60_000; // per Worker instance: a burst of connections wakes Modal once
let lastWake = 0;

// A client that connects (initialize) usually calls a tool once the person has asked and the
// model has picked one, 5-30 s later. Starting Modal now, in the background, means the tool
// call finds it awake or nearly so instead of waiting ~30 s for a cold start.
function wakeModal(request, body, env, ctx) {
  if (env.ORIGIN || !ctx) return; // the always-on server needs no waking
  const message = Array.isArray(body) ? body[0] : body;
  if (message?.method !== "initialize") return;
  const client = `${message.params?.clientInfo?.name || ""} ${request.headers.get("User-Agent") || ""}`;
  if (PROBE.test(client) || Date.now() - lastWake < WAKE_EVERY_MS) return;
  lastWake = Date.now();
  // GET / is the server's health check: cheap, and the container starts to answer it.
  const wake = fetch(MODAL + "/", { headers: { Accept: "application/json" } })
    .then((r) => console.log(JSON.stringify({ wake: "modal", status: r.status })))
    .catch((error) => console.log(JSON.stringify({ wake: "modal", error: String(error) })));
  ctx.waitUntil(wake);
}

// A response the Worker gives itself, or null to forward the request to Modal.
async function answerHere(request, url, env, ctx) {
  const mcpPost =
    request.method === "POST" && (isMcpPath(url.pathname) || url.pathname === "/" || isDeskyPath(url.pathname));
  const body = mcpPost ? await rpcMessage(request) : null;
  const response = localResponse(request, url, env, body);
  logRequest(request, url, body, response ? "worker" : "modal");
  if (response) wakeModal(request, body, env, ctx);
  return response;
}

const DESKY_FILES = {
  "/uredni-desky/video.mp4": [DESKY_VIDEO, "video/mp4"],
  "/uredni-desky/poster.jpg": [DESKY_POSTER, "image/jpeg"],
  "/uredni-desky/who.mp4": [DESKY_WHO_VIDEO, "video/mp4"],
  "/uredni-desky/who.jpg": [DESKY_WHO_POSTER, "image/jpeg"],
  "/uredni-desky/card.png": [DESKY_CARD, "image/png"],
};

// Safari plays a video only from a server that answers byte ranges.
function fileResponse(request, [data, type]) {
  const size = data.byteLength;
  const headers = { "Content-Type": type, "Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400" };
  const body = (start, end) => (request.method === "HEAD" ? null : data.slice(start, end));
  const range = /^bytes=(\d*)-(\d*)$/.exec(request.headers.get("Range") || "");
  if (!range || (!range[1] && !range[2])) return new Response(body(0, size), { headers });
  const start = range[1] ? Number(range[1]) : Math.max(0, size - Number(range[2]));
  const end = range[1] && range[2] ? Math.min(Number(range[2]), size - 1) : size - 1;
  if (start > end) return new Response(null, { status: 416, headers: { "Content-Range": `bytes */${size}` } });
  headers["Content-Range"] = `bytes ${start}-${end}/${size}`;
  return new Response(body(start, end + 1), { status: 206, headers });
}

function localResponse(request, url, env, body) {
  if (request.method === "POST") {
    if (body === null) return null;
    if (isDeskyPath(url.pathname)) return STATIC.desky ? staticAnswer(request, body, STATIC.desky) : null;
    return staticAnswer(request, body, STATIC);
  }
  if (request.method === "OPTIONS") {
    // CORS preflight: the server allows no cross-origin browser calls and says so with 405.
    return Response.json({ detail: "Method Not Allowed" }, { status: 405, headers: { Allow: "GET, POST, DELETE" } });
  }
  if (["GET", "HEAD"].includes(request.method) && DESKY_FILES[url.pathname]) {
    return fileResponse(request, DESKY_FILES[url.pathname]);
  }
  if (["GET", "HEAD"].includes(request.method) && isDeskyPath(url.pathname)) {
    if ((request.headers.get("Accept") || "").includes("text/event-stream")) {
      return new Response(null, { status: 405, headers: { Allow: "POST" } });
    }
    return new Response(DESKY_PAGE, { headers: { "Content-Type": "text/html; charset=utf-8" } });
  }
  if (["GET", "HEAD"].includes(request.method) && (url.pathname === "/" || isMcpPath(url.pathname))) {
    return page(request, url);
  }
  if (url.pathname === "/.well-known/agent-card.json" || url.pathname === "/.well-known/agent.json") {
    return Response.json(AGENT_CARD, {
      headers: { "Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600" },
    });
  }
  if (url.pathname === "/robots.txt") {
    // An API, not pages: crawlers and agents may read it all.
    return new Response(ROBOTS, {
      headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=86400" },
    });
  }
  if (url.pathname === "/icon.png" || url.pathname === "/favicon.ico") {
    return new Response(ICON_PNG, {
      headers: { "Content-Type": "image/png", "Cache-Control": "public, max-age=86400" },
    });
  }
  if (url.pathname === "/.well-known/glama.json" && env.GLAMA_CLAIM) {
    // Glama's connector ownership proof: the token from the Glama claim panel.
    return Response.json({ $schema: "https://glama.ai/mcp/schemas/connector.json", claim: env.GLAMA_CLAIM });
  }
  if (url.pathname.startsWith("/.well-known/")) {
    // OAuth discovery (oauth-protected-resource, oauth-authorization-server) and other probes:
    // the server needs no login, so answer here without waking Modal.
    return new Response("Not Found", { status: 404 });
  }
  if (["GET", "HEAD"].includes(request.method)) {
    // sitemap.xml, ads.txt, feeds, ...: the server has no other pages.
    return new Response("Not Found", { status: 404 });
  }
  return null;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (DESKY_ALIASES.has(url.pathname)) url.pathname = "/uredni-desky/mcp";
    const local = await answerHere(request, url, env, ctx);
    if (local) return local;
    const headers = new Headers(request.headers);
    // Modal's proxy replaces X-Forwarded-For with this Worker's address, so the caller's IP
    // travels in X-Client-IP, trusted by the server only with the shared secret.
    headers.set("X-Client-IP", request.headers.get("CF-Connecting-IP") || "");
    headers.set("X-Proxy-Secret", env.PROXY_SECRET || "");
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");
    headers.delete("Host");
    // Read once, so the same body can go to Modal if the VM does not take it.
    const body = ["GET", "HEAD"].includes(request.method) ? undefined : await request.arrayBuffer();
    const forward = (origin) =>
      fetch(origin + url.pathname + url.search, { method: request.method, headers, body, redirect: "manual" });
    if (!env.ORIGIN) return forward(MODAL);
    try {
      const response = await forward(env.ORIGIN);
      // Caddy answers 502 while the server restarts; 503/504/52x: the VM itself is unreachable.
      if (![502, 503, 504, 521, 522, 523, 524].includes(response.status)) return response;
      console.log(JSON.stringify({ fallback: "modal", status: response.status }));
    } catch (error) {
      console.log(JSON.stringify({ fallback: "modal", error: String(error) }));
    }
    return forward(MODAL);
  },
};
