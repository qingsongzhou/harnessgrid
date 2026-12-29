"""Optional offline regression using Playwright and local Chrome."""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright
from test_v8_workflow import WorkflowCardTest


def check_confirm_bridge(path: Path) -> None:
    """Click the real iframe button through postMessage and the real MCP handler."""
    fixture = WorkflowCardTest()
    fixture.setUp()
    try:
        meta = {"threadId": "browser-native"}
        def rpc(name, arguments):
            return fixture.server.handle_message({"jsonrpc": "2.0", "id": 1,
                "method": "tools/call", "params": {"name": name, "arguments": arguments,
                "_meta": meta}})

        plan = rpc("hgrid_plan", {"goal": "接力实现", "workspace_path": str(fixture.work)})["result"]
        plan_id = plan["structuredContent"]["plan_id"]
        rpc("hgrid_chat_plan", {"action": "show", "plan_id": plan_id})
        launches = []
        messages = []

        def dispatch(request):
            method = request["method"]
            params = request.get("params", {})
            if method == "tools/call":
                reply = rpc(params["name"], params["arguments"])
                if params["name"] == "hgrid_ui_execute_plan":
                    # A subsequent status call can reap the completed worker before the click returns.
                    tid = reply["result"]["structuredContent"]["task_id"]
                    launches.append((reply, fixture.server._launches[tid]))
                return {**reply, "id": request["id"]}
            if method == "ui/message":
                messages.append(params)
            result = {"hostCapabilities": {"message": {}}, "hostContext": {"locale": "zh-CN"}} if method == "ui/initialize" else {}
            return {"jsonrpc": "2.0", "id": request["id"], "result": result}

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            page = browser.new_page()
            page.expose_function("dispatchRPC", dispatch)
            parent = '''<iframe src="https://card.invalid/card" width="700" height="600"></iframe>
                <script>window.addEventListener('message', async e => {
                    if (e.data.id) e.source.postMessage(await dispatchRPC(e.data), '*');
                });</script>'''
            page.route("https://card.invalid/**", lambda route: route.fulfill(content_type="text/html",
                body=parent if route.request.url.endswith("/host") else path.read_text(encoding="utf-8")))
            page.goto("https://card.invalid/host")
            frame = page.frame_locator("iframe")
            page.evaluate("plan => document.querySelector('iframe').contentWindow.postMessage({method:'ui/notifications/tool-result', params:plan}, '*')", plan)
            frame.locator("#go").click(timeout=10000)
            page.wait_for_function("() => !document.querySelector('iframe').contentDocument.querySelector('#go')", timeout=10000)
            assert len(launches) == 1, launches
            reply, worker = launches[0]
            result = reply["result"]["structuredContent"]
            assert result.get("task_id"), result
            worker.join(timeout=10)
            assert not worker.is_alive()
            assert fixture.calls
            browser.close()
    finally:
        fixture.doCleanups()


