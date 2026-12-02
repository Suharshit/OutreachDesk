// Outreach Desk tracker: open pixel + signed click redirect.
// Runs free on Cloudflare Workers + D1. Stores only token, type, url, user agent and time.

const PIXEL = Uint8Array.from(atob("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"), c => c.charCodeAt(0));
const TOKEN_RE = /^[a-f0-9]{8,64}$/;

async function sign(secret, token, url) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${token}|${url}`));
  return [...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, "0")).join("").slice(0, 20);
}

function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

async function record(env, token, type, url, ua) {
  await env.DB.prepare("INSERT INTO events (token, type, url, ua, at) VALUES (?, ?, ?, ?, ?)")
    .bind(token, type, url || "", (ua || "").slice(0, 400), new Date().toISOString().replace(/\.\d{3}Z$/, "+00:00"))
    .run();
}

export default {
  async fetch(request, env, ctx) {
    const u = new URL(request.url);
    const parts = u.pathname.split("/").filter(Boolean);
    const ua = request.headers.get("user-agent") || "";

    // Open pixel: /o/<token>.gif
    if (parts[0] === "o" && parts.length === 2) {
      const token = parts[1].replace(/\.gif$/, "");
      if (TOKEN_RE.test(token)) ctx.waitUntil(record(env, token, "open", "", ua));
      return new Response(PIXEL, { headers: { "content-type": "image/gif", "cache-control": "no-store, max-age=0" } });
    }

    // Click: /c/<token>/<sig>?u=<url>
    if (parts[0] === "c" && parts.length === 3) {
      const [, token, sig] = parts;
      const target = u.searchParams.get("u") || "";
      if (!TOKEN_RE.test(token) || !/^https?:\/\//i.test(target)) return new Response("Invalid link", { status: 400 });
      const expected = await sign(env.SECRET, token, target);
      if (!safeEqual(expected, sig)) return new Response("Invalid link", { status: 400 });
      ctx.waitUntil(record(env, token, "click", target, ua));
      return Response.redirect(target, 302);
    }

    // Sync API for the local app: /api/events?after=<id>&limit=<n>
    if (u.pathname === "/api/events") {
      if (request.headers.get("authorization") !== `Bearer ${env.SECRET}`) return new Response("Unauthorized", { status: 401 });
      const after = parseInt(u.searchParams.get("after") || "0", 10) || 0;
      const limit = Math.min(parseInt(u.searchParams.get("limit") || "500", 10) || 500, 1000);
      const { results } = await env.DB.prepare("SELECT id, token, type, url, ua, at FROM events WHERE id > ? ORDER BY id LIMIT ?")
        .bind(after, limit).all();
      return Response.json({ events: results });
    }

    return new Response("ok", { headers: { "content-type": "text/plain" } });
  },
};
