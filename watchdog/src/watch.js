// Asks the bot whether it is alive; when it is not, restarts it on Render and
// says so in Telegram. The bot keeps itself awake, but cannot start itself.

const CHECKS = 3;
const SECONDS_BETWEEN_CHECKS = 20;
const CHECK_TIMEOUT_MS = 30_000;
const MINUTES_BETWEEN_RESTARTS = 30;
// Out of free hours, a service stays down until the 1st whatever is done here.
const MAX_RESTARTS = 3;
// Somebody refusing us says nothing about the bot. Render's edge has done that to
// another monitor while the bot was fine.
const REFUSED = new Set([401, 403, 429]);
const STATE_KEY = "outage";

const wait = (seconds) => new Promise((resolve) => setTimeout(resolve, seconds * 1000));
const minutes = (ms) => Math.round(ms / 60_000);

async function check(url, fetch) {
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(CHECK_TIMEOUT_MS) });
    if (response.ok) return { state: "up", detail: String(response.status) };
    const state = REFUSED.has(response.status) ? "unknown" : "down";
    return { state, detail: `HTTP ${response.status}` };
  } catch (error) {
    return { state: "down", detail: error.name === "TimeoutError" ? "no answer" : "no connection" };
  }
}

/** Down only when every check says so: a deploy or a slow start is not an outage. */
async function checkPatiently(url, { fetch, sleep }) {
  let result;
  for (let attempt = 1; attempt <= CHECKS; attempt += 1) {
    result = await check(url, fetch);
    if (result.state !== "down") return result;
    if (attempt < CHECKS) await sleep(SECONDS_BETWEEN_CHECKS);
  }
  return result;
}

async function restart(env, fetch) {
  if (!env.RENDER_API_KEY || !env.RENDER_SERVICE_ID) return "no Render key set, not restarting";
  try {
    const response = await fetch(
      `https://api.render.com/v1/services/${env.RENDER_SERVICE_ID}/restart`,
      { method: "POST", headers: { Authorization: `Bearer ${env.RENDER_API_KEY}` } },
    );
    return response.ok ? "restarting it" : `Render refused the restart (HTTP ${response.status})`;
  } catch {
    return "could not reach Render to restart it";
  }
}

async function notify(env, fetch, text) {
  console.log(text);
  if (!env.BOT_TOKEN || !env.ALERT_CHAT_ID) return;
  try {
    const response = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: env.ALERT_CHAT_ID, text }),
    });
    if (!response.ok) console.log(`telegram answered HTTP ${response.status}`);
  } catch {
    // The error could quote the address, which has the token in it.
    console.log("could not reach telegram");
  }
}

export async function watch(env, { fetch = globalThis.fetch, sleep = wait, now = Date.now } = {}) {
  if (!env.HEALTH_URL) {
    console.log("HEALTH_URL is not set, nothing to check");
    return;
  }
  const { state, detail } = await checkPatiently(env.HEALTH_URL, { fetch, sleep });
  console.log(`bot is ${state} (${detail})`);
  if (state === "unknown") return;

  const outage = await env.STATE.get(STATE_KEY, "json");
  if (state === "up") {
    if (!outage) return;
    await env.STATE.delete(STATE_KEY);
    await notify(env, fetch, `✅ the bot is back after ${minutes(now() - outage.since)} min`);
    return;
  }

  const restarts = outage?.restarts ?? 0;
  const due = !outage || now() - outage.lastRestart >= MINUTES_BETWEEN_RESTARTS * 60_000;
  if (!due || restarts >= MAX_RESTARTS) return;

  const outcome = await restart(env, fetch);
  await env.STATE.put(STATE_KEY, JSON.stringify({
    since: outage?.since ?? now(), lastRestart: now(), restarts: restarts + 1,
  }));
  const last = restarts + 1 === MAX_RESTARTS ? ". That was the last try, look at Render" : "";
  await notify(env, fetch, `🔴 the bot is down (${detail}): ${outcome}${last}`);
}
