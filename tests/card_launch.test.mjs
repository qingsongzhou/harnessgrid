import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../src/harnessgrid/ui_assets/app.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];

function createCardContext(globals) {
  return vm.createContext({
    ...globals,
    document: { addEventListener() {}, ...globals.document },
  });
}

test("preview waits, default launch displays progress without a second execute", () => {
  const polls = [];
  const context = createCardContext({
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
  const context = createCardContext({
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

for (const mode of ["accepted", "unsupported", "rejected", "error", "launchFailed", "replayed", "antigravity"]) {
  test("card launch notification: " + mode, async () => {
    const messages = [], polls = [], toasts = [];
    const context = createCardContext({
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
    if (mode === "antigravity") bridge.hostName = "Antigravity";
    assert.equal(vm.runInContext('councilLetter("decision")', context), "D");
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
    const count = ["unsupported","replayed","antigravity"].includes(mode) ? 0 : 1;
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
    if (mode === "antigravity") {
      assert.equal(messages.length, 1, "only the terminal message should move the host view");
      assert.match(messages[0][1], /tsk_test.*completed/);
      assert.equal(state.notifyChatTaskId, null);
      return;
    }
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
    const context = createCardContext({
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
    const context = createCardContext({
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

function notificationFixture() {
  const context = createCardContext({
    window: {addEventListener() {}}, document: {documentElement: {dataset: {}}},
    navigator: {language: "zh"}, setTimeout() {}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const api = vm.runInContext("showToast = () => {}; ({bridge,state,reportOnce,reportEvents,notifyTaskCompletion,latestMilestone,restoreOutbox,writeNotifyStore,renderCouncilCard})", context);
  api.state.notifyChatTaskId = "mine";
  api.state.data = {task_id:"mine",status:"running",playbook_id:"council_decision"};
  api.sent = [];
  api.bridge.sendMessage = async text => {api.sent.push(text); return true;};
  return api;
}

test("blocked host skips superseded milestones and terminal backlog but preserves failover", async () => {
  const a = notificationFixture();
  let resume;
  const send = a.bridge.sendMessage;
  a.bridge.sendMessage = text => new Promise(resolve => {resume = () => resolve(true);});
  const start = a.reportOnce("mine/start","start");
  a.bridge.sendMessage = send;
  a.latestMilestone.set("mine","mine/progress/3");
  const old = a.reportOnce("mine/progress/3","partial");
  a.latestMilestone.set("mine","mine/milestone/4");
  const newer = a.reportOnce("mine/milestone/4","synthesis");
  const alert = a.reportOnce("mine/5","fallback");
  a.state.data.status = "ready_to_apply";
  const done = a.notifyTaskCompletion("mine","ready_to_apply");
  resume();
  await Promise.all([start,old,newer,alert,done]);
  assert.equal(a.sent.length,2);
  assert.equal(a.sent[0],"fallback");
  assert.match(a.sent[1],/ready_to_apply/);
});

test("restored outbox retires obsolete launch, progress and waiting messages", async () => {
  const a = notificationFixture();
  a.state.data.status = "failed";
  a.writeNotifyStore("outbox",["start","progress/1","milestone/2","wait/3","4"].map(k=>JSON.stringify(["mine","mine/"+k,k])));
  a.restoreOutbox("mine");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(a.sent.length,1);
  assert.match(a.sent[0],/此前.*4/);
});

test("Codex routine progress stays on card, fallback still reaches chat", async () => {
  const a = notificationFixture();
  a.bridge.hostName = "Codex";
  a.reportEvents("mine",{status:"running",events:[
    {seq:1,event_type:"stage_started",stage_id:"decision",tech_detail:{priority:0}},
    {seq:2,event_type:"stage_started",stage_id:"decision",tech_detail:{priority:1,model:"backup",reason:"unavailable"}},
  ]});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(a.sent.length,1);
  assert.match(a.sent[0],/unavailable.*backup/);
});

test("stage timeout and backup coalesce, late chat gets an actionable failure without raw logs", async () => {
  const a = notificationFixture();
  a.state.lang = "zh";
  a.bridge.hostName = "Codex";
  const res = {status:"running",events:[
    {seq:1,event_type:"stage_timeout",stage_id:"a",tech_detail:{code:"stage_timeout"}},
    {seq:2,event_type:"stage_started",stage_id:"a",tech_detail:{priority:1,model:"backup",channel:"second",reason:"stage_timeout"}},
    {seq:3,event_type:"stage_failed",stage_id:"b",tech_detail:{code:"permission_cancelled"}},
  ]};
  a.reportEvents("mine", res);
  a.reportEvents("mine", res);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(a.sent.length, 1);
  assert.match(a.sent[0], /stage_timeout.*backup.*second/);
  assert.doesNotMatch(a.sent.join(""), /仍在执行|permission_cancelled/);
  assert.doesNotMatch(a.sent.join(""), /undefined/);
  Object.assign(a.state.data, {status:"failed", last_seq:4, blocker:{
    stage_id:"b", code:"permission_cancelled", reason_zh:"工具授权请求被取消",
    suggested_actions:["核对工具请求，仅允许必要操作。"], detail_excerpt:"private log",
  }});
  await a.notifyTaskCompletion("mine","failed");
  await a.notifyTaskCompletion("mine","failed");
  assert.equal(a.sent.length, 2);
  assert.match(a.sent[1], /授权请求被取消.*permission_cancelled.*仅允许必要操作/);
  assert.doesNotMatch(a.sent[1], /private log/);
});

test("busy slot is distinct from exhausted quota, terminal failure stays visible without ui/message", async () => {
  const a = notificationFixture();
  a.state.lang = "zh";
  a.state.data.status = "waiting_quota";
  a.reportEvents("mine", {status:"waiting_quota",events:[],
    blocker:{code:"pool_busy",reason_zh:"并发槽位已满",suggested_actions:["等待其他任务释放槽位。"]}});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(a.sent[0], /并发槽位已满.*等待其他任务/);
  assert.doesNotMatch(a.sent[0], /额度不足/);
  a.state.data.status = "ready_to_apply";
  a.bridge.sendMessage = async () => false;
  assert.equal(await a.notifyTaskCompletion("mine","ready_to_apply"), false);
  assert.match(a.renderCouncilCard(a.state.data), /宿主未确认聊天通知.*hgrid status mine --follow/);
  a.bridge.sendMessage = async () => true;
  assert.equal(await a.notifyTaskCompletion("mine","ready_to_apply"), true);
  assert.doesNotMatch(a.renderCouncilCard(a.state.data), /宿主未确认聊天通知/);
});

test("poll disconnect is visible until recovery and a paged backlog drains immediately", async () => {
  const timers = [];
  const context = createCardContext({
    window: {addEventListener() {}}, document: {documentElement: {dataset: {}}},
    navigator: {language: "zh"}, setTimeout(fn,ms) {timers.push([fn,ms]); return timers.length;}, clearTimeout() {},
  });
  vm.runInContext(script, context);
  const a = vm.runInContext("updateCouncilCard = render = showToast = () => {}; ({bridge,state,startPolling,renderCouncilCard})",context);
  a.state.data = {task_id:"mine",status:"running",playbook_id:"council_decision"};
  a.state.view = "run";
  a.state.lang = "zh";
  a.bridge.callTool = async () => { throw new Error("offline"); };
  timers.length = 0; // Ignore the host initialization timeout.
  a.startPolling("mine", 0);
  await timers.shift()[0]();
  assert.match(a.renderCouncilCard(a.state.data), /上次状态.*正在重连.*hgrid status mine/);
  a.bridge.callTool = async () => ({ok:true,task_id:"mine",status:"running",next_seq:50,has_more:true,events:[]});
  await timers.shift()[0]();
  assert.doesNotMatch(a.renderCouncilCard(a.state.data), /正在重连/);
  assert.equal(timers[0][1], 0);
  a.bridge.callTool = async () => ({ok:true,task_id:"mine",status:"completed",next_seq:51,has_more:false,events:[]});
  await timers.shift()[0]();
  assert.equal(a.state.data.status, "completed");
  assert.equal(timers.length, 0);
});

test("fast completion retires a rejected launch without replay", async () => {
  const timers = [], messages = [];
  const context = createCardContext({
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
  assert.equal(messages.length, 2);
  assert.match(messages[1], /completed/);
});

test("intermediate notification retries rejection and deduplicates acknowledgments", async () => {
  const context = createCardContext({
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
  const context = createCardContext({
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
  const context = createCardContext({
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
  const context = createCardContext({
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
  const context = createCardContext({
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
  const context = createCardContext({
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
    const ctx = createCardContext({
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
  const context = createCardContext({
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
    subscription_usage: [
      {channel_label:"已耗尽的订阅", quota_pools:[{pool:"weekly", exhausted:true,
        remaining_fraction:0, freshness:"stale", windows:[{window:"weekly",remaining_fraction:0,remaining_tokens:0}]}]},
      {channel_label:"<custom>", quota_pools:[{pool:"shared",freshness:"fresh",remaining_fraction:.005,
        windows:[{window:"5h",remaining_fraction:.005,remaining_tokens:5,used_tokens:995}]}]},
      {channel_label:"待重置", quota_pools:[{pool:"weekly", exhausted:true,remaining_fraction:0,
        latest_reading:{hold_reason:"awaiting_reset",remaining_fraction:.94}}]},
      {channel_label:"未上报", quota_pools:[]}
    ],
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
  assert.match(htmlV1, /主力充沛 · 实时探针 · 新鲜 · 剩余 68%/);
  assert.match(htmlV1, /订阅用量 · 4 个渠道 · 2 个额度池已排除/);
  assert.match(htmlV1, /已排除，等待历史额度重置.*最新读数，剩余 94%/s);
  assert.match(htmlV1, /已用 995 tokens · 剩余 5 tokens/);
  assert.match(htmlV1, /剩余 &lt;1%/);
  assert.match(htmlV1, /&lt;custom&gt;/);
  assert.match(htmlV1, /剩余 0 tokens/);
  assert.match(htmlV1, /用量未知/);
  assert.match(htmlV1, /低置信度测试提示/);
  context.window._editStep(0);
  const htmlEdit = renderPlanCard(state.data);
  assert.match(htmlEdit, /<option value="r_gem" selected>gemini-4-neon<\/option>/);
  assert.doesNotMatch(htmlEdit, /<option[^>]*>gemini-4-neon \(/);
  context.window._closeStep();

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

test("council card keeps concise roster and preserves optional C seat recommendation", async () => {
  const context = createCardContext({
    window: { addEventListener() {} },
    document: { documentElement: { dataset: {} }, getElementById() { return null; }, querySelectorAll() { return []; } },
    navigator: { language: "zh-CN" },
    setTimeout() {},
    clearTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, state, renderPlanCard } = vm.runInContext("render = showToast = () => {}; ({bridge, state, renderPlanCard})", context);

  const ch6Plan = {
    view: "plan",
    plan_id: "pln_aa11bb22cc",
    task_id: "tsk_aa11bb22cc",
    plan_revision: 1,
    goal: "原 Oracle 问题，补充官方文档、两个项目源码、工作流和成本边界核查",
    playbook_id: "council_decision",
    workflow_mode: "council",
    recommendation: {
      mode: "council",
      profile: "council",
      confidence_level: "high",
      summary_zh: "智能推荐：并行决策 · 源码与架构选型（L3）",
    },
    council_dossier: {
      task_analysis: {
        primary_category: "source_architecture",
        primary_label_zh: "源码与架构选型",
        secondary_categories: ["product_comparison"],
        epu: { E: 2, P: 2, U: 1, reasons: { E: ["跨源码与文档 (E=2)"], P: ["调用链边界核查 (P=2)"], U: ["边界歧义 (U=1)"] } },
        risk: { risk_floor: "L3" },
        final_level: "L3",
      },
      d_reservation: {
        model: "gpt-6.3-astra",
        rationale_zh: "先预留 gpt-6.3-astra 担任独立裁决 D；状态：待人工确认资格。",
        backups: [
          { model: "gpt-6.2-astra", pool_note_zh: "与主选 D 共享配额池，渠道级限流时非独立替补", reroute_plan: null },
        ],
        top_candidates: [
          {
            model: "gpt-6.3-astra",
            channel_label: "Codex Plus",
            rank_index_or_score: 83.1,
            score_is_calibrated_blind_eval: false,
            breakdown: { tier_fit: 34, decision_chain_pref: 14 },
            evidence: { status_label_zh: "暂定", sample_count: 0, evidence_sources: ["config_tag", "user_preference"] },
          },
        ],
        excluded: [{ route_id: "local:antigravity:gemini_sub:claude-opus-5-5", reason: "scarce_excluded_non_scarce_adjudicator_available" }],
      },
      ab_allocation: { complementarity_zh: "A 席 gemini-4-carbon 跨文件追踪源码，B 席 grok-4.7 独立核查产品边界。" },
      c_gate: {
        enabled: false,
        proposal: {
          suggested_route_id: "r_opus",
          incremental_cost_notice_zh: "当前 C 席保持关闭；若手动启用 claude-opus-5-5 将消耗稀缺第三方配额并重确认。",
        },
      },
      budget_and_quota: { status_zh: "仅使用包月订阅池；未知新鲜度已禁用充沛加分。" },
      why_not: ["为什么不用 gemini-4-carbon 做 D：优先预留 gpt-6.3-astra 裁决，保留 Carbon 追踪长上下文源码并避免自审。"],
      unverified_and_unmet: ["裁决与领域分项质量尚无实测盲测样本（当前 0/20，显示为「暂定」）"],
    },
    available_models: [
      { route_id: "r_carbon", account_id: "g", quota_pool_id: "antigravity:g:gemini", channel_label: "Antigravity", model: "gemini-4-carbon", family: "gemini", harness: "antigravity", cost_mode: "subscription_quota", tier: "flagship", quota_tier: "abundant", quota_freshness: "unknown", supports_model_selection: true },
      { route_id: "r_grok", account_id: "x", channel_label: "Grok Build", model: "grok-4.7", family: "xai", harness: "grok", cost_mode: "subscription_quota", tier: "balanced", quota_tier: "abundant", quota_freshness: "unknown", supports_model_selection: true },
      { route_id: "r_astra", account_id: "c", channel_label: "Codex Plus", model: "gpt-6.3-astra", family: "openai", harness: "codex", cost_mode: "subscription_quota", tier: "flagship", quota_tier: "standard", quota_freshness: "unknown", supports_model_selection: true },
      { route_id: "r_opus", account_id: "g", channel_label: "Antigravity", model: "claude-opus-5-5", family: "anthropic", harness: "antigravity", cost_mode: "subscription_quota", tier: "flagship", quota_tier: "scarce", quota_freshness: "unknown", supports_model_selection: true },
    ],
    roster: [
      { stage_id: "analyst_a", route_id: "r_carbon", fallback_route_ids: [], skipped: false },
      { stage_id: "analyst_b", route_id: "r_grok", fallback_route_ids: [], skipped: false },
      { stage_id: "analyst_c", skipped: true },
      { stage_id: "decision", route_id: "r_astra", fallback_route_ids: [], skipped: false },
    ],
  };

  bridge.onToolResult({ structuredContent: ch6Plan });
  const collapsedHtml = renderPlanCard(state.data);
  assert.match(collapsedHtml, /源码与架构选型.*L3/);
  assert.doesNotMatch(collapsedHtml, /E\/P\/U=2\/2\/1/);
  assert.doesNotMatch(collapsedHtml, /任务分析|Task Analysis|先预留 gpt-6\.3-astra/);
  assert.doesNotMatch(collapsedHtml, /为什么不用 gemini-4-carbon 做 D/);

  assert.match(collapsedHtml, /gpt-6\.3-astra/);
  assert.match(collapsedHtml, /确认并开始/);

  const quota = vm.runInContext("_quotaMetaText", context);
  const route = {account_id:"sub", harness:"example", quota_pool_id:"example:sub:default", quota_freshness:"unknown"};
  const pool = {quota_pool_id:route.quota_pool_id, freshness:"fresh", source:"live_probe", remaining_fraction:0.82};
  state.data.subscription_usage = [{account_id:"other", harness:"example", quota_pools:[pool]}];
  assert.doesNotMatch(quota(route), /82%/);
  state.data.subscription_usage.push({account_id:"sub", harness:"example", quota_pools:[pool]});
  assert.match(quota(route), /82%/);
  assert.doesNotMatch(quota({...route,quota_pool_id:"example:sub:weekly"}), /82%/);
  assert.equal(route.quota_freshness, "unknown");

  // _refreshUsage still updates live [data-seat-quota] badges even if an intermediate render() replaced the original panel
  const seatBadge = { dataset: { seatQuota: "r_carbon" }, title: "", textContent: "" };
  const origDocQSA = context.document.querySelectorAll;
  context.document.querySelectorAll = sel => (sel === "[data-seat-quota]" ? [seatBadge] : (origDocQSA ? origDocQSA.call(context.document, sel) : []));
  bridge.callTool = async (name, arg) => {
    assert.equal(name, "hgrid_ui_open_console");
    assert.equal(arg.refresh_usage_only, true);
    return {
      ok: true,
      subscription_usage: [{
        account_id: "g",
        harness: "antigravity",
        quota_pools: [{
          quota_pool_id: "antigravity:g:gemini",
          quota_tier: "abundant",
          freshness: "fresh",
          source: "live_probe",
          remaining_fraction: 0.91,
        }],
      }],
    };
  };
  const detachedPanel = { isConnected: false, open: true, querySelector: () => ({ textContent: "" }) };
  await context.window._refreshUsage({ disabled: false, closest: () => detachedPanel });
  assert.match(seatBadge.textContent, /91%/);
  context.document.querySelectorAll = origDocQSA;

  // Toggling C on uses the proposed gap-filling route (r_opus) and updates C status banner
  context.window._planSetSkipC(false);
  assert.equal(vm.runInContext("flowPlan.items.length", context), 4);
  assert.equal(vm.runInContext("flowPlan.items[2].ids[0]", context), "r_opus");
  assert.doesNotMatch(renderPlanCard(state.data), /任务分析|Task Analysis/);
});

test("confirm button switches to disabled running state with live elapsed timer and completion renders summary", async () => {
  const intervals = [];
  let cleared = 0;
  let now = 1000000;
  const clockNodes = [{ textContent: "0s" }];
  const context = createCardContext({
    Date: { now: () => now },
    window: { addEventListener() {} },
    document: {
      documentElement: { dataset: {} },
      querySelectorAll(sel) { return sel === "[data-elapsed-clock]" ? clockNodes : []; },
    },
    navigator: { language: "zh-CN" },
    setTimeout() {},
    clearTimeout() {},
    setInterval(fn, ms) {
      intervals.push({ fn, ms });
      return intervals.length;
    },
    clearInterval() { cleared += 1; },
  });
  vm.runInContext(script, context);
  const { bridge, state, renderPlanCard, renderCouncilCard } = vm.runInContext(
    "render = showToast = startPolling = updateCouncilCard = () => {}; ({ bridge, state, renderPlanCard, renderCouncilCard })",
    context,
  );
  state.lang = "zh";
  const planData = {
    view: "plan",
    plan_id: "pln_aa11bb22cc",
    task_id: "tsk_aa11bb22cc",
    plan_revision: 1,
    playbook_id: "council_decision",
    workflow_mode: "council",
    goal: "评估方案",
    roster: [
      { stage_id: "analyst_a", title: "独立评审 A", route_id: "r1", model: "Alpha", harness: "codex", channel_label: "Codex" },
      { stage_id: "decision", title: "审核汇总", route_id: "r2", model: "Beta", harness: "claude_code", channel_label: "Claude" },
    ],
    available_models: [
      { route_id: "r1", model: "Alpha", harness: "codex", account_id: "codex", channel_label: "Codex", cost_mode: "subscription_quota" },
      { route_id: "r2", model: "Beta", harness: "claude_code", account_id: "claude", channel_label: "Claude", cost_mode: "subscription_quota" },
    ],
  };
  bridge.onToolResult({ structuredContent: planData });
  assert.match(renderPlanCard(state.data), /确认并开始/);

  let resolveLaunch;
  bridge.callTool = async (name) => {
    if (name === "hgrid_ui_execute_plan") {
      return await new Promise((resolve) => { resolveLaunch = resolve; });
    }
    return { ok: true };
  };
  const launchPromise = context.window._planExecute("pln_aa11bb22cc");
  // While launch request is in-flight, confirm button is disabled and shows elapsed time
  const launchingHtml = renderPlanCard(state.data);
  assert.match(launchingHtml, /已确认执行中/);
  assert.match(launchingHtml, /disabled/);
  assert.equal(intervals.length, 1);

  now += 4000;
  intervals[0].fn();
  assert.equal(clockNodes[0].textContent, "4s");

  resolveLaunch({ ok: true, task_id: "tsk_aa11bb22cc", status: "running" });
  await launchPromise;
  assert.equal(state.view, "run");

  // Running card shows disabled "已确认执行中" indicator with live elapsed timer
  const runHtml = renderCouncilCard(state.data);
  assert.match(runHtml, /已确认执行中/);
  assert.match(runHtml, /data-elapsed-clock="btn"/);
  assert.match(runHtml, /data-elapsed-clock="run"/);

  // Completed card renders final workflow, changes from preset, and per-stage durations
  state.data.status = "completed";
  state.data.timings = { total_ms: 15200, stages_ms: { analyst_a: 6400, decision: 8800 } };
  state.data.council_progress = {
    total_reviews: 1,
    completed_reviews: 1,
    seats: [{ stage_id: "analyst_a", state: "complete" }, { stage_id: "decision", state: "complete" }],
    assignments: {
      analyst_a: { model: "Alpha-Backup", observed: true, channel: "Codex", priority: 1, cost_mode: "subscription_quota" },
      decision: { model: "Beta", observed: true, channel: "Claude", priority: 0, cost_mode: "subscription_quota" },
    },
    subscriptions: { analyst_a: "codex_alt", decision: "claude" },
    switched: ["analyst_a"],
    summary: "最终结论",
  };
  state.data.execution_summary = {
    workflow_mode: "council",
    workflow_label_zh: "并行决策",
    workflow_label_en: "Council",
    total_ms: 15200,
    stages: [
      { stage_id: "analyst_a", title: "独立评审 A", duration_ms: 6400 },
      { stage_id: "decision", title: "审核汇总", duration_ms: 8800 },
    ],
    changes_from_preset: [
      { kind: "runtime_failover", summary_zh: "环节「独立评审 A」执行中由 Alpha 切换至第 1 替补 Alpha-Backup（原因：rate_limit）" },
    ],
    has_changes: true,
  };
  intervals[0].fn();
  assert.ok(cleared >= 1, "elapsed timer stops automatically on terminal status");

  const doneHtml = renderCouncilCard(state.data);
  assert.match(doneHtml, /最终流程.*并行决策/);
  assert.match(doneHtml, /相对预设变更/);
  assert.match(doneHtml, /切换至第 1 替补 Alpha-Backup/);
  assert.match(doneHtml, /6\.4s/);
  assert.match(doneHtml, /8\.8s/);

  state.data.execution_summary.changes_from_preset = [];
  assert.doesNotMatch(renderCouncilCard(state.data), /相对预设无变更/);
  state.data.execution_summary.preset_available = true;
  assert.match(renderCouncilCard(state.data), /相对预设无变更/);
});

test("waiting and failed cards render localized, escaped blocker suggestions", () => {
  const context = createCardContext({
    window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
    navigator: { language: "en" }, setTimeout() {},
  });
  vm.runInContext(script, context);
  const { state, renderCouncilCard } = vm.runInContext("({ state, renderCouncilCard })", context);
  const data = {
    playbook_id: "code_strict",
    status: "waiting_quota",
    blocker: {
      suggested_actions: ["等待额度恢复"],
      suggested_actions_en: ["Check <quota>"],
    },
  };
  state.lang = "zh";
  assert.match(renderCouncilCard(data), /下一步建议[\s\S]*等待额度恢复/);
  state.lang = "en";
  data.status = "failed";
  assert.match(renderCouncilCard(data), /Suggested next steps[\s\S]*Check &lt;quota&gt;/);
  data.status = "running";
  assert.doesNotMatch(renderCouncilCard(data), /Suggested next steps/);
});

test("error tool result (ok:false without view) renders error card instead of empty console", () => {
  const root = { innerHTML: "", querySelector() { return null; }, style: {}, append() {} };
  const context = createCardContext({
    window: { addEventListener() {} },
    document: {
      documentElement: { dataset: {} },
      getElementById(id) { return id === "root" ? root : null; },
      createElement() { return { className: "", style: {}, append() {} }; },
    },
    navigator: { language: "zh-CN" },
    setTimeout() {},
  });
  vm.runInContext(script, context);
  const { bridge, state, renderErrorCard } = vm.runInContext("({ bridge, state, renderErrorCard })", context);
  const errPayload = {
    ok: false,
    error: "read_only_conflict",
    user_message: "目标要求只读，无法使用写入流程。请使用议会或先修订任务目标。",
  };
  bridge.onToolResult({ structuredContent: errPayload });
  assert.equal(state.view, "error");
  const html = renderErrorCard(state.data);
  assert.match(html, /无法生成执行排班/);
  assert.match(html, /read_only_conflict/);
  assert.match(html, /目标要求只读，无法使用写入流程/);
  assert.doesNotMatch(html, /<select\b/);
});
