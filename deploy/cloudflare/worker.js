// A nicer public address for the MCP server on Modal. Forwards every request as is; passes the
// caller's IP on, so the rate limit counts callers, not this Worker, and the
// landing page shows this address.
const ORIGIN = "https://lukas-kotol--czech-open-data.us-east.modal.run";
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
  version: "0.2.1",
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
      description: "Key figures for a Czech municipality, district or region, compared with Czechia.",
      tags: ["region", "municipality", "demographics"],
      examples: ["Kraj Vysočina", "Brno"],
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

// One log line per request (Workers Logs, `wrangler tail`): who is calling. No IP is kept;
// the network's owner (ASN organization) and country are enough to tell crawlers from people.
async function logRequest(request, url) {
  const cf = request.cf || {};
  const entry = {
    method: request.method,
    path: url.pathname,
    ua: request.headers.get("User-Agent"),
    country: cf.country,
    network: cf.asOrganization,
    asn: cf.asn,
  };
  if (request.method === "POST" && url.pathname === "/mcp") {
    try {
      const body = await request.clone().json();
      const message = Array.isArray(body) ? body[0] : body;
      entry.rpc = message?.method;
      if (message?.method === "tools/call") entry.tool = message.params?.name;
      if (message?.method === "initialize") entry.client = message.params?.clientInfo;
    } catch {
      // not JSON: forward it anyway, the server answers the error
    }
  }
  console.log(JSON.stringify(entry));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    await logRequest(request, url);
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
