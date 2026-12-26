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
    const count = ["unsupported","replayed"].includes(mode) ? 0 : 1;
    assert.equal(messages.length, count);
    if (count) assert.match(messages[0][1], mode === "launchFailed" ? /启动失败.*blocked/ : /tsk_test.*started/);
    if (mode === "launchFailed" || mode === "replayed") return;
    assert.equal(state.view, "run");
    assert.ok(toasts.some(t => /Task started/.test(t)));
    await context.window._refreshProgress();
    assert.equal(messages.length, count);
    status = mode === "error" ? "waiting_quota" : "completed";
    await context.window._refreshProgress();
    await context.window._refreshProgress();
    assert.equal(state.notifyChatTaskId, mode === "accepted" ? null : "tsk_test");
    assert.equal(messages.length, ["rejected", "error"].includes(mode) ? 3 : count * 2);
    if (messages.length) {
      assert.equal(messages[1][0], "ui/message");
      assert.match(messages[1][1], /tsk_test/);
      assert.ok(messages[1][1].includes(status));
      if (mode === "error") {
        status = "completed";
        await context.window._refreshProgress();
        assert.equal(messages.length, 4);
      }
      assert.match(messages.at(-1)[1], /hgrid_status once/);
    }
  });
}

test("only original frame restores pending delivery and retries until acknowledged", async () => {
  const history = {state: {host: 1}, replaceState(value) { this.state = value; }};
  function load(history) {
    const context = vm.createContext({
      window: {history, addEventListener() {}}, document: {documentElement: {dataset: {}}},
      navigator: {language: "en"}, setTimeout() {}, clearTimeout() {},
    });
    vm.runInContext(script, context);
    return vm.runInContext(`render = showToast = startPolling = () => {};
      ({bridge, state, rememberPendingNotify, notifyTaskCompletion, hasNotifiedTask, isPendingNotify})`, context);
  }
  load(history).rememberPendingNotify("mine");
  const failed = load(history);
  failed.state.data = {task_id:"mine", status:"failed", last_seq:3};
  let failures = 0;
  failed.bridge.sendMessage = async () => { failures++; return true; };
  await failed.notifyTaskCompletion("mine", "failed");
  await failed.notifyTaskCompletion("mine", "failed");
  assert.equal(failures, 1);
  assert.equal(load(history).isPendingNotify("mine"), true);
  assert.equal(load({state: {}}).isPendingNotify("mine"), false);
  const card = load(history);
  card.bridge.onToolResult({structuredContent: {view:"run", task_id:"mine", status:"waiting_quota"}});
  assert.equal(card.state.notifyChatTaskId, "mine");
  let calls = 0;
  card.bridge.sendMessage = async () => ++calls === 2;
  assert.equal(await card.notifyTaskCompletion("mine", "completed"), false);
  assert.equal(card.hasNotifiedTask("mine"), false);
  assert.equal(await card.notifyTaskCompletion("mine", "completed"), true);
  assert.equal(load(history).hasNotifiedTask("mine"), true);
  assert.equal(calls, 2);
  assert.equal(history.state.host, 1);
});

test("original frame discovers external recovery and replays unacknowledged history", async () => {
  const history = {state:{}, replaceState(v) {this.state = v;}}, timers = [], sent = [];
  function load() {
    const context = vm.createContext({
      window:{history, addEventListener() {}}, document:{documentElement:{dataset:{}}},
      navigator:{language:"en"}, setTimeout(fn, ms) {return timers.push({fn, ms});}, clearTimeout() {},
    });
    vm.runInContext(script, context);
    const c = vm.runInContext("render = showToast = () => {}; ({state,bridge,rememberPendingNotify,reportOnce,refresh:window._refreshProgress})", context);
    c.bridge.sendMessage = async text => {sent.push(text); return text !== "switch";};
    return c;
  }
  const c = load();
  c.rememberPendingNotify("t");
  const display = (card,status) => card.bridge.onToolResult({structuredContent:{task_id:"t",view:"monitor",status}});
  display(c,"running");
  let count = 0;
  c.bridge.callTool = async () => ({ok:true,status:++count === 1 ? "failed":"completed",next_seq:count});
  await timers.pop().fn();
  assert.equal(timers.at(-1).ms, 30000);
  const call = c.bridge.callTool;
  c.bridge.callTool = async () => ({ok:false});
  timers.length = 0;
  await c.refresh();
  assert.ok(timers.length);
  c.bridge.callTool = call;
  const resumedPoll = timers.pop().fn;
  c.state.data.status = "running";
  await c.reportOnce("t/5","switch");
  await resumedPoll();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sent.length,3);
  assert.match(sent[2], /completed/);
  display(load(),"completed");
  await new Promise(resolve => setImmediate(resolve));
  assert.match(sent[3], /此前.*switch/);
  display(load(),"completed");
  assert.equal(sent.length,4);
});

