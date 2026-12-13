import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../src/harnessgrid/ui_assets/app.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];

for (const mode of ["accepted", "unsupported", "rejected", "error", "launchFailed", "replayed"]) {
  test("card launch notification: " + mode, async () => {
    const messages = [], polls = [], toasts = [];
    const context = vm.createContext({
      window: { addEventListener() {} }, document: { documentElement: { dataset: {} } },
      navigator: { language: "en" }, setTimeout() {}, polls, toasts,
    });
    // Hold initialization at the host handshake and inject the card's tool responses.
    vm.runInContext(script, context);
    const { bridge, state } = vm.runInContext(`
      render = () => {};
      updateCouncilCard = () => {};
      startPolling = (id, _seq, once = false) => polls.push(id + ":" + (once ? "once" : "live"));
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
    bridge.callTool = async () => {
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
    assert.equal(messages.length, ["unsupported", "launchFailed", "replayed"].includes(mode) ? 0 : 1);
    if (mode === "replayed") return;
    if (messages.length) {
      assert.equal(messages[0][0], "ui/message");
      assert.match(messages[0][1], /tsk_test/);
      assert.match(messages[0][1], /Delta, Beta/);
      assert.equal(messages[0][1].includes("Gamma"), !state.planSkipC);
      assert.doesNotMatch(messages[0][1], /Alpha|Final/);
    }
    if (mode !== "launchFailed") {
      assert.equal(state.view, "run");
      assert.equal(toasts.at(-1).includes("notification unavailable"), mode !== "accepted");
    }
  });
}
