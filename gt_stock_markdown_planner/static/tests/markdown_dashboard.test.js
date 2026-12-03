import { expect, test } from "@odoo/hoot";
import { MarkdownDashboard } from "@gt_stock_markdown_planner/js/markdown_dashboard";

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
    return { promise, resolve, reject };
}
function controller(orm) {
    return { sequence: 0, orm, state: { data: null, loading: false, refreshing: false,
        error: "", filters: { company_id: 1 } }, notification: { add() {} } };
}
test("P5 dashboard: older response cannot overwrite a newer filter response", async () => {
    const first = deferred();
    const second = deferred();
    let calls = 0;
    const c = controller({ call: () => ++calls === 1 ? first.promise : second.promise });
    const old = MarkdownDashboard.prototype.load.call(c);
    expect(c.state.loading).toBe(true);
    c.state.filters = { company_id: 2 };
    const latest = MarkdownDashboard.prototype.load.call(c);
    second.resolve({ company_id: 2 });
    await latest;
    first.resolve({ company_id: 1 });
    await old;
    expect(c.state.data.company_id).toBe(2);
    expect(c.state.loading).toBe(false);
});
test("P5 dashboard: failed reload retains successful data and shows an error", async () => {
    const c = controller({ call: () => Promise.reject(new Error("offline")) });
    c.state.data = { company_id: 1, inventory: { aging_cost: 4800 } };
    await MarkdownDashboard.prototype.load.call(c);
    expect(c.state.data.inventory.aging_cost).toBe(4800);
    expect(c.state.error.length > 0).toBe(true);
    expect(c.state.loading).toBe(false);
});
test("P5 dashboard: duplicate refresh is suppressed while one is pending", async () => {
    let calls = 0;
    const pending = deferred();
    const c = controller({ call: () => { calls++; return pending.promise; } });
    const first = MarkdownDashboard.prototype.load.call(c, true);
    await MarkdownDashboard.prototype.load.call(c, true);
    expect(calls).toBe(1);
    pending.resolve({ inventory_failure: false });
    await first;
    expect(c.state.refreshing).toBe(false);
});
