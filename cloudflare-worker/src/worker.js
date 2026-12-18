const MAX_CACHE_BYTES = 20 * 1024 * 1024;
const MANIFEST_KEY = "meta:manifest";

function jsonResp(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function getManifestUrl(env) {
  const url = (env.MANIFEST_URL || "").trim();
  if (!url) {
    throw new Error("Missing MANIFEST_URL environment variable in Worker config");
  }
  return url;
}

function isSyncAuthorized(request, env, url) {
  const token = (env.SYNC_TOKEN || "").trim();
  if (!token) {
    return true;
  }
  const auth = request.headers.get("authorization") || "";
  if (auth === `Bearer ${token}`) {
    return true;
  }
  return url.searchParams.get("token") === token;
}

async function fetchManifestFromDrive(env) {
  const manifestUrl = getManifestUrl(env);
  const res = await fetch(manifestUrl, {
    redirect: "follow",
    headers: { Accept: "application/json", "Cache-Control": "no-cache" },
  });
  if (!res.ok) {
    throw new Error("Upstream manifest HTTP " + res.status);
  }
  const ct = (res.headers.get("content-type") || "").toLowerCase();
  const text = await res.text();
  if (ct.includes("text/html") && !text.trim().startsWith("{")) {
    throw new Error("Upstream returned HTML instead of manifest JSON");
  }
  const parsed = JSON.parse(text);
  if (!parsed || typeof parsed !== "object" || !parsed.files || typeof parsed.version !== "string") {
    throw new Error("Invalid site_manifest.json structure");
  }
  return parsed;
}

async function getManifest(env) {
  let manifest = await env.SITE_KV.get(MANIFEST_KEY, { type: "json" });
  let source = "KV";
  if (!manifest || !manifest.files) {
    manifest = await fetchManifestFromDrive(env);
    await env.SITE_KV.put(MANIFEST_KEY, JSON.stringify(manifest));
    source = "ORIGIN";
  }
  return { manifest, source };
}

async function fetchAssetBytes(entry, route) {
  const res = await fetch(entry.url, { redirect: "follow" });
  if (!res.ok) {
    throw new Error("Upstream asset HTTP " + res.status + " for " + route);
  }
  const ct = (res.headers.get("content-type") || "").toLowerCase();
  const expectedType = (entry.content_type || "application/octet-stream").toLowerCase();
  if (!expectedType.includes("text/html") && ct.includes("text/html")) {
    throw new Error("Unexpected HTML upstream for non-HTML route " + route);
  }
  const cl = Number(res.headers.get("content-length") || "0");
  if (cl > MAX_CACHE_BYTES) {
    throw new Error("Asset exceeds KV cache bound: " + cl);
  }
  const buf = await res.arrayBuffer();
  if (buf.byteLength > MAX_CACHE_BYTES) {
    throw new Error("Asset body exceeds KV cache bound: " + buf.byteLength);
  }
  return buf;
}

export default {
  async fetch(request, env, ctx) {
    const startMs = Date.now();
    const url = new URL(request.url);
    const route = url.pathname || "/";
    const workerName = (env.WORKER_NAME || "bili-clipper-archive").trim();

    if (
      request.method !== "GET" &&
      request.method !== "HEAD" &&
      !(route === "/_sync" && request.method === "POST")
    ) {
      return new Response("Method Not Allowed", { status: 405 });
    }

    try {
      if (route === "/_health") {
        const manifest = await env.SITE_KV.get(MANIFEST_KEY, { type: "json" });
        return jsonResp({
          ok: true,
          worker: workerName,
          version: manifest?.version || null,
          file_count: manifest?.files ? Object.keys(manifest.files).length : 0,
        });
      }

      if (route === "/_sync") {
        if (!isSyncAuthorized(request, env, url)) {
          return jsonResp({ ok: false, error: "Unauthorized" }, 401);
        }
        const manifest = await fetchManifestFromDrive(env);
        await env.SITE_KV.put(MANIFEST_KEY, JSON.stringify(manifest));

        const entries = Object.entries(manifest.files || {});
        // Prioritize core routes first, keep subrequests bounded below Worker limit
        entries.sort((a, b) => {
          const priority = (r) => (r === "/" || r === "/index.html" ? 0 : r === "/data/registry.json" ? 1 : 2);
          return priority(a[0]) - priority(b[0]);
        });

        let warmed = 0;
        let alreadyCached = 0;
        let deferred = 0;
        const MAX_PREWARM = 12;

        for (const [r, entry] of entries) {
          const assetKey = "asset:" + entry.hash + ":" + r;
          const exists = await env.SITE_KV.get(assetKey, { type: "arrayBuffer" });
          if (exists !== null) {
            alreadyCached++;
            continue;
          }
          if (warmed >= MAX_PREWARM) {
            deferred++;
            continue;
          }
          const buf = await fetchAssetBytes(entry, r);
          await env.SITE_KV.put(assetKey, buf);
          warmed++;
        }

        console.log(
          JSON.stringify({
            event: "site_sync",
            version: manifest.version,
            total_routes: entries.length,
            warmed,
            already_cached: alreadyCached,
            deferred,
            elapsed_ms: Date.now() - startMs,
          })
        );
        return jsonResp({
          ok: true,
          version: manifest.version,
          total_routes: entries.length,
          warmed,
          already_cached: alreadyCached,
          deferred,
        });
      }

      const { manifest, source: manifestSource } = await getManifest(env);
      let resolvedRoute = route;
      let entry = manifest.files[resolvedRoute];
      if (!entry && !resolvedRoute.startsWith("/data/") && !resolvedRoute.startsWith("/_")) {
        resolvedRoute = "/";
        entry = manifest.files["/"] || manifest.files["/index.html"];
      }
      if (!entry) {
        return new Response("Not Found", { status: 404 });
      }

      const etag = '"' + entry.hash + '"';
      if (request.headers.get("if-none-match") === etag) {
        return new Response(null, {
          status: 304,
          headers: {
            ETag: etag,
            "Cache-Control": "public, max-age=60",
          },
        });
      }

      const assetKey = "asset:" + entry.hash + ":" + resolvedRoute;
      const cacheUrl = new URL(url.origin + resolvedRoute);
      cacheUrl.searchParams.set("__h", entry.hash);
      const cacheKey = new Request(cacheUrl.toString(), { method: "GET" });
      const edgeCache = caches.default;

      let cacheSource = "EDGE";
      const cachedEdge = await edgeCache.match(cacheKey);
      if (cachedEdge) {
        const resp = new Response(request.method === "HEAD" ? null : cachedEdge.body, cachedEdge);
        resp.headers.set("X-Cache-Source", "EDGE");
        resp.headers.set("X-Site-Version", manifest.version);
        return resp;
      }

      let bodyBytes = await env.SITE_KV.get(assetKey, { type: "arrayBuffer" });
      if (bodyBytes !== null) {
        cacheSource = "KV";
      } else {
        bodyBytes = await fetchAssetBytes(entry, resolvedRoute);
        cacheSource = "ORIGIN";
        ctx.waitUntil(env.SITE_KV.put(assetKey, bodyBytes));
      }

      const headers = new Headers({
        "Content-Type": entry.content_type || "application/octet-stream",
        ETag: etag,
        "Cache-Control": "public, max-age=60, stale-while-revalidate=300",
        "X-Content-Type-Options": "nosniff",
        "X-Site-Version": manifest.version,
        "X-Cache-Source": cacheSource,
        "X-Manifest-Source": manifestSource,
      });
      if (resolvedRoute.endsWith(".json")) {
        headers.set("Access-Control-Allow-Origin", "*");
      }

      const fullResp = new Response(bodyBytes, { status: 200, headers });
      ctx.waitUntil(edgeCache.put(cacheKey, fullResp.clone()));

      if (request.method === "HEAD") {
        return new Response(null, { status: 200, headers });
      }
      return fullResp;
    } catch (err) {
      console.error(
        JSON.stringify({
          event: "worker_error",
          route,
          error: err && err.message ? err.message : String(err),
          elapsed_ms: Date.now() - startMs,
        })
      );
      return jsonResp({ ok: false, error: err && err.message ? err.message : String(err) }, 502);
    }
  },
};
