import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../src/harnessgrid/ui_assets/app.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];

test("preview waits, default launch displays progress without a second execute", () => {
  const polls = [];
  const context = vm.createContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {}, clearTimeout() {}, polls,
  });
  vm.runInContext(script, context);
  const {bridge, state} = vm.runInContext(
    "render = () => {}; startPolling = id => polls.push(id); ({bridge, state})", context);
  bridge.callTool = () => assert.fail("unexpected execution");
  bridge.onToolResult({structuredContent: {view: "plan", plan_id: "pln_test"}});
  assert.equal(state.view, "plan");
  assert.deepEqual(polls, []);
  bridge.onToolResult({structuredContent: {view: "run", defaults_started: true,
    playbook_id: "council_decision", task_id: "tsk_test", status: "running"}});
  assert.equal(state.view, "run");
  assert.deepEqual(polls, ["tsk_test"]);
});

test("light preset selects distinct subscription channels and skips C", () => {
  const context = vm.createContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {},
  });
  vm.runInContext(script, context);
  const state = vm.runInContext("render = showToast = () => {}; state", context);
  state.data = { available_models: ["api", "a", "b", "d"].map(id => ({
    route_id: id, account_id: id, family: id, tier: id === "d" ? "flagship" : "balanced",
    cost_mode: id === "api" ? "metered_api" : "subscription_quota",
  })) };
  state.planPins.analyst_c = "old";
  context.window._planApplyLightPreset();
  assert.equal(state.planSkipC, true);
  assert.deepEqual({ ...state.planPins }, { analyst_a: "a", analyst_b: "b", decision: "d" });
});

for (const mode of ["accepted", "unsupported", "rejected", "error", "launchFailed", "replayed"]) {
  test("card launch notification: " + mode, async () => {
    const messages = [], polls = [], toasts = [];
    const context = vm.createContext({
      window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
      navigator: { language: "en" }, setTimeout() {}, clearTimeout() {}, polls, toasts,
    });
    // Hold initialization at the host handshake and inject the card's tool responses.
    vm.runInContext(script, context);
    const { bridge, state } = vm.runInContext(`
      render = () => {};
      updateCouncilCard = () => {};
      const originalPoll = startPolling;
      startPolling = (id, seq, once = false) => {
        polls.push(id + ":" + (once ? "once" : "live"));
        return originalPoll(id, seq, once);
      };
      showToast = text => toasts.push(text);
      state.lang = "en";
      state.data = { view: "plan", playbook_id: "council_decision", roster: [
        { stage_id: "analyst_a", model: "Alpha", parallel_group: "analysts" },
        { stage_id: "analyst_b", model: "Beta", parallel_group: "analysts" },
        { stage_id: "analyst_c", model: "Gamma", parallel_group: "analysts" },
        { stage_id: "decision", model: "Final" },
      ], available_models: [{ route_id: "override", model: "Delta" }] };
      state.planPins.analyst_a = "override";
      ({ bridge, state })
    `, context);
    bridge.hostCapabilities = { message: mode !== "unsupported" };
    let launches = 0;
    let status = mode === "replayed" ? "completed" : "running";
    bridge.callTool = async name => {
      if (name === "hgrid_ui_poll_events") return { ok: true, status };
      launches++;
      return mode === "launchFailed" ? { error: "blocked" } : { task_id: "tsk_test", replayed: mode === "replayed" };
    };
    bridge.request = async (method, payload) => {
      messages.push([method, payload.content[0].text]);
      if (mode === "error") throw new Error("host unavailable");
      return { isError: mode === "rejected" };
    };
    state.planSkipC = mode !== "accepted";
    await Promise.all([context.window._planExecute("pln_test"), context.window._planExecute("pln_test")]);
    assert.equal(launches, 1);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(
      polls,
      mode === "launchFailed" ? [] : [mode === "replayed" ? "tsk_test:once" : "tsk_test:live"],
      "active launch starts backoff polling; replay performs one-shot refresh",
    );
    assert.equal(messages.length, 0);
    if (mode === "launchFailed" || mode === "replayed") return;
    assert.equal(state.view, "run");
    assert.match(toasts.at(-1), /Task started/);
    await context.window._refreshProgress();
    assert.equal(messages.length, 0);
    status = mode === "error" ? "waiting_quota" : "completed";
    await context.window._refreshProgress();
    await context.window._refreshProgress();
    assert.equal(state.notifyChatTaskId, null);
    assert.equal(messages.length, mode === "unsupported" ? 0 : 1);
    if (messages.length) {
      assert.equal(messages[0][0], "ui/message");
      assert.match(messages[0][1], /tsk_test/);
      assert.ok(messages[0][1].includes(status));
      assert.match(messages[0][1], /hgrid_status once/);
    }
  });
}
