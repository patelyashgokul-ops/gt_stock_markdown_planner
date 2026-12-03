/** @odoo-module **/
import { Component, onMounted, onWillStart, onWillUnmount, proxy, signal, useProps } from "@odoo/owl";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatMonetary, formatFloat } from "@web/views/fields/formatters";
import { deserializeDateTime, formatDateTime, serializeDateTime } from "@web/core/l10n/dates";

export class MarkdownDashboard extends Component {
    static template = "gt_stock_markdown_planner.Dashboard";
    props = useProps(standardActionServiceProps);
    exceptionRef = signal.ref();
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = proxy({ options: null, data: null, loading: true, refreshing: false,
            error: "", filters: { minimum_age_days: 30 }, dates: { period_from: "", period_to: "" } });
        this.sequence = 0;
        onWillStart(() => this.changeCompany());
        onMounted(() => {
            if (this.props.action.params?.focus === "exceptions") {
                this.exceptionRef()?.scrollIntoView({ block: "start" });
            }
        });
        onWillUnmount(() => { this.sequence++; });
    }
    async changeCompany(companyId = null) {
        const sequence = ++this.sequence;
        this.state.data = null;
        this.state.options = null;
        this.state.error = "";
        this.state.loading = true;
        this.state.dates = { period_from: "", period_to: "" };
        try {
            const options = await this.orm.call("gt.markdown.dashboard", "filter_options", [companyId]);
            if (sequence !== this.sequence) { return; }
            this.state.options = options;
            this.state.filters = { company_id: options.company_id, minimum_age_days: 30,
                warehouse_id: options.default_warehouse_id || options.warehouses[0]?.id || false,
                pricelist_id: options.default_pricelist_id || options.pricelists[0]?.id || false };
            await this.load();
        } catch {
            if (sequence === this.sequence) {
                this.state.error = _t("Reporting is unavailable. Check your role and company access, then retry.");
                this.state.loading = false;
            }
        }
    }
    async load(refresh = false) {
        if (refresh && this.refreshInFlight) { return; }
        if (refresh) { this.refreshInFlight = true; }
        const sequence = ++this.sequence;
        this.state.loading = true;
        this.state.refreshing = Boolean(this.refreshInFlight);
        this.state.error = "";
        try {
            const data = await this.orm.call("gt.markdown.dashboard", refresh ? "refresh_inventory" : "get_dashboard",
                [{ ...this.state.filters }]);
            if (sequence !== this.sequence) { return; }
            this.state.data = data;
            if (refresh) {
                this.notification.add(data.inventory_failure || _t("Inventory analysis refreshed."),
                    { type: data.inventory_failure ? "warning" : "success" });
            }
        } catch {
            if (sequence === this.sequence) {
                this.state.error = _t("Unable to load this scope. Retained information is stale. Check filters and access, then retry.");
            }
        } finally {
            if (refresh) {
                this.refreshInFlight = false;
                this.state.refreshing = false;
            }
            if (sequence === this.sequence) {
                this.state.loading = false;
            }
        }
    }
    setFilter(key, event) {
        this.state.data = null;
        this.state.filters[key] = key === "state" ? event.target.value : (Number(event.target.value) || false);
        if (key === "minimum_age_days") { this.state.filters[key] = Number(event.target.value); }
        this.load();
    }
    setDate(key, event) {
        this.state.dates[key] = event.target.value;
        this.state.data = null;
        this.state.filters[key] = event.target.value
            ? serializeDateTime(luxon.DateTime.fromISO(event.target.value)) : false;
        this.load();
    }
    money(value) { return formatMonetary(value, { currencyId: this.state.data?.currency_id }); }
    number(value) { return formatFloat(value, { digits: [16, 2] }); }
    date(value) { return value ? formatDateTime(deserializeDateTime(value)) : "—"; }
    bar(value, rows, key = "value") {
        const max = Math.max(...rows.map(row => row[key]), 1);
        return `width: ${Math.max(0, value / max * 100)}%`;
    }
    async open(target) {
        try {
            const action = await this.orm.call("gt.markdown.dashboard", "drilldown", [{ ...this.state.filters }, target]);
            action.views ||= [[false, "list"], [false, "form"]];
            await this.action.doAction(action);
        } catch {
            this.notification.add(_t("These records are unavailable. Check your company and reporting access."), { type: "warning" });
        }
    }
    openCampaign(id) {
        return this.action.doAction({ type: "ir.actions.act_window", res_model: "gt.markdown.campaign",
            res_id: id, views: [[false, "form"]], context: { allowed_company_ids: [this.state.filters.company_id] } });
    }
}
registry.category("actions").add("gt_markdown_dashboard", MarkdownDashboard);
