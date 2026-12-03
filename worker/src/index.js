// Cron-triggered dispatcher for the job-watcher GitHub Actions workflow.
//
// Why this exists: `schedule:` events on the repo were being throttled to
// roughly one run every 2.6 hours despite a "*/15" cron. `workflow_dispatch`
// is not subject to that throttling, so Cloudflare keeps the time and GitHub
// just does the work.

const ATTEMPTS = 3;
const BACKOFF_MS = [2000, 5000];   // waits between attempt 1->2 and 2->3

// A dead token fails the same way on every tick, and one alert per tick is
// 48 identical pings a day. With no storage to remember "already told
// them", those alert on the first tick of every PERSISTENT_ALERT_HOURS
// instead. Transient failures, and anything triggered by hand, alert
// every time.
const PERSISTENT_ALERT_HOURS = 3;
const PERSISTENT = new Set([401, 403, 404, "misconfigured"]);
const ALLOWED_LANES = new Set(["full", "fast"]);

function laneForCron(event) {
  const cron = typeof event?.cron === "string" ? event.cron.trim() : "";
  if (cron === "0,30 * * * *") return "full";
  if (cron.startsWith("5,10,")) return "fast";
  // Fallback when cron string is absent (e.g. unit tests): :00 and :30 are
  // full sweeps, every other 5-minute tick is fast lane.
  const t = new Date(event?.scheduledTime ?? Date.now());
  return t.getUTCMinutes() % 30 === 0 ? "full" : "fast";
}

export default {
  async scheduled(event, env, ctx) {
    // waitUntil keeps the Worker alive through the retries; without it the
    // runtime can tear us down as soon as scheduled() returns.
    const lane = laneForCron(event);
    ctx.waitUntil(run(env, "cron", event.scheduledTime, lane));
  },

  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return json(200, {
        worker: "job-watcher-trigger",
        target: `${env.GITHUB_OWNER}/${env.GITHUB_REPO}/${env.GITHUB_WORKFLOW}@${env.GITHUB_REF}`,
        schedules: {
          full: "0,30 * * * *",
          fast: "5,10,15,20,25,35,40,45,50,55 13-23 * * 1-5",
        },
        manual_trigger: env.TRIGGER_SECRET ? "POST /trigger[?lane=full|fast]" : "disabled (TRIGGER_SECRET unset)",
      });
    }

    if (request.method === "POST" && url.pathname === "/trigger") {
      // An unauthenticated dispatch endpoint would let anyone on the internet
      // drive the repo's Actions, so it stays off unless a secret is set.
      if (!env.TRIGGER_SECRET) {
        return json(403, { error: "Manual trigger disabled. Set TRIGGER_SECRET to enable." });
      }
      const presented = (request.headers.get("authorization") || "").replace(/^Bearer /, "");
      if (!(await secretsMatch(presented, env.TRIGGER_SECRET))) {
        return json(401, { error: "Bad or missing bearer token." });
      }
      const rawLane = (url.searchParams.get("lane") || "full").trim().toLowerCase();
      if (!ALLOWED_LANES.has(rawLane)) {
        return json(400, { error: "Invalid lane. Expected 'full' or 'fast'." });
      }
      const result = await run(env, "manual", undefined, rawLane);
      return json(result.ok ? 200 : 502, result);
    }

    return json(404, { error: "Not found." });
  },
};

function shouldAlert(kind, source, scheduledTime) {
  if (source !== "cron" || !PERSISTENT.has(kind)) return true;
  const t = new Date(scheduledTime ?? Date.now());
  // Alert only on the top-of-hour tick (:00) every PERSISTENT_ALERT_HOURS,
  // so changing cron frequency (e.g. */5 vs */30) never double-alerts.
  return t.getUTCHours() % PERSISTENT_ALERT_HOURS === 0 && t.getUTCMinutes() === 0;
}

