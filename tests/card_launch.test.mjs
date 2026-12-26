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

test("primary-only (priority=0) council and relay runs emit milestone progress notifications without failover", async () => {
  const sent = [];
  const context = vm.createContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "zh-CN" }, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, state, reportEvents } = vm.runInContext(
    "showToast = () => {}; ({bridge, state, reportEvents})", context);
  bridge.hostCapabilities = { message: true };
  bridge.sendMessage = async text => { sent.push(text); return true; };

  // 1. Council run where analyst_a finishes first while analyst_b is still running, then decision starts (all priority=0)
  const councilRoster = [
    { stage_id: "analyst_a", model: "gemini-4-neon", skipped: false },
    { stage_id: "analyst_b", model: "grok-4.7", skipped: false },
    { stage_id: "analyst_c", model: "skipped", skipped: true },
    { stage_id: "decision", model: "gemini-4-carbon", skipped: false },
  ];
  state.notifyChatTaskId = "tsk_a998dbf415";
  state.data = { task_id: "tsk_a998dbf415", playbook_id: "council_decision", status: "running", roster: councilRoster };

  // Initial parallel launch (seq 2, 3) with priority=0 must NOT duplicate the /start notification
  reportEvents("tsk_a998dbf415", {
    status: "running",
    has_more: false,
    events: [
      { seq: 2, stage_id: "analyst_a", event_type: "stage_started", tech_detail: { model: "gemini-4-neon", priority: 0 } },
      { seq: 3, stage_id: "analyst_b", event_type: "stage_started", tech_detail: { model: "grok-4.7", priority: 0 } },
    ],
    council_progress: {
      completed_reviews: 0, total_reviews: 2, models: { analyst_a: "gemini-4-neon", analyst_b: "grok-4.7" },
      seats: [{ stage_id: "analyst_a", state: "running" }, { stage_id: "analyst_b", state: "running" }, { stage_id: "decision", state: "pending" }],
    },
  });
  assert.equal(sent.length, 0, "initial stage_started must not spam duplicate launch notice");

  // Analyst A finishes while Analyst B is still running -> partial progress update
  reportEvents("tsk_a998dbf415", {
    status: "running",
    has_more: false,
    events: [{ seq: 6, stage_id: "analyst_a", event_type: "stage_completed", tech_detail: { duration_ms: 144562 } }],
    council_progress: {
      completed_reviews: 1, total_reviews: 2, models: { analyst_a: "gemini-4-neon", analyst_b: "grok-4.7" },
      seats: [{ stage_id: "analyst_a", state: "complete" }, { stage_id: "analyst_b", state: "running" }, { stage_id: "decision", state: "pending" }],
    },
  });
  await new Promise(r => setImmediate(r));
  assert.equal(sent.length, 1);
  assert.match(sent[0], /阶段进展.*A · 独立决策.*1\/2/);

  // Analyst B finishes AND Synthesis (decision) starts in the same poll batch -> coalesced into 1 synthesis milestone
  reportEvents("tsk_a998dbf415", {
    status: "running",
    has_more: false,
    events: [
      { seq: 8, stage_id: "analyst_b", event_type: "stage_completed", tech_detail: { duration_ms: 151502 } },
      { seq: 9, stage_id: "decision", event_type: "stage_started", tech_detail: { model: "gemini-4-carbon", channel: "Antigravity (Google AI Pro)", priority: 0 } },
    ],
    council_progress: {
      completed_reviews: 2, total_reviews: 2,
      models: { analyst_a: "gemini-4-neon", analyst_b: "grok-4.7", decision: "gemini-4-carbon" },
      seats: [{ stage_id: "analyst_a", state: "complete" }, { stage_id: "analyst_b", state: "complete" }, { stage_id: "decision", state: "running" }],
    },
  });
  await new Promise(r => setImmediate(r));
  assert.equal(sent.length, 2, "must coalesce completion + synthesis start into a single milestone notice");
  assert.match(sent[1], /独立评审已完成（2\/2）.*gemini-4-carbon.*审核汇总/);

  // 2. Sequential Relay run with priority=0 emits handoff milestone on stage 2
  sent.length = 0;
  const relayRoster = [
    { stage_id: "arch_design", title: "架构设计", skipped: false },
    { stage_id: "implement", title: "研发实现", skipped: false },
    { stage_id: "verify", title: "跨家族验收", skipped: false },
  ];
  state.notifyChatTaskId = "tsk_relay00001";
  state.data = { task_id: "tsk_relay00001", playbook_id: "code_strict", status: "running", roster: relayRoster };
  reportEvents("tsk_relay00001", {
    status: "running",
    has_more: false,
    events: [
      { seq: 4, stage_id: "arch_design", event_type: "stage_completed", tech_detail: {} },
      { seq: 5, stage_id: "implement", event_type: "stage_started", tech_detail: { model: "gpt-6.3-astra", channel: "Codex Plus", priority: 0 } },
    ],
    council_progress: {
      seats: [{ stage_id: "arch_design", state: "complete" }, { stage_id: "implement", state: "running" }, { stage_id: "verify", state: "pending" }],
    },
  });
  await new Promise(r => setImmediate(r));
  assert.equal(sent.length, 1);
  assert.match(sent[0], /阶段进展（2\/3）.*gpt-6\.3-astra.*研发实现/);
});

