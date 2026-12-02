// Morning Brief search service (a Cloudflare Worker).
// GET /search?q=words  ->  {"query", "items": [{title, link, source, date}], "hidden"}
// It searches Google News (Kenyan edition, last 7 days) and keeps only stories from the trusted
// publishers the app uses. That list is trusted.json, published with the app by build_news.py,
// so it is kept in one place. Answers are cached for 5 minutes per search.
// To change this file: edit it here, then paste it into the Worker's editor on dash.cloudflare.com
// (Workers & Pages > morning-brief-search > Edit code) and press Deploy.

const APP_ORIGIN = "https://sunny670.github.io";
const TRUSTED_URL = "https://sunny670.github.io/morning-brief/trusted.json";
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36";

let trusted = null;
let trustedAt = 0;

async function getTrusted() {
  if (trusted && Date.now() - trustedAt < 3600 * 1000) return trusted;
  const r = await fetch(TRUSTED_URL, {cf: {cacheTtl: 3600}});
  if (!r.ok) throw new Error("trusted list answered " + r.status);
  const j = await r.json();
  trusted = new Set(j.names || []);
  trustedAt = Date.now();
  return trusted;
}

// Same as norm_source() in build_news.py.
function norm(s) {
  return String(s || "").toLowerCase().trim().replace(/^[-|\s]+|[-|\s]+$/g, "")
    .replace(/^https?:\/\//, "").replace(/^www\./, "").replace(/\/+$/, "");
}

function decode(s) {
  return s.replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, "$1")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'").replace(/&#(\d+);/g, (m, n) => String.fromCharCode(Number(n)))
    .replace(/&amp;/g, "&");
}

function tag(block, name) {
  const m = new RegExp("<" + name + "(?:\\s[^>]*)?>([\\s\\S]*?)</" + name + ">").exec(block);
  return m ? decode(m[1]).trim() : "";
}

function corsHeaders(origin) {
  const ok = origin === APP_ORIGIN || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin || "");
  return {"Access-Control-Allow-Origin": ok ? origin : APP_ORIGIN, "Vary": "Origin"};
}

function reply(body, status, headers) {
  return new Response(JSON.stringify(body), {status, headers});
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const headers = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store",
                     ...corsHeaders(request.headers.get("Origin"))};
    if (request.method === "OPTIONS") {
      return new Response(null, {headers: {...headers, "Access-Control-Allow-Methods": "GET"}});
    }
    if (url.pathname !== "/search") return reply({error: "Use /search?q=words"}, 404, headers);
    const q = (url.searchParams.get("q") || "").replace(/\s+/g, " ").trim().slice(0, 120);
    if (q.length < 2) return reply({error: "Type at least 2 letters"}, 400, headers);

    // One saved answer per search for 5 minutes, so Google News is not asked again and again.
    const cache = typeof caches !== "undefined" ? caches.default : null;
    const key = new Request("https://cache.morning-brief.invalid/search?q=" + encodeURIComponent(q.toLowerCase()));
    if (cache) {
      const hit = await cache.match(key);
      if (hit) return new Response(await hit.text(), {headers});
    }
    try {
      const names = await getTrusted();
      const gn = "https://news.google.com/rss/search?" +
        new URLSearchParams({q: q + " when:7d", hl: "en-KE", gl: "KE", ceid: "KE:en"});
      const r = await fetch(gn, {headers: {"User-Agent": UA}});
      if (!r.ok) throw new Error("Google News answered " + r.status);
      const xml = await r.text();
      const items = [];
      let hidden = 0;
      for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
        const b = m[1];
        const source = tag(b, "source");
        let title = tag(b, "title");
        if (source && title.endsWith(" - " + source)) title = title.slice(0, -(source.length + 3)).trim();
        if (!names.has(norm(source))) { hidden++; continue; }  // not on the trusted list
        const d = new Date(tag(b, "pubDate"));
        items.push({title, link: tag(b, "link"), source, date: isNaN(d.getTime()) ? null : d.toISOString()});
      }
      items.sort((a, b) => String(b.date || "").localeCompare(String(a.date || "")));
      const body = JSON.stringify({query: q, items: items.slice(0, 60), hidden});
      if (cache) {
        ctx.waitUntil(cache.put(key, new Response(body, {headers: {"Cache-Control": "public, max-age=300"}})));
      }
      return new Response(body, {headers});
    } catch (e) {
      return reply({error: String((e && e.message) || e)}, 502, headers);
    }
  },
};
