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
  version: "0.2.0",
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
