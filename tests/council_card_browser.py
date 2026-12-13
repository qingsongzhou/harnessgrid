"""Optional offline regression using Playwright and local Chrome."""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def check_card(path: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 360, "height": 420})
        page.route("**/*", lambda route: route.abort())
        page.set_content(path.read_text(encoding="utf-8"))
        page.evaluate("""async () => {
          const check = (ok, msg) => { if (!ok) throw Error(msg); };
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
          let tick;
          window.setInterval = fn => {tick = fn; return 42;};
          bridge.callTool = async () => ({ok:true, status, council_progress:structuredClone(progress)});
          startPolling("test", 0);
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
          for (let i=0; i<60; ++i) await tick();
          mutations.disconnect();
          check(changes === 0, "idle redraw");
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
          status = "running";
          seats[0].state = seats[1].state = "complete";
          seats[2].state = "running";
          progress.completed_reviews = 2;
          await tick();
          check(card.textContent.includes("2/2") && !card.querySelector(".council-notice"), "resume");
          status = "ready_to_apply";
          seats[2].state = "complete";
          progress.summary = "Final report";
          await tick();
          check(card.textContent.includes("Final report") && !state.pollTimer, "terminal state");
          check(events.isConnected && document.activeElement === toggle, "remounted details");
        }""")
        browser.close()


if __name__ == "__main__":
    default = Path(__file__).resolve().parents[1] / "src/harnessgrid/ui_assets/app.html"
    check_card(Path(sys.argv[1]) if len(sys.argv) > 1 else default)