def check_card(path: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 360, "height": 420})
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=path.read_text(encoding="utf-8"))
                   if route.request.url == "https://card.invalid/" else route.abort())
        page.goto("https://card.invalid/")
        for width in (320, 360, 375, 480):
            page.set_viewport_size({"width": width, "height": 520})
            page.evaluate("""async () => {
              const check = (ok, msg) => { if (!ok) throw Error(msg); };
              const models = ["one","two"].map(route_id => ({
                route_id, account_id:route_id, harness:"mock", model:"long".repeat(25),
                cost_mode:"subscription_quota"
              }));
              state.lang="zh";
              state.view="plan";
              state.data={plan_id:"draft",workflow_mode:"relay",available_models:models};
              flowPlan=null; editing=null; historyStack=[];
              render();
              const strip=document.querySelector("#flow");
              check(strip.children.length===4 && strip.scrollWidth>strip.clientWidth,"relay columns");
              _editStep(4);
              const name=document.querySelector("#stepName");
              name.value="新环节";
              name.dispatchEvent(new Event("input"));
              editing.dest=1;
              _planAddBackup();
              _pickRoute(0,"two");
              check(editing.step.ids.join()==="two,one","swap subscriptions");
              check(document.querySelector("#go").disabled,"editor must block launch");
              check(document.documentElement.scrollWidth<=innerWidth,"page overflow");
              if(innerWidth<=380) {
                const labels=document.querySelectorAll("#modal .grid label");
                check(labels[1].offsetTop>labels[0].offsetTop,"stacked route picker");
              }
              const original=bridge.callTool;
              bridge.callTool=async (tool,args)=>{
                check(tool==="hgrid_ui_open_console","unexpected tool");
                return args.refresh_plan_id ? {plan_id:"updated",available_models:models} : {ok:true};
              };
              await toggleSettings();
              await _refreshConsole();
              check(document.querySelector("#settingsBtn").textContent.includes("返回流程配置"),"return");
              await toggleSettings();
              bridge.callTool=original;
              check(document.querySelector("#stepName").value==="新环节","editor draft");
              _commitStep(false);
              check(flowPlan.items[1].ids.join()==="two,one","insert and preserve routes");
              _undoFlow();
              check(flowPlan.items.length===4,"undo insertion");
            }""")
        page.set_viewport_size({"width": 360, "height": 420})
        page.evaluate("""async () => {
          const check = (ok, msg) => { if (!ok) throw Error(msg); };
          {
            const original = bridge.callTool;
            state.lang = "zh";
            state.data = {plan_id:"keep", subscription_usage:[{channel_label:"First",quota_pools:[]}]};
            const box = document.createElement("div");
            box.innerHTML = usagePanel(state.data.subscription_usage);
            document.body.prepend(box);
            box.firstElementChild.open = true;
            let usageCalls = 0;
            bridge.callTool = async (name, args) => {
              check(name === "hgrid_ui_open_console" && args.refresh_usage_only,"usage-only call");
              usageCalls++;
              return {ok:true, subscription_usage:[{channel_label:"Updated",quota_pools:[]}]};
            };
            const button = box.querySelector("button");
            await Promise.all([_refreshUsage(button),_refreshUsage(button)]);
            check(usageCalls === 1 && box.textContent.includes("Updated") && box.firstElementChild.open
              && state.data.plan_id === "keep", "refresh retains selection and skips duplicate calls");
            bridge.callTool = async () => ({ok:true,refresh_failed:["codex"],
              subscription_usage:[{harness:"codex",channel_label:"Updated",quota_pools:[]}]});
            await _refreshUsage(box.querySelector("button"));
            check(box.textContent.includes("Updated 刷新失败") && !box.textContent.includes("已检查任务完成后"),
              "partial probe failure is not announced as post-run usage");
            bridge.callTool = async () => ({ok:true,pending:["other"],refresh_failed:["antigravity"],
              subscription_usage:[{harness:"antigravity",channel_label:"Updated",quota_pools:[]}]});
            await _refreshUsage(box.querySelector("button"));
            const usageStatus = box.querySelector("[role=status]").textContent;
            check(usageStatus.includes("other 仍在刷新") && usageStatus.includes("Updated 刷新失败")
              && usageStatus.includes("上次读数") && state.data.plan_id === "keep",
              "pending updates and failed providers both remain identifiable");
            bridge.callTool = async () => {throw Error("offline")};
            await _refreshUsage(box.querySelector("button"));
            check(box.textContent.includes("已保留") && box.textContent.includes("Updated"), "failed refresh");
            box.remove();
            bridge.callTool = original;
          }
          const seats = ["analyst_a", "analyst_b", "decision"].map(stage_id =>
            ({stage_id, state: "pending"}));
          const progress = {seats, completed_reviews: 0, total_reviews: 2, models: {}};
          let status = "running";
          state.lang = "zh";
          state.view = "run";
          state.detailsOpen = true;
          state.data = {task_id:"test", playbook_id:"council_decision", status,
            roster: seats.map(item => ({...item, model:"Primary"})),
            events: Array.from({length:8}, (_, seq) => ({seq, user_message:"event " + seq}))};
          render();
          let tick = null;
          let delays = [];
          let nextId = 1;
          window.setTimeout = (fn, ms) => { tick = fn; delays.push(ms); return ++nextId; };
          window.clearTimeout = () => { tick = null; };
          bridge.callTool = async () => ({ok:true, status, council_progress:structuredClone(progress)});
          check(!state.pollTimer, "unexpected automatic polling on history render");
          await window._refreshProgress();
          check(!state.pollTimer, "manual refresh started timer");
          const original = document.querySelector("[data-council]");
          state.lastPlanId = "pln_replay";
          bridge.onToolResult({structuredContent:{view:"plan", plan_id:"pln_replay"}});
          check(original.isConnected && state.data.task_id === "test", "host remounted old plan");
          window._toggleLive();
          check(delays[0] === 0, "explicit live refresh should poll immediately");
          const card = document.querySelector("[data-council]");
          const first = card.querySelector(".council-pill");
          const events = card.querySelector(".council-events");
          const toggle = card.querySelector("[aria-expanded]");
          toggle.focus();
          events.scrollTop = 20;
          const height = card.offsetHeight;
          const scroll = events.scrollTop;
          check(scroll > 0, "expected scrollable details");
          seats[0].state = "running";
          progress.models.analyst_a = "Primary";
          await tick();
          check(first.textContent.includes("评审中"), "start");
          let changes = 0;
          const mutations = new MutationObserver(list => changes += list.length);
          mutations.observe(card.parentNode, {subtree:true, childList:true, attributes:true});
          for (let i=0; i<60; ++i) {
            bridge.applyHostContext({locale:"zh-CN"});
            await tick();
          }
          mutations.disconnect();
          check(changes === 0, "idle redraw");
          check(delays.includes(2000) && Math.max(...delays) <= 2000, "healthy live polling exceeded 2s");
          progress.switched = ["analyst_a"];
          progress.models.analyst_a = "Long-backup-model-name-".repeat(5);
          await tick();
          check(first.textContent.includes("替补") && first.textContent.includes("Long-backup"), "backup");
          check(first.isConnected && card.offsetHeight === height, "layout shift");
          check(document.activeElement === toggle && events.scrollTop === scroll, "lost focus or scroll");
          status = "waiting_quota";
          seats[1].state = "waiting";
          await tick();
          check(card.querySelector(".council-notice"), "missing wait notice");
          check(state.pollTimer, "waiting_quota must keep watching for recovery");
          status = "running";
          seats[0].state = seats[1].state = "complete";
          seats[2].state = "running";
          progress.completed_reviews = 2;
          await tick();
          check(card.textContent.includes("2/2") && !card.querySelector(".council-notice"), "resume");
          const strip = card.querySelector(".council-pills");
          const judge = strip.querySelector(".council-pill:last-child");
          check(judge.querySelector("b").textContent.startsWith("D · "), "skipped C renumbered judge");
          check(strip.scrollWidth <= strip.clientWidth + 1 &&
            judge.getBoundingClientRect().right <= innerWidth, "judge requires horizontal scrolling");
          const clocks = {total_ms:8400000, since_resume_ms:12000};
          check(runClockMs({total_ms:8400000, since_resume_ms:0}) === 0 &&
            runClockMs({total_ms:13000}) === 13000, "resume at zero or old server");
          syncRunClock(state.data.task_id, runClockMs(clocks));
          const afterPause = renderCouncilCard({...state.data, timings:clocks});
          check(getLiveElapsedSeconds() === 12 && afterPause.includes("恢复后") &&
            afterPause.includes("已恢复执行"), "clock included time before recovery");
          const stale = {stage_id:"decision", event_type:"task_failed_closed", user_message:"Old error"};
          const failed = {...state.data, status:"failed", events:[stale],
            blocker:{reason_zh:"缺少下一步", suggested_actions:["hgrid resume test"]}};
          const notices = data => {
            const tmp = document.createElement("template");
            tmp.innerHTML = renderCouncilCard(data);
            return tmp.content.querySelector('[data-part="notices"]').textContent;
          };
          check(notices(failed).includes("hgrid resume test") && !notices(failed).includes("Old error"),
            "actionable blocker should replace old errors");
          const resumed = {...state.data, events:[stale, {event_type:"worker_resumed"},
            {stage_id:"decision", event_type:"repair_triggered", user_message:"Current repair"}]};
          check(!notices(resumed).includes("Old error") && notices(resumed).includes("Current repair"),
            "resumed card must show only current notices");
          check(!notices({...resumed, status:"ready_to_apply"}).includes("Current repair"),
            "finished card must not report ongoing repair");
          status = "ready_to_apply";
          seats[2].state = "complete";
          progress.summary = "Final report";
          progress.assignments = {analyst_a:{model:"Backup", observed:true, priority:2, channel:"Team Plus"}};
          await tick();
          check(card.textContent.includes("第 2 替补") && card.textContent.includes("Team Plus"), "attribution");
          check(card.textContent.includes("Final report") && !state.pollTimer, "terminal state");
          check(events.isConnected && document.activeElement === toggle, "remounted details");
          state.data.artifacts_manifest = [{artifact:"decision"}];
          state.data.council_progress.summary = "OUTCOME: SYNTHESIZE\\n下一步：复核";
          state.data.council_decision_markdown = "Full report <script>ignored</script>";
          state.data.decision_truncated = false;
          state.detailsOpen = false;
          render();
          const read = document.querySelector("[data-read-decision]");
          check(read && document.querySelector(".council-summary").textContent.includes("综合采纳"),
            "no direct path to verdict");
          read.click();
          await Promise.resolve();
          check(document.querySelector('[data-part="reports"] .report-markdown').textContent ===
            state.data.council_decision_markdown && document.activeElement.matches(".utab.active"),
            "full report unavailable or focus lost");
          delete state.artifactCache["test:decision"];
          state.data.decision_truncated = true;
          bridge.callTool = async (name, arg) => ({ok:name === "hgrid_ui_read_artifact" &&
            arg.artifact === "decision", eof:true, chunk_utf8:"Complete artifact"});
          await window._openDecision();
          check(document.querySelector('[data-part="reports"] .report-markdown').textContent === "Complete artifact",
            "truncated report used as full decision");
          state.data.council_progress.summary = "1. **结论**\\n2. `code`\\n3. <script>unsafe</script>";
          state.data.council_progress.same_family_analysts = ["analyst_b"];
          state.data.council_progress.subscription_usage = [{account_id:"sub", quota_pools:[
            {pool:"pool", freshness:"fresh", remaining_fraction:.73}]}];
          render();
          check(document.querySelector(".council-summary ol strong")?.textContent==="结论" &&
            document.querySelector(".council-summary code")?.textContent==="code" &&
            !document.querySelector(".council-summary script"), "unsafe or missing Markdown");
          check(document.querySelector("[data-family-review]")?.textContent.includes("B") &&
            document.querySelector(".usage-panel[open]")?.textContent.includes("73%"),
            "no observed family or subscription balance");

          {
            const models = ["a","fresh-b","d"].map(route_id => ({
              route_id, account_id:route_id, harness:"mock", model:"model-"+route_id, cost_mode:"subscription_quota"
            }));
            const plan = {plan_id:"fresh",playbook_id:"council_decision",available_models:models,
              roster:["analyst_a","analyst_b","decision"].map((stage_id,i)=>({stage_id,route_id:models[i].route_id}))};
            launchedPlan = {id:"old",flow:{mode:"council",parallel:true,items:plan.roster.map(row=>({
              id:row.stage_id, title:row.stage_id, ids:["unavailable"]}))}};
            state.data.status="failed";
            render();
            bridge.callTool=async()=>plan;
            const root=document.getElementById("root"), height=root.getBoundingClientRect().height;
            const scroll=window.scrollY;
            await window._replan();
            check(Math.abs(root.getBoundingClientRect().height-height)<1 && scroll===window.scrollY,
              "reconfiguration resized the host or scrolled away");
            const offset=root.scrollTop;
            document.querySelectorAll("#flow .node")[1].click();
            const selected=document.querySelector('select[onchange^="_pickRoute"]');
            check(selected && selected.value==="fresh-b" && selected.selectedOptions[0].text.includes("model-fresh-b"),
              "B did not show the refreshed primary model");
            document.querySelector('button[onclick="_commitStep(false)"]').click();
            await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
            check(Math.abs(root.getBoundingClientRect().height-height)<1 && scroll===window.scrollY &&
              offset===root.scrollTop && flowPlan.items[1].ids[0]==="fresh-b", "save lost model or scrolled");
          }
        }""")
        # Brand-new isolated browser context (simulating destroyed & recreated iframe with null history.state)
        fresh_ctx = browser.new_context(viewport={"width": 360, "height": 420})
        fresh_page = fresh_ctx.new_page()
        fresh_page.route(
            "**/*",
            lambda route: route.fulfill(content_type="text/html", body=path.read_text(encoding="utf-8"))
            if route.request.url == "https://fresh-card.invalid/"
            else route.abort(),
        )
        fresh_page.goto("https://fresh-card.invalid/")
        fresh_page.evaluate("""async () => {
          const check = (ok, msg) => { if (!ok) throw Error(msg); };
          check(window.history.state === null, "expected empty history.state in fresh iframe");
          const sent = [];
          let ackedTerminal = null;
          bridge.initialized = true;
          bridge.hostCapabilities = { message: true };
          bridge.sendMessage = async text => { sent.push(text); return true; };
          bridge.callTool = async (name, args) => {
            check(name === "hgrid_ui_poll_events", "expected poll reconciliation");
            if (args.ack_terminal) ackedTerminal = args.ack_terminal;
            return {
              ok: true,
              task_id: "tsk_a998dbf415",
              playbook_id: "council_decision",
              status: "ready_to_apply",
              next_seq: 14,
              has_more: false,
              events: [],
              council_progress: {
                completed_reviews: 2,
                total_reviews: 2,
                roster: [
                  { stage_id: "analyst_a", model: "gemini-4-neon", skipped: false },
                  { stage_id: "analyst_b", model: "grok-4.7", skipped: false },
                  { stage_id: "decision", model: "gemini-4-carbon", skipped: false },
                ],
                seats: [
                  { stage_id: "analyst_a", state: "complete" },
                  { stage_id: "analyst_b", state: "complete" },
                  { stage_id: "decision", state: "complete" },
                ],
                summary: "Recovered Personal Context synthesis report",
              },
              chat_notify: {
                authorized: args.plan_id === "pln_a998dbf415",
                plan_id: "pln_a998dbf415",
                notify_pending: !ackedTerminal,
                acked_keys: ["tsk_a998dbf415/start"],
                outbox: [],
                terminal_acked_status: ackedTerminal,
              },
            };
          };
          bridge.onToolResult({
            structuredContent: {
              view: "plan",
              plan_id: "pln_a998dbf415",
              playbook_id: "council_decision",
              roster: [
                { stage_id: "analyst_a", model: "gemini-4-neon", skipped: false },
                { stage_id: "analyst_b", model: "grok-4.7", skipped: false },
                { stage_id: "decision", model: "gemini-4-carbon", skipped: false },
              ],
            },
          });
          await new Promise(r => setTimeout(r, 50));
          const card = document.querySelector("[data-council]");
          check(card && card.textContent.includes("Recovered Personal Context synthesis report"), "card must render recovered decision report");
          check(sent.length === 1 && sent[0].includes("ready_to_apply"), "must deliver missed completion chat notice once");
          check(ackedTerminal === "ready_to_apply", "must persist terminal ack back to server");
        }""")
        fresh_ctx.close()
        browser.close()


if __name__ == "__main__":
    default = Path(__file__).resolve().parents[1] / "src/harnessgrid/ui_assets/app.html"
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    check_confirm_bridge(path)
    check_card(path)
