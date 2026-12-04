// Relay: Telegram -> GitHub. Runs on Cloudflare Workers (free).
// - scheduled(): Cron Trigger "every minute" dispatches the monitor.yml workflow.
// - fetch(): when YOU message the bot, it answers at once and dispatches the workflow with your text.
// Secrets/vars (set in Cloudflare, not stored here): GH_TOKEN, GH_REPO, GH_BRANCH (optional),
// TG_SECRET, TG_TOKEN, OWNER_CHAT_ID.
const dispatch = (env, inputs) =>
  fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/monitor.yml/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "dulms-relay",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify(inputs ? { ref: env.GH_BRANCH || "main", inputs } : { ref: env.GH_BRANCH || "main" }),
  });

export default {
  async scheduled(event, env, ctx) {
    const r = await dispatch(env, null);
    if (!r.ok) console.log("GitHub dispatch failed:", r.status, await r.text());
  },

  async fetch(request, env) {
    if (request.method !== "POST") return new Response("ok");

    // only Telegram (with our secret) may call this
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.TG_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("bad request", { status: 400 });
    }

    // only YOU (the owner) may trigger anything
    const msg = update.message;
    if (!msg || !msg.text || String(msg.chat?.id) !== String(env.OWNER_CHAT_ID)) {
      return new Response("ignored");
    }

    const say = (text) =>
      fetch(`https://api.telegram.org/bot${env.TG_TOKEN}/sendMessage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: msg.chat.id, text }),
      });

    await say("⏳ استلمت، ثواني وأرد عليك...");

    const gh = await dispatch(env, { text: msg.text.slice(0, 200) });
    if (!gh.ok) await say(`⚠️ ما قدرتش أشغّل التنفيذ (GitHub رد بـ ${gh.status}).`);

    return new Response("ok");
  },
};