test("freshly remounted opaque-origin iframe (null history.state + SecurityError replaceState) reconciles server ledger and delivers missed completion once", async () => {
  const chatMessages = [];
  // Authoritative server-side SQLite notification ledger simulation
  const serverLedger = {
    plan_id: "pln_a998dbf415",
    task_id: "tsk_a998dbf415",
    status: "running",
    playbook_id: "council_decision",
    acked_keys: new Set(),
    outbox: new Map(),
    terminal_acked_status: null,
    notify_pending: true,
    events: [
      { seq: 1, event_type: "execution_plan_announced", tech_detail: { roster: [
        { stage_id: "analyst_a", model: "gemini-4-neon", skipped: false },
        { stage_id: "analyst_b", model: "grok-4.7", skipped: false },
        { stage_id: "decision", model: "gemini-4-carbon", skipped: false },
      ] } },
      { seq: 2, stage_id: "analyst_a", event_type: "stage_started", tech_detail: { model: "gemini-4-neon", priority: 0 } },
      { seq: 3, stage_id: "analyst_b", event_type: "stage_started", tech_detail: { model: "grok-4.7", priority: 0 } },
    ],
  };

  function handleServerTool(name, args) {
    if (name === "hgrid_ui_execute_plan") {
      return {
        view: "run",
        task_id: serverLedger.task_id,
        plan_id: serverLedger.plan_id,
        playbook_id: serverLedger.playbook_id,
        status: "running",
        last_seq: 0,
        chat_notify: {
          authorized: true,
          plan_id: serverLedger.plan_id,
          notify_pending: true,
          acked_keys: [],
          outbox: [],
          terminal_acked_status: null,
        },
      };
    }
    if (name === "hgrid_ui_poll_events") {
      const authorized = args.plan_id === serverLedger.plan_id;
      if (authorized) {
        for (const k of args.ack_keys || []) {
          serverLedger.acked_keys.add(k);
          serverLedger.outbox.delete(k);
        }
        for (const k of args.remove_outbox_keys || []) serverLedger.outbox.delete(k);
        for (const item of args.add_outbox || []) {
          if (!serverLedger.acked_keys.has(item[1])) serverLedger.outbox.set(item[1], item);
        }
        if (args.ack_terminal) {
          serverLedger.terminal_acked_status = args.ack_terminal;
          if (!args.ack_terminal.startsWith("failed:")) serverLedger.notify_pending = false;
        }
      }
      const evs = serverLedger.events.filter(e => e.seq > (args.after_seq || 0));
      const lastSeq = serverLedger.events.at(-1)?.seq || 0;
      const effectivePending = authorized
        ? (serverLedger.terminal_acked_status === serverLedger.status ? false : serverLedger.notify_pending)
        : false;
      return {
        ok: true,
        task_id: serverLedger.task_id,
        playbook_id: serverLedger.playbook_id,
        status: serverLedger.status,
        events: evs,
        next_seq: lastSeq,
        has_more: false,
        council_progress: {
          roster: serverLedger.events[0].tech_detail.roster,
          completed_reviews: 2,
          total_reviews: 2,
          seats: [
            { stage_id: "analyst_a", state: serverLedger.status === "ready_to_apply" ? "complete" : "running" },
            { stage_id: "analyst_b", state: serverLedger.status === "ready_to_apply" ? "complete" : "running" },
            { stage_id: "decision", state: serverLedger.status === "ready_to_apply" ? "complete" : "pending" },
          ],
          summary: serverLedger.status === "ready_to_apply" ? "Final synthesis decision." : null,
        },
        chat_notify: {
          authorized,
          plan_id: authorized ? serverLedger.plan_id : null,
          notify_pending: effectivePending,
          acked_keys: authorized ? Array.from(serverLedger.acked_keys) : [],
          outbox: authorized ? Array.from(serverLedger.outbox.values()) : [],
          terminal_acked_status: authorized ? serverLedger.terminal_acked_status : null,
        },
      };
    }
    throw new Error("unexpected tool " + name);
  }

  function mountFreshOpaqueIframe() {
    // Brand-new iframe with null history.state and opaque-origin SecurityError on replaceState
    const opaqueHistory = {
      state: null,
      replaceState() {
        throw new Error("SecurityError: Failed to execute 'replaceState' on 'History'");
      },
    };
    const ctx = vm.createContext({
      window: { addEventListener() {}, history: opaqueHistory },
      document: { documentElement: { dataset: {} } },
      navigator: { language: "zh-CN" },
      setTimeout() {},
      clearTimeout() {},
    });
    vm.runInContext(script, ctx);
    const api = vm.runInContext("render = updateCouncilCard = showToast = () => {}; ({bridge, state})", ctx);
    api.bridge.initialized = true;
    api.bridge.hostCapabilities = { message: true };
    api.bridge.callTool = async (name, args) => handleServerTool(name, args);
    api.bridge.sendMessage = async text => { chatMessages.push(text); return true; };
    return { ctx, ...api };
  }

  const cachedPlanPayload = {
    view: "plan",
    plan_id: "pln_a998dbf415",
    playbook_id: "council_decision",
    workflow_mode: "council",
    available_models: [
      { route_id: "r1", model: "gemini-4-neon", account_id: "g", harness: "antigravity", cost_mode: "subscription_quota" },
      { route_id: "r2", model: "grok-4.7", account_id: "x", harness: "grok", cost_mode: "subscription_quota" },
      { route_id: "r3", model: "gemini-4-carbon", account_id: "g", harness: "antigravity", cost_mode: "subscription_quota" },
    ],
    roster: [
      { stage_id: "analyst_a", route_id: "r1", model: "gemini-4-neon", skipped: false },
      { stage_id: "analyst_b", route_id: "r2", model: "grok-4.7", skipped: false },
      { stage_id: "analyst_c", skipped: true },
      { stage_id: "decision", route_id: "r3", model: "gemini-4-carbon", skipped: false },
    ],
  };

  // Step 1: Frame 1 opens plan card and user clicks Confirm & Start
  const frame1 = mountFreshOpaqueIframe();
  frame1.bridge.onToolResult({ structuredContent: cachedPlanPayload });
  await frame1.ctx.window._planExecute("pln_a998dbf415");
  await new Promise(r => setImmediate(r));
  assert.equal(chatMessages.length, 1);
  assert.match(chatMessages[0], /tsk_a998dbf415 已启动 \(started\)/);
  assert.ok(serverLedger.acked_keys.has("tsk_a998dbf415/start"), "start ack must persist to server ledger");

  // Step 2: User switches to another conversation -> Frame 1 is destroyed; background worker finishes to ready_to_apply
  serverLedger.status = "ready_to_apply";
  serverLedger.events.push(
    { seq: 6, stage_id: "analyst_a", event_type: "stage_completed", tech_detail: {} },
    { seq: 8, stage_id: "analyst_b", event_type: "stage_completed", tech_detail: {} },
    { seq: 9, stage_id: "decision", event_type: "stage_started", tech_detail: { model: "gemini-4-carbon", priority: 0 } },
    { seq: 11, stage_id: "decision", event_type: "stage_completed", tech_detail: {} },
    { seq: 14, event_type: "task_ready_to_apply", tech_detail: {} },
  );

  // Step 2b: Another conversation opens read-only monitor (no plan_id) -> must NEVER hijack or emit chat messages
  const otherConvMonitor = mountFreshOpaqueIframe();
  otherConvMonitor.bridge.onToolResult({ structuredContent: { view: "monitor", task_id: "tsk_a998dbf415", status: "ready_to_apply" } });
  await new Promise(r => setImmediate(r));
  assert.equal(chatMessages.length, 1, "read-only monitor in another conversation must never send chat notifications");

  // Step 3: User switches back to original conversation -> Host mounts brand-new Frame 2 (history.state === null) and replays cached plan result
  const frame2 = mountFreshOpaqueIframe();
  frame2.bridge.onToolResult({ structuredContent: cachedPlanPayload });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(frame2.state.view, "run", "remounted plan card must auto-recover to run/decision view");
  assert.equal(frame2.state.data.status, "ready_to_apply");
  assert.equal(chatMessages.length, 2, "remounted card must immediately deliver missed ready_to_apply notification");
  assert.match(chatMessages[1], /tsk_a998dbf415.*ready_to_apply/);
  assert.equal(serverLedger.terminal_acked_status, "ready_to_apply", "terminal ack must persist to server ledger");
  assert.equal(serverLedger.notify_pending, false);

  // Step 4: User switches away and back a 3rd time -> Host mounts Frame 3 (history.state === null) -> recovers view silently with 0 duplicate messages
  const frame3 = mountFreshOpaqueIframe();
  frame3.bridge.onToolResult({ structuredContent: cachedPlanPayload });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(frame3.state.view, "run");
  assert.equal(frame3.state.data.status, "ready_to_apply");
  assert.equal(chatMessages.length, 2, "subsequent remounts must never re-send already acknowledged completion");
});

