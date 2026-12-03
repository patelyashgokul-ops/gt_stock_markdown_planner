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
test("P5 dashboard: company switching clears amounts and incompatible filters", async () => {
    const next = deferred();
    const c = controller({ call: () => next.promise });
    c.state.data = { company_id: 1, inventory: { aging_cost: 4800 } };
    c.state.filters = { company_id: 1, warehouse_id: 10, pricelist_id: 11,
        category_id: 12, planner_id: 13, state: "active", period_from: "2026-01-01 00:00:00" };
    c.load = async () => {};
    const changing = MarkdownDashboard.prototype.changeCompany.call(c, 2);
    expect(c.state.data).toBe(null);
    expect(c.state.options).toBe(null);
    next.resolve({ company_id: 2, warehouses: [{ id: 20 }], pricelists: [{ id: 21 }] });
    await changing;
    expect(c.state.filters.company_id).toBe(2);
    expect(c.state.filters.warehouse_id).toBe(20);
    expect(c.state.filters.pricelist_id).toBe(21);
    expect(c.state.filters.category_id).toBe(undefined);
    expect(c.state.filters.planner_id).toBe(undefined);
    expect(c.state.filters.period_from).toBe(undefined);
});
test("P5 dashboard: changing filters cannot queue a duplicate inventory refresh", async () => {
    const scan = deferred();
    let calls = 0;
    const c = controller({ call: (_model, method) => {
        calls++;
        return method === 'refresh_inventory' ? scan.promise : Promise.resolve({ scope: 'new' });
    } });
    const pending = MarkdownDashboard.prototype.load.call(c,true);
    await MarkdownDashboard.prototype.load.call(c,false);
    expect(c.state.refreshing).toBe(true);
    await MarkdownDashboard.prototype.load.call(c,true);
    expect(calls).toBe(2);
    scan.resolve({ scope: 'old' });
    await pending;
    expect(c.state.refreshing).toBe(false);
    expect(c.state.data.scope).toBe('new');
});
