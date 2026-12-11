export default {
  async scheduled(controller, env) {
    if (!env.GITHUB_ACTIONS_TOKEN) {
      throw new Error("Missing GITHUB_ACTIONS_TOKEN secret");
    }
    if (!["true", "false"].includes(env.SCHEDULE_PROBE)) {
      throw new Error("SCHEDULE_PROBE must be true or false");
    }

    const scheduledFor = new Date(controller.scheduledTime).toISOString().replace(".000Z", "Z");
    const probe = env.SCHEDULE_PROBE === "true";
    const url = `https://api.github.com/repos/${env.GITHUB_REPOSITORY}/actions/workflows/monitor.yml/dispatches`;
    const response = await fetch(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GITHUB_ACTIONS_TOKEN}`,
        Accept: "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "flight-monitor-scheduler",
      },
      body: JSON.stringify({
        ref: env.GITHUB_REF,
        inputs: { scheduled_for: scheduledFor, schedule_probe: probe },
      }),
      redirect: "error",
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) {
      throw new Error(`GitHub returned HTTP ${response.status} for ${scheduledFor}`);
    }
    const result = response.status === 200 ? await response.json() : {};
    console.log("GitHub accepted workflow dispatch", {
      scheduledFor,
      probe,
      runId: result.workflow_run_id,
    });
  },
};