async function run(env, source, scheduledTime, lane = "full") {
  const safeLane = ALLOWED_LANES.has(lane) ? lane : "full";
  if (!env.GITHUB_TOKEN) {
    const error = "GITHUB_TOKEN is not set. Run: npx wrangler secret put GITHUB_TOKEN";
    log("error", { event: "misconfigured", source, lane: safeLane, error });
    if (shouldAlert("misconfigured", source, scheduledTime)) {
      await alert(env, `job-watcher trigger is misconfigured: ${error}`);
    }
    return { ok: false, error };
  }

  const endpoint = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}` +
    `/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`;

  let last = null;

  for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
    let status, body;
    try {
      const res = await fetch(endpoint, {
        method: "POST",
        headers: {
          "Accept": "application/vnd.github+json",
          "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
          "X-GitHub-Api-Version": "2022-11-28",
          "Content-Type": "application/json",
          // GitHub rejects API calls without a User-Agent.
          "User-Agent": "job-watcher-trigger",
        },
        body: JSON.stringify({ ref: env.GITHUB_REF, inputs: { lane: safeLane } }),
      });
      status = res.status;
      body = status === 204 ? "" : (await res.text()).slice(0, 500);
    } catch (e) {
      status = 0;
      body = String(e);
    }

    if (status === 204) {
      log("log", { event: "dispatched", workflow: env.GITHUB_WORKFLOW, lane: safeLane, source, attempt });
      return { ok: true, lane: safeLane, source, attempt };
    }

    last = { status, body };
    log("error", { event: "dispatch_failed", source, lane: safeLane, attempt, of: ATTEMPTS, status, body });

    // A dead or under-scoped token will fail identically forever -- retrying
    // wastes time and delays the alert that actually needs a human.
    if (status === 401 || status === 403 || status === 404) break;

    if (attempt < ATTEMPTS) await sleep(BACKOFF_MS[attempt - 1]);
  }

  if (shouldAlert(last?.status, source, scheduledTime)) {
    await alert(env, describe(env, last));
  } else {
    log("warn", { event: "alert_suppressed", source, status: last?.status,
      reason: `repeat of a persistent failure; alerts every ${PERSISTENT_ALERT_HOURS}h` });
  }
  return { ok: false, source, ...last };
}

function describe(env, last) {
  const where = `${env.GITHUB_OWNER}/${env.GITHUB_REPO} (${env.GITHUB_WORKFLOW})`;
  if (!last) return `Could not dispatch ${where}: no response.`;

  if (last.status === 401) {
    return `**The job watcher has stopped.** GitHub rejected the token (401) when dispatching ` +
      `${where}. The fine-grained PAT has most likely expired or been revoked. Mint a new one ` +
      `(repo access: ${env.GITHUB_REPO}, permission: Actions read+write) and run ` +
      `\`npx wrangler secret put GITHUB_TOKEN\`. No postings are being checked until then.`;
  }
  if (last.status === 403) {
    return `**The job watcher has stopped.** GitHub returned 403 dispatching ${where} -- the ` +
      `token is valid but lacks \`Actions: read and write\` on this repo, or is rate limited. ` +
      `No postings are being checked until this is fixed.`;
  }
  if (last.status === 404) {
    return `**The job watcher has stopped.** GitHub returned 404 dispatching ${where}. Either ` +
      `the token can't see the repo, or \`${env.GITHUB_WORKFLOW}\` is missing its ` +
      `\`workflow_dispatch:\` trigger on \`${env.GITHUB_REF}\`.`;
  }
  return `Could not dispatch ${where} after ${ATTEMPTS} attempts. Last response: ` +
    `${last.status} ${last.body}. Will try again at the next scheduled tick.`;
}

// Best-effort: a failed alert must not mask the dispatch failure in the logs.
// But it must be LOGGED -- a dead webhook plus a dead token would otherwise
// fail with no trace anywhere.
async function alert(env, message) {
  if (!env.DISCORD_WEBHOOK_URL) {
    log("error", { event: "alert_skipped", reason: "DISCORD_WEBHOOK_URL unset" });
    return;
  }
  try {
    const res = await fetch(env.DISCORD_WEBHOOK_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: message.slice(0, 1900) }),
    });
    if (!res.ok) {
      log("error", { event: "alert_failed", status: res.status,
        body: (await res.text()).slice(0, 300) });
    }
  } catch (e) {
    log("error", { event: "alert_failed", error: String(e) });
  }
}

// Structured JSON so the fields are searchable in Workers Logs rather than
// being buried in a message string. console.error/warn set log severity.
function log(level, fields) {
  console[level](JSON.stringify(fields));
}

// Comparing secrets with `!==` leaks their length and prefix through timing.
// Hashing first gives timingSafeEqual the equal-length inputs it requires.
async function secretsMatch(a, b) {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  return crypto.subtle.timingSafeEqual(ha, hb);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const json = (status, obj) =>
  new Response(JSON.stringify(obj, null, 2) + "\n", {
    status,
    headers: { "Content-Type": "application/json" },
  });
