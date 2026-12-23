import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { watch } from "../src/watch.js";

const MINUTE = 60_000;
let env, health, calls, clock, restartStatus;

beforeEach(() => {
  const stored = new Map();
  env = {
    HEALTH_URL: "https://bot.example/health", RENDER_API_KEY: "key", RENDER_SERVICE_ID: "srv-1",
    BOT_TOKEN: "token", ALERT_CHAT_ID: "1",
    STATE: {
      get: async (key) => JSON.parse(stored.get(key) ?? "null"),
      put: async (key, value) => void stored.set(key, value),
      delete: async (key) => void stored.delete(key),
    },
  };
  health = [200];
  calls = { health: 0, restarts: [], messages: [] };
  clock = 0;
  restartStatus = 200;
});

// The last answer repeats.
async function fetch(url, options) {
  if (url === env.HEALTH_URL) {
    calls.health += 1;
    const status = health.length > 1 ? health.shift() : health[0];
    if (status instanceof Error) throw status;
    return new Response("", { status });
  }
  if (url.startsWith("https://api.render.com/")) {
    calls.restarts.push([url, options.method, options.headers.Authorization]);
    return new Response("", { status: restartStatus });
  }
  calls.messages.push(JSON.parse(options.body).text);
  return new Response("{}");
}

const tick = async (minute = 0) => {
  clock = minute * MINUTE;
  await watch(env, { fetch, sleep: async () => {}, now: () => clock });
};

test("a healthy bot is left alone", async () => {
  await tick();
  assert.deepEqual(calls, { health: 1, restarts: [], messages: [] });
});

test("one bad answer is not an outage", async () => {
  health = [502, 200];
  await tick();
  assert.equal(calls.restarts.length, 0);
});

test("a bot that stays down is restarted, and the owner told", async () => {
  health = [503];
  await tick();
  assert.equal(calls.health, 3);
  assert.deepEqual(calls.restarts,
    [["https://api.render.com/v1/services/srv-1/restart", "POST", "Bearer key"]]);
  assert.deepEqual(calls.messages, ["🔴 the bot is down (HTTP 503): restarting it"]);
});

test("no connection counts as down", async () => {
  health = [new TypeError("fetch failed")];
  await tick();
  assert.equal(calls.restarts.length, 1);
});

for (const status of [401, 403, 429]) {
  test(`being refused with ${status} is no reason to restart`, async () => {
    health = [status];
    await tick();
    assert.deepEqual([calls.restarts, calls.messages], [[], []]);
  });
}

test("it is given time to start before the next restart", async () => {
  health = [503];
  await tick(0);
  await tick(5);
  await tick(25);
  assert.equal(calls.restarts.length, 1);
  await tick(30);
  assert.equal(calls.restarts.length, 2);
});

test("a long outage does not go on restarting and messaging", async () => {
  health = [503];
  for (let minute = 0; minute <= 24 * 60; minute += 5) await tick(minute);
  assert.equal(calls.restarts.length, 3);
  assert.equal(calls.messages.length, 3);
  assert.match(calls.messages[2], /last try/);
});

test("recovery is reported once, and the next outage starts afresh", async () => {
  health = [503];
  await tick(0);
  health = [200];
  await tick(5);
  await tick(10);
  assert.deepEqual(calls.messages.slice(1), ["✅ the bot is back after 5 min"]);
  health = [503];
  await tick(15);
  assert.equal(calls.restarts.length, 2);
});

test("a refused restart is said out loud", async () => {
  health = [503];
  restartStatus = 403;
  await tick();
  assert.match(calls.messages[0], /Render refused the restart \(HTTP 403\)/);
});

test("with only the address set, it checks and does nothing else", async () => {
  env = { HEALTH_URL: env.HEALTH_URL, STATE: env.STATE };
  health = [503];
  await tick();
  assert.deepEqual([calls.restarts, calls.messages], [[], []]);
});

test("the token never reaches the log", async (context) => {
  const lines = [];
  context.mock.method(console, "log", (line) => lines.push(line));
  health = [503];
  await watch(env, {
    sleep: async () => {},
    fetch: async (url, options) => {
      if (url.includes("telegram")) throw new Error(`failed: ${url}`);
      return fetch(url, options);
    },
  });
  assert.ok(lines.length > 0);
  assert.ok(!lines.join().includes("token"));
});