test("fast completion does not cancel an earlier rejected notification", async () => {
  const timers = [], messages = [];
  const context = vm.createContext({
    window: {addEventListener() {}}, document: {documentElement: {dataset: {}}},
    navigator: {language: "en"}, setTimeout(fn) { timers.push(fn); }, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const card = vm.runInContext("showToast = () => {}; ({bridge, state, reportOnce, notifyTaskCompletion})", context);
  card.bridge.hostCapabilities = {message:true};
  card.bridge.sendMessage = async text => messages.push(text) > 1;
  card.state.notifyChatTaskId = "mine";
  card.state.data = {task_id:"mine"};
  await card.reportOnce("start", "started");
  await card.notifyTaskCompletion("mine", "completed");
  await timers.pop()();
  assert.equal(messages.length, 3);
  assert.match(messages[2], /此前.*started/);
});

test("intermediate notification retries rejection and deduplicates acknowledgments", async () => {
  const context = vm.createContext({
    window: {addEventListener() {}}, document: {documentElement: {dataset: {}}},
    navigator: {language: "en"}, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const card = vm.runInContext("showToast = () => {}; ({bridge, reportOnce})", context);
  let calls = 0;
  card.bridge.sendMessage = async () => ++calls === 2;
  await Promise.all([card.reportOnce("start","a"), card.reportOnce("start","a")]);
  await card.reportOnce("start","a");
  await card.reportOnce("start","a");
  assert.equal(calls, 2);
});

test("fallback feedback is scoped to the launching card and event", async () => {
  const context = vm.createContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const {bridge, state, reportEvents} = vm.runInContext("({bridge,state,reportEvents})", context);
  const sent = [];
  bridge.sendMessage = async text => { sent.push(text); return true; };
  state.notifyChatTaskId = "mine";
  state.data = {roster:[{stage_id:"a", model:"Alpha", channel_label:"one"}]};
  const batch = {events:[{stage_id:"a", seq:3, event_type:"stage_started",
    tech_detail:{model:"Beta",channel:"two",priority:2,reason:"rate_limit"}}]};
  for (const id of ["other","mine","mine"]) reportEvents(id,batch);
  assert.equal(sent.length,1);
  assert.match(sent[0], /mine.*Alpha.*one.*rate_limit.*2.*Beta.*two/);
});

test("concurrent failover and terminal notifications serialize ui/message calls", async () => {
  const events = [];
  let inFlight = 0, maxInFlight = 0;
  const context = vm.createContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, state, reportOnce, notifyTaskCompletion } = vm.runInContext(
    "showToast = () => {}; ({bridge, state, reportOnce, notifyTaskCompletion})", context);
  bridge.hostCapabilities = { message: true };
  bridge.sendMessage = async text => {
    inFlight++;
    maxInFlight = Math.max(maxInFlight, inFlight);
    events.push("start:" + text.slice(0, 12));
    await new Promise(resolve => setTimeout(resolve, 10));
    events.push("end:" + text.slice(0, 12));
    inFlight--;
    return true;
  };
  state.notifyChatTaskId = "tsk_serial";
  state.data = { task_id: "tsk_serial", status: "failed", last_seq: 22 };
  await Promise.all([
    reportOnce("tsk_serial/20", "failover-20", 0, "tsk_serial"),
    notifyTaskCompletion("tsk_serial", "failed"),
  ]);
  assert.equal(maxInFlight, 1, "ui/message requests must not overlap");
  assert.equal(events.length, 4);
  assert.match(events[0], /^start:此前执行记录|^start:failover-20/);
  assert.match(events[1], /^end:/);
});

test("reloaded plan card recovers active run polling when task notify is pending", () => {
  const polls = [];
  const historyState = {
    hgridNotifications: {
      hgrid_pending_notify_tasks_v1: ["tsk_abcdef0123"],
    },
  };
  const context = vm.createContext({
    window: { addEventListener() {}, history: { state: historyState, replaceState(s) { this.state = s; } } },
    document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {}, clearTimeout() {}, polls,
  });
  vm.runInContext(script, context);
  const { bridge, state } = vm.runInContext(
    "render = () => {}; startPolling = id => polls.push(id); ({bridge, state})", context);
  bridge.onToolResult({ structuredContent: { view: "plan", plan_id: "pln_abcdef0123", playbook_id: "code_strict" } });
  assert.equal(state.view, "run");
  assert.equal(state.notifyChatTaskId, "tsk_abcdef0123");
  assert.deepEqual(polls, ["tsk_abcdef0123"]);
});

test("relay card displays auto-pruned stages and allows one-click stage toggle restore", () => {
  const context = vm.createContext({
    window: { addEventListener() {} },
    document: { documentElement: { dataset: {} }, getElementById() { return null; }, querySelectorAll() { return []; } },
    navigator: { language: "zh-CN" }, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, renderPlanCard } = vm.runInContext("showToast = () => {}; ({bridge, renderPlanCard})", context);
  const planPayload = {
    view: "plan",
    plan_id: "pln_1122334455",
    playbook_id: "app_builder",
    workflow_mode: "relay",
    recommendation: {
      mode: "relay",
      profile: "arch_impl",
      summary_zh: "智能推荐：级联实现 · 架构/后端逻辑任务，无界面改动已自动省去 UI 设计（3 节点）",
      summary_en: "Recommended: Relay · Backend task (3 stages)",
    },
    available_models: [
      { route_id: "r_gem", account_id: "g", channel_label: "Google AI Pro", model: "gemini-4-carbon", family: "gemini", harness: "antigravity", cost_mode: "subscription_quota", tier: "flagship", quota_tier: "abundant", supports_model_selection: true },
      { route_id: "r_claude", account_id: "g", channel_label: "Google AI Pro", model: "claude-sonnet-5-5", family: "anthropic", harness: "antigravity", cost_mode: "subscription_quota", tier: "balanced", quota_tier: "scarce", supports_model_selection: true },
    ],
    roster: [
      { stage_id: "arch_design", title: "架构设计", role_type: "architect", route_id: "r_gem", fallback_route_ids: [] },
      { stage_id: "implement", title: "研发实现", role_type: "implementer", route_id: "r_gem", fallback_route_ids: [] },
      { stage_id: "verify", title: "测试", role_type: "verifier", route_id: "r_claude", fallback_route_ids: [] },
    ],
    full_relay_roster: [
      { stage_id: "ui_design", title: "UI 交互设计", role_type: "architect", route_id: "r_gem", fallback_route_ids: [] },
      { stage_id: "arch_design", title: "架构设计", role_type: "architect", route_id: "r_gem", fallback_route_ids: [] },
      { stage_id: "implement", title: "研发实现", role_type: "implementer", route_id: "r_gem", fallback_route_ids: [] },
      { stage_id: "verify", title: "测试", role_type: "verifier", route_id: "r_claude", fallback_route_ids: [] },
    ],
  };
  vm.runInContext("render = () => {}", context);
  bridge.onToolResult({ structuredContent: planPayload });
  const html1 = renderPlanCard(planPayload);
  assert.match(html1, /智能推荐：级联实现/);
  assert.equal(vm.runInContext("flowPlan.items.map(s => s.id).join(',')", context), "arch_design,implement,verify");

  // One-click restore of auto-skipped ui_design inserts it cleanly at canonical index 0
  context.window._toggleRelayStage("ui_design");
  assert.equal(vm.runInContext("flowPlan.items.map(s => s.id).join(',')", context), "ui_design,arch_design,implement,verify");
  assert.equal(vm.runInContext("flowPlan.items[0].ids[0]", context), "r_gem");
});
