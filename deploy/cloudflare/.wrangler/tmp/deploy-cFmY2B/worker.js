var __defProp = Object.defineProperty;
var __name = (target, value) => __defProp(target, "name", { value, configurable: true });

// worker.js
var ORIGIN = "https://lukas-kotol--czech-open-data.us-east.modal.run";
var PUBLIC = "https://mcp.czech-open-data.workers.dev";
var AGENT_CARD = {
  name: "Czech Open Data",
  description: "Search ~30 000 Czech open datasets (data.gov.cz, the National Open Data Catalog) and query their data with SQL. Free, no key. Speaks MCP (streamable HTTP) at the url below, not A2A.",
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
      examples: ["dopravn\xED nehody podle kraj\u016F", "population by municipality"]
    },
    {
      id: "query_data",
      name: "Query data with SQL",
      description: "Load a CSV, Excel, JSON or ZIP distribution and query it with DuckDB SQL.",
      tags: ["sql", "duckdb", "statistics"]
    },
    {
      id: "area_report",
      name: "Report on a place",
      description: "Key figures for a Czech municipality, district or region, compared with Czechia.",
      tags: ["region", "municipality", "demographics"],
      examples: ["Kraj Vyso\u010Dina", "Brno"]
    },
    {
      id: "catalog_changes",
      name: "What changed in the catalog",
      description: "Datasets added or updated in data.gov.cz recently.",
      tags: ["catalog", "updates"]
    }
  ],
  additionalInterfaces: [{ url: `${PUBLIC}/mcp`, transport: "MCP-streamable-http" }]
};
async function logRequest(request, url) {
  const cf = request.cf || {};
  const entry = {
    method: request.method,
    path: url.pathname,
    ua: request.headers.get("User-Agent"),
    country: cf.country,
    network: cf.asOrganization,
    asn: cf.asn
  };
  if (request.method === "POST" && url.pathname === "/mcp") {
    try {
      const body = await request.clone().json();
      const message = Array.isArray(body) ? body[0] : body;
      entry.rpc = message?.method;
      if (message?.method === "tools/call") entry.tool = message.params?.name;
      if (message?.method === "initialize") entry.client = message.params?.clientInfo;
    } catch {
    }
  }
  console.log(JSON.stringify(entry));
}
__name(logRequest, "logRequest");
var worker_default = {
  async fetch(request, env) {
    const url = new URL(request.url);
    await logRequest(request, url);
    if (url.pathname === "/.well-known/agent-card.json" || url.pathname === "/.well-known/agent.json") {
      return Response.json(AGENT_CARD, {
        headers: { "Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600" }
      });
    }
    const headers = new Headers(request.headers);
    headers.set("X-Client-IP", request.headers.get("CF-Connecting-IP") || "");
    headers.set("X-Proxy-Secret", env.PROXY_SECRET || "");
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");
    headers.delete("Host");
    return fetch(ORIGIN + url.pathname + url.search, {
      method: request.method,
      headers,
      body: ["GET", "HEAD"].includes(request.method) ? void 0 : request.body,
      redirect: "manual"
    });
  }
};
export {
  worker_default as default
};
//# sourceMappingURL=worker.js.map