test("plan card displays bound goal, revision, quota explainability, recomputes on mode switch, and sends identity on execute", async () => {
  const toolCalls = [];
  const context = vm.createContext({
    window: { addEventListener() {} },
    document: { documentElement: { dataset: {} }, getElementById() { return null; }, querySelectorAll() { return []; } },
    navigator: { language: "zh-CN" },
    setTimeout() {},
    clearTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, state, renderPlanCard } = vm.runInContext("render = showToast = () => {}; ({bridge, state, renderPlanCard})", context);
  bridge.initialized = true;
  bridge.hostCapabilities = { message: false };

  const v1Plan = {
    view: "plan",
    plan_id: "pln_1234567890",
    task_id: "tsk_1234567890",
    plan_revision: 1,
    goal: "重构后端路由器与配额账本协议",
    goal_digest: "abcd1234abcd1234",
    config_digest: "cfg0000111122223",
    playbook_id: "council_decision",
    workflow_mode: "council",
    recommendation: {
      mode: "council",
      profile: "council",
      confidence_level: "high",
      summary_zh: "智能推荐：并行决策",
      pruning_reasons: {},
    },
    risk_notices: ["低置信度测试提示"],
    available_models: [
      {
        route_id: "r_gem", account_id: "agy", channel_label: "Google AI Pro", model: "gemini-4-neon",
        family: "gemini", harness: "antigravity", cost_mode: "subscription_quota", tier: "balanced",
        quota_tier: "abundant", quota_source: "live_probe", quota_freshness: "fresh", remaining_fraction: 0.68,
        supports_model_selection: true,
      },
      {
        route_id: "r_codex", account_id: "codex", channel_label: "Codex Plus", model: "gpt-6.2-sol",
        family: "openai", harness: "codex", cost_mode: "subscription_quota", tier: "economy_fast",
        quota_tier: "abundant", quota_source: "static_rule", quota_freshness: "unknown", remaining_fraction: null,
        supports_model_selection: true,
      },
    ],
    roster: [
      { stage_id: "analyst_a", route_id: "r_gem", fallback_route_ids: ["r_codex"], skipped: false },
      { stage_id: "analyst_b", route_id: "r_codex", fallback_route_ids: ["r_gem"], skipped: false },
      { stage_id: "analyst_c", skipped: true },
      { stage_id: "decision", route_id: "r_gem", fallback_route_ids: ["r_codex"], skipped: false },
    ],
  };

  bridge.callTool = async (name, args) => {
    toolCalls.push({ name, args });
    if (name === "hgrid_ui_open_console" && args.recompute_plan_id) {
      return {
        ...v1Plan,
        ok: true,
        plan_revision: 2,
        workflow_mode: "relay",
        playbook_id: "app_builder",
        recommendation: {
          mode: "relay",
          profile: "arch_impl",
          confidence_level: "high",
          summary_zh: "智能推荐：级联实现 · 架构研发",
          pruning_reasons: { ui_design: "无界面改动已省去" },
        },
        roster: [
          { stage_id: "arch_design", title: "架构设计", route_id: "r_gem", fallback_route_ids: ["r_codex"], skipped: false },
          { stage_id: "implement", title: "研发实现", route_id: "r_gem", fallback_route_ids: ["r_codex"], skipped: false },
          { stage_id: "verify", title: "测试", route_id: "r_codex", fallback_route_ids: [], skipped: false },
        ],
      };
    }
    if (name === "hgrid_ui_execute_plan") {
      return { ok: true, task_id: "tsk_1234567890", status: "running" };
    }
    if (name === "hgrid_ui_poll_events") {
      return { ok: false, error: "task_not_found:tsk_1234567890" };
    }
    return { ok: true };
  };

  bridge.onToolResult({ structuredContent: v1Plan });
  const htmlV1 = renderPlanCard(state.data);
  assert.match(htmlV1, /重构后端路由器与配额账本协议/);
  assert.match(htmlV1, /tsk_1234567890 · v1/);
  assert.match(htmlV1, /主力充沛 · 实时探针 · 新鲜 · 68%/);
  assert.match(htmlV1, /低置信度测试提示/);

  const workingBridge = bridge.callTool;
  bridge.callTool = async () => ({ok:false});
  await context.window._mode("relay");
  assert.equal(state.data.plan_revision, 1);
  assert.equal(state.planExecuting, false);
  bridge.callTool = workingBridge;
  // Switching mode calls server recompute, bumps revision to v2, recomputes seats & backups, and keeps goal displayed!
  await context.window._mode("relay");
  assert.equal(state.data.plan_revision, 2);
  const htmlV2 = renderPlanCard(state.data);
  assert.match(htmlV2, /重构后端路由器与配额账本协议/);
  assert.match(htmlV2, /tsk_1234567890 · v2/);
  assert.match(htmlV2, /裁剪理由/);
  assert.ok(toolCalls.some(c => c.name === "hgrid_ui_open_console" && c.args.recompute_plan_id === "pln_1234567890" && c.args.workflow_mode === "relay"));

  // Executing binds task_id, plan_revision, goal_digest, config_digest
  await context.window._planExecute("pln_1234567890");
  const execCall = toolCalls.find(c => c.name === "hgrid_ui_execute_plan");
  assert.ok(execCall);
  assert.equal(execCall.args.task_id, "tsk_1234567890");
  assert.equal(execCall.args.plan_revision, 2);
  assert.equal(execCall.args.goal_digest, "abcd1234abcd1234");
  assert.equal(execCall.args.config_digest, "cfg0000111122223");
});
