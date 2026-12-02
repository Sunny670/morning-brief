// Morning Brief search service (a Cloudflare Worker).
// GET /search?q=words  ->  {"query", "items": [{title, link, source, date}], "hidden"}
// It searches Google News (Kenyan edition, last 7 days) and keeps only stories from the trusted
// publishers the app uses. That list is trusted.json, published with the app by build_news.py,
// so it is kept in one place. Answers are cached for 5 minutes per search.
// To change this file: edit it here, then paste it into the Worker's editor on dash.cloudflare.com
// (Workers & Pages > morning-brief-search > Edit code) and press Deploy.

const VERSION = "4";  // raise when pasting a new version, to check which one is running (X-Search-Version)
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
                     "X-Search-Version": VERSION, ...corsHeaders(request.headers.get("Origin"))};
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
      // Google News often turns servers away (503), so: its Kenyan edition, its international
      // edition, then Bing News (fewer results, but a different company's servers).
      const bing = (first) => "https://www.bing.com/news/search?" +
        new URLSearchParams({q, format: "rss", mkt: "en-KE", qft: 'sortbydate="1"', count: "50", first: String(first)});
      const SOURCES = [
        {via: "Google News", urls: ["https://news.google.com/rss/search?" +
          new URLSearchParams({q: q + " when:7d", hl: "en-KE", gl: "KE", ceid: "KE:en"})]},
        {via: "Google News", urls: ["https://news.google.com/rss/search?" +
          new URLSearchParams({q: q + " when:7d", hl: "en-US", gl: "US", ceid: "US:en"})]},
        {via: "Bing News", urls: [bing(1), bing(15)]},  // newest first, two pages of about 14
      ];
      let xml = null, via = "", last = "";
      for (const s of SOURCES) {
        const rs = await Promise.all(s.urls.map((u) => fetch(u, {headers: {"User-Agent": UA}})));
        const good = rs.filter((r) => r.ok);
        if (good.length) { xml = (await Promise.all(good.map((r) => r.text()))).join("\n"); via = s.via; break; }
        last = s.via + " answered " + rs[0].status;
      }
      if (xml === null) throw new Error(last);
      const weekAgo = Date.now() - 7 * 24 * 3600 * 1000;
      const items = [], seen = new Set();
      let hidden = 0;
      for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
        const b = m[1];
        const source = tag(b, "source") || tag(b, "News:Source");
        let title = tag(b, "title");
        if (source && title.endsWith(" - " + source)) title = title.slice(0, -(source.length + 3)).trim();
        const d = new Date(tag(b, "pubDate"));
        if (!isNaN(d.getTime()) && d.getTime() < weekAgo) continue;  // Bing also returns old stories
        if (!names.has(norm(source))) { hidden++; continue; }  // not on the trusted list
        let link = tag(b, "link");
        if (via === "Bing News") {  // Bing wraps the story's address in its own click-counting link
          try { link = new URL(link).searchParams.get("url") || link; } catch (e) {}
        }
        if (seen.has(link)) continue;  // the two Bing pages can overlap
        seen.add(link);
        items.push({title, link, source, date: isNaN(d.getTime()) ? null : d.toISOString()});
      }
      items.sort((a, b) => String(b.date || "").localeCompare(String(a.date || "")));
      const body = JSON.stringify({query: q, via, items: items.slice(0, 60), hidden});
      if (cache) {
        ctx.waitUntil(cache.put(key, new Response(body, {headers: {"Cache-Control": "public, max-age=300"}})));
      }
      return new Response(body, {headers});
    } catch (e) {
      return reply({error: String((e && e.message) || e)}, 502, headers);
    }
  },
};
