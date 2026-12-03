"""Reporting boundaries tested on real ORM records, not dashboard stub data."""
import json
import platform
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import tagged
from .common import MarkdownCase
from .test_campaign import TestCampaign
from ..models.scan import ScanWizard
from ..models.calculation import bucket


@tagged('post_install', '-at_install')
class TestReporting(TestCampaign):
    # Inherited workflow tests also exercise stored reporting-field recomputation.

    def test_release_operational_campaign_list_keeps_creation(self):
        """Analytics must not replace the Planner's default campaign list."""
        view = self.env['gt.markdown.campaign'].with_user(self.planner).get_view(view_type='list')
        self.assertEqual(view['id'], self.env.ref('gt_stock_markdown_planner.campaign_list').id)
        from lxml import etree
        self.assertEqual(etree.fromstring(view['arch']).get('create'), '1')
        analytics = self.env.ref('gt_stock_markdown_planner.action_campaign_analytics')
        self.assertEqual(analytics.view_id, self.env.ref('gt_stock_markdown_planner.campaign_analytics_list'))
        self.assertEqual(etree.fromstring(analytics.view_id.arch_db).get('create'), '0')

    def service(self, user=None):
        user = user or self.planner
        return self.env['gt.markdown.dashboard'].with_user(user).with_context(
            allowed_company_ids=((self.company | self.other) & user.company_ids).ids)

    def filters(self, **values):
        return dict(company_id=self.company.id, warehouse_id=self.warehouse.id,
                    pricelist_id=self.pricelist.id, minimum_age_days=30, **values)

    def test_p5_empty_roles_and_forged_filters(self):
        """P5-T01,02,63,64,67,69..74,76,78."""
        viewer = self.service(self.viewer).with_context(allowed_company_ids=self.company.ids)
        self.assertIsNone(viewer.get_dashboard(self.filters())['inventory'])
        self.assertEqual(viewer.get_dashboard(self.filters())['campaign_count'], 0)
        self.assertEqual(viewer.get_dashboard(self.filters(state=''))['campaign_count'],0)
        with self.assertRaises(AccessError): viewer.refresh_inventory(self.filters())
        outsider = self.env['res.users'].create(dict(name='Unrelated', login='p5_unrelated',
            group_ids=[Command.set(self.env.ref('base.group_user').ids)]))
        with self.assertRaises(AccessError): self.service(outsider).get_dashboard(self.filters())
        for bad in ({'company_id': self.other.id}, {'warehouse_id': self.warehouse2.id},
                    {'pricelist_id': self.pricelist2.id}, {'company_id': [self.company.id]},
                    {'warehouse_id': True}, {'pricelist_id': '1'}, {'minimum_age_days': -1},
                    {'state': 'forged'}, {'state': []}, {'state': {}}, {'state': 0},
                    {'sudo': True}, {'category_id': 999999999}):
            filters = self.filters()
            filters.update(bad)
            with self.assertRaises((AccessError, ValidationError)):
                viewer.get_dashboard(filters)

    def test_p5_inventory_refresh_buckets_partial_and_no_mutation(self):
        """P5-T04,06,09..16,18,20..24,33,91,92."""
        q = self.quant(qty=30, days=100, reserved_quantity=10)
        self.quant(qty=80, days=210)
        broken = self.env['product.product'].create(dict(name='Invalid cost item', is_storable=True,
            standard_price=0, list_price=100, taxes_id=[Command.clear()]))
        self.quant(product=broken, qty=10)
        unknown = self.env['product.product'].create(dict(name='Unknown age item', is_storable=True,
            standard_price=10, list_price=100, taxes_id=[Command.clear()]))
        self.quant(product=unknown, in_date=fields.Datetime.now()+timedelta(days=1), qty=4)
        before = {m: self.env[m].search_count([]) for m in ('stock.move', 'account.move', 'mail.activity')}
        data = self.service().refresh_inventory(self.filters())
        inv = data['inventory']
        self.assertTrue(inv)
        self.assertEqual(inv['aging_cost'], 6000)
        self.assertEqual(inv['available_cost'], 6040)
        self.assertEqual(inv['eligible_cost'], 0)  # weighted age triggers 30%, blocked at cost 60
        self.assertEqual(inv['cost_exceptions'], 1)
        self.assertEqual(inv['unknown_count'], 1)
        buckets = {b['key']: b['value'] for b in inv['buckets']}
        self.assertEqual(buckets['91_180'], 1200)
        self.assertEqual(buckets['181_365'], 4800)
        self.assertEqual(buckets['unknown'], 40)
        line = self.env['gt.markdown.inventory.line'].search([('snapshot_id', '=', inv['id']), ('product_id', '=', self.product.id)])
        self.assertEqual(line.reserved_qty, 10)
        self.assertEqual(line.bucket_91_180_qty, 20)
        self.assertEqual(line.bucket_181_365_qty, 80)
        bucket_lines = self.env['gt.markdown.inventory.bucket'].search([('line_id','=',line.id)])
        self.assertEqual({b.bucket: b.available_qty for b in bucket_lines}, {'91_180':20, '181_365':80})
        self.assertEqual(q.quantity, 30)
        self.assertEqual(q.reserved_quantity, 10)
        self.assertEqual(before, {m: self.env[m].search_count([]) for m in before})
        for age, expected in ((0,'0_30'),(30,'0_30'),(31,'31_60'),(60,'31_60'),(61,'61_90'),
                              (90,'61_90'),(91,'91_180'),(180,'91_180'),(181,'181_365'),(365,'181_365'),(366,'366_plus'),(None,'unknown')):
            self.assertEqual(bucket(age), expected)

    def test_p5_refresh_failure_retention_and_staleness(self):
        """P5-T17..19: failed refresh commits failure metadata and retains successful result."""
        self.quant()
        service = self.service()
        first = service.refresh_inventory(self.filters())['inventory']
        with patch.object(ScanWizard, '_build_results', side_effect=ValidationError('controlled failure')):
            second = service.refresh_inventory(self.filters())['inventory']
        self.assertEqual(second['aging_cost'], 4800)
        self.assertEqual(second['analysis_at'], first['analysis_at'])
        self.assertTrue(second['stale'])
        self.assertTrue(second['failure'])
        recovered = service.refresh_inventory(self.filters())['inventory']
        self.assertFalse(recovered['stale'])
        self.assertFalse(recovered['failure'])
        zero = self.filters()
        zero['minimum_age_days'] = 0
        first_zero = service.refresh_inventory(zero)['inventory']
        second_zero = service.refresh_inventory(zero)['inventory']
        self.assertEqual(first_zero['id'],second_zero['id'])
        self.assertEqual(second_zero['aging_cost'],4800)

    def test_p5_financial_example_historical_reconciliation_and_dedup(self):
        """P5-T15,25..36: mandatory 13000/7300/10400 fixture, explicit immutable basis."""
        q = self.quant()
        b = self.env['product.product'].create(dict(name='Product B', is_storable=True,
            standard_price=25, list_price=50, taxes_id=[Command.clear()]))
        self.quant(product=b, qty=100)
        c = self.campaign(product_ids=[Command.set((self.product | b).ids)])
        c.action_submit()
        c.with_user(self.approver).action_approve()
        service = self.service()
        inv = service.refresh_inventory(self.filters())['inventory']
        data = service.get_dashboard(self.filters())
        totals = data['estimates']
        expected = dict(total_original_retail_value=13000, total_inventory_cost=7300,
            total_estimated_clearance_revenue=10400, total_estimated_gross_profit=3100,
            total_estimated_markdown_value=2600, original_profit=5700, profit_reduction=2600,
            original_margin=43.846153846, proposed_margin=29.807692307, margin_reduction=14.038461538)
        for key, value in expected.items():
            self.assertAlmostEqual(totals[key], value, places=6)
            self.assertAlmostEqual(c['report_'+key], value, places=6)
        self.assertEqual(inv['aging_cost'], 7300)
        self.assertEqual(inv['eligible_cost'], 7300)
        category_filters = self.filters(category_id=self.root.id)
        category_data = service.refresh_inventory(category_filters)
        self.assertEqual(category_data['inventory']['aging_cost'],4800)
        self.assertEqual(category_data['estimates']['total_estimated_clearance_revenue'],6400)
        action = service.drilldown(category_filters,'campaigns')
        details = self.env[action['res_model']].search(action['domain'])
        self.assertEqual(details.product_id,self.product)
        self.assertEqual(sum(details.mapped('estimated_clearance_revenue')),6400)
        alternative = self.env['product.pricelist'].create(dict(name='Alternative reporting list',company_id=self.company.id,
            currency_id=self.company.currency_id.id))
        alternative_filters = self.filters()
        alternative_filters['pricelist_id'] = alternative.id
        alternative_data = service.refresh_inventory(alternative_filters)
        self.assertEqual(alternative_data['campaign_count'],0)
        self.assertEqual(alternative_data['inventory']['aging_cost'],7300)
        extra_warehouse = self.env['stock.warehouse'].create(dict(name='Reporting second scope',code='T5W',company_id=self.company.id))
        self.quant(product=self.product,location=extra_warehouse.lot_stock_id,qty=5)
        warehouse_filters = self.filters()
        warehouse_filters['warehouse_id'] = extra_warehouse.id
        warehouse_data = service.refresh_inventory(warehouse_filters)
        self.assertEqual(warehouse_data['campaign_count'],0)
        self.assertEqual(warehouse_data['inventory']['aging_cost'],300)
        self.assertEqual(service.get_dashboard(self.filters())['inventory']['aging_cost'],7300)
        self.product.standard_price = 70
        q.quantity = 40
        refreshed = service.refresh_inventory(self.filters())['inventory']
        self.assertEqual(refreshed['aging_cost'], 5300)
        self.assertEqual(service.get_dashboard(self.filters())['estimates'], totals)
        self.assertEqual(c.report_total_inventory_cost, 7300)
        # A second campaign adds planning figures, never current inventory exposure.
        self.product.standard_price = 60
        self.campaign(product_ids=[Command.set(b.ids)])
        self.assertEqual(service.get_dashboard(self.filters())['inventory']['aging_cost'], 5300)
        evidence = dict(expected=expected, actual=totals, initial_aging_cost=inv['aging_cost'],
            refreshed_aging_cost=refreshed['aging_cost'], approved_cost=c.report_total_inventory_cost)
        (Path(__file__).resolve().parents[1]/'.test/phase5-financial.json').write_text(json.dumps(evidence, indent=2))

    def test_p5_filters_dates_scope_and_drilldowns(self):
        """P5-T03..08,37..39,44..47,50,60,65,66,75,77,78,84."""
        self.quant()
        c = self.submitted()
        self.assertEqual(self.service(self.planner).get_dashboard(self.filters())['queues']['pending']['count'], 0)
        manager = self.service(self.approver).with_context(allowed_company_ids=self.company.ids)
        self.assertEqual(manager.get_dashboard(self.filters())['queues']['pending']['count'], 1)
        self.assertEqual(manager.get_dashboard(self.filters())['queues']['my_tasks']['count'], 1)
        tasks = manager.drilldown(self.filters(),'my_tasks')
        self.assertEqual(self.env[tasks['res_model']].with_user(self.approver).search(tasks['domain']),c.with_user(self.approver))
        f = self.filters(state='draft')
        self.assertEqual(manager.get_dashboard(f)['campaign_count'], 0)
        f = self.filters(period_from=fields.Datetime.to_string(c.date_end))
        self.assertEqual(manager.get_dashboard(f)['campaign_count'], 1)  # inclusive overlap
        f['period_from'] = fields.Datetime.to_string(c.date_end+timedelta(seconds=1))
        self.assertEqual(manager.get_dashboard(f)['campaign_count'], 0)
        self.assertEqual(manager.get_dashboard(self.filters(category_id=self.root.id))['campaign_count'], 1)
        action = manager.drilldown(self.filters(), 'pending')
        self.assertEqual(self.env[action['res_model']].with_user(self.approver).search(action['domain']), c.with_user(self.approver))
        with self.assertRaises(ValidationError): manager.drilldown(self.filters(), 'res.users')
        with self.assertRaises(AccessError): c.action_approve()
        with self.assertRaises(AccessError): c.action_publish()
        for _ in range(2): manager.get_dashboard(self.filters())
        self.assertEqual(manager.get_dashboard(self.filters())['states'][1]['count'], 1)

    def test_p5_publication_exceptions_lifecycle_and_integrity(self):
        """P5-T40..43,45..47,51..59,61,62: existing protected business services."""
        self.quant()
        c = self.approved().with_user(self.approver)
        c.action_publish()
        service = self.service(self.approver).with_context(allowed_company_ids=self.company.ids)
        data = service.get_dashboard(self.filters())
        self.assertEqual({r['key']:r['count'] for r in data['states']}['scheduled'], 1)
        self.assertEqual(data['queues']['starting']['count'], 1)
        line = c.publication_ids.publication_line_ids
        self.product.standard_price = 70
        c.action_check_publication_integrity()
        data = service.get_dashboard(self.filters())
        self.assertEqual(data['margin_count'], 1)
        self.assertEqual(c.report_exception_count, 1)
        self.assertEqual(line.approved_unit_cost, 60)
        self.assertEqual(line.approved_fixed_price, 80)
        self.assertEqual(line.current_gross_margin, 12.5)
        self.assertEqual(line.report_margin_shortfall, 12.5)
        self.assertTrue(line.report_margin_violation)
        with patch.object(fields.Datetime,'now',return_value=c.date_end+timedelta(seconds=1)):
            self.assertEqual(service.get_dashboard(self.filters())['margin_count'],0)
            self.assertEqual(service.drilldown(self.filters(),'margin')['domain'],[('id','in',[])])
        self.assertEqual(service.get_dashboard(self.filters())['margin_count'],1)
        action = service.drilldown(self.filters(), 'margin')
        self.assertEqual(self.env[action['res_model']].search_count(action['domain']), 1)
        activities = self.env['mail.activity'].search_count([])
        for _ in range(2): service.get_dashboard(self.filters())
        self.assertEqual(self.env['mail.activity'].search_count([]), activities)
        with self.assertRaises(AccessError): c.publication_ids.exception_ids.write({'resolved_at': fields.Datetime.now()})
        with self.assertRaises(AccessError): c.audit_ids.write({'reason': 'forged'})
        # Raw SQL simulates outside-ORM native-rule damage, as Phase 4 does.
        rid = line.generated_pricelist_item_id.id
        self.env.cr.execute('UPDATE product_pricelist_item SET fixed_price=81 WHERE id=%s', [rid])
        self.env.invalidate_all()
        c.action_check_publication_integrity()
        self.assertGreater(service.get_dashboard(self.filters())['integrity_count'], 0)
        self.env.cr.execute('UPDATE product_pricelist_item SET fixed_price=80 WHERE id=%s', [rid])
        self.env.invalidate_all()
        self.product.standard_price = 60
        c.action_check_publication_integrity()
        self.assertEqual(service.get_dashboard(self.filters())['margin_count'], 0)
        self.assertEqual(c.report_exception_count, 0)
        c.action_cancel_published('Controlled reporting cancellation')
        data = service.get_dashboard(self.filters())
        self.assertEqual({r['key']:r['count'] for r in data['states']}['cancelled'], 1)
        self.assertEqual(data['queues']['starting']['count'], 0)

    def test_p5_snapshot_guards_native_export_and_company_isolation(self):
        """P5-T62,68..74,76..78,85: no unrestricted custom export endpoint."""
        self.quant()
        data = self.service().refresh_inventory(self.filters())
        snapshot = self.env['gt.markdown.inventory.snapshot'].browse(data['inventory']['id'])
        for records in (snapshot, snapshot.line_ids):
            with self.assertRaises(AccessError): records.with_user(self.planner).write({'id': records[:1].id})
            with self.assertRaises(AccessError): records.with_user(self.planner).unlink()
        viewer_lines = snapshot.line_ids.with_user(self.viewer)
        # Group removal is explicit: base.group_user may imply native export permission.
        self.viewer.write({'group_ids': [Command.unlink(self.env.ref('base.group_allow_export').id)]})
        with self.assertRaises(UserError): viewer_lines.export_data(['product_id', 'aging_cost_value'])
        self.viewer.write({'group_ids': [Command.link(self.env.ref('base.group_allow_export').id)]})
        exported = viewer_lines.export_data(['product_id', 'company_id', 'currency_id', 'uom_id', 'analysis_at', 'aging_cost_value'])
        self.assertEqual(len(exported['datas']), 1)
        self.assertIn(4800, exported['datas'][0])
        # Company B uses a different currency and company-dependent shared-product cost.
        eur = self.env.ref('base.EUR')
        self.other.currency_id = eur
        self.pricelist2.currency_id = eur
        self.product.with_company(self.other).standard_price = 45
        self.quant(qty=10, location=self.warehouse2.lot_stock_id)
        f = dict(company_id=self.other.id, warehouse_id=self.warehouse2.id,
                 pricelist_id=self.pricelist2.id, minimum_age_days=30)
        b = self.service().refresh_inventory(f)
        self.assertEqual(b['currency'], 'EUR')
        self.assertEqual(b['inventory']['aging_cost'], 450)
        a = self.service().get_dashboard(self.filters())
        self.assertEqual(a['inventory']['aging_cost'], 4800)
        restricted = self.service(self.viewer).with_context(allowed_company_ids=self.company.ids)
        with self.assertRaises(AccessError): restricted.get_dashboard(f)
        self.assertEqual(self.env['gt.markdown.inventory.line'].with_user(self.viewer).with_context(
            allowed_company_ids=self.company.ids).search_count([('company_id','=',self.other.id)]), 0)

    def test_reporting_representative_performance(self):
        """P5-T88: exact requested controlled workload; fixture time excluded."""
        from ..models.campaign import CampaignLine
        count = 5000
        products = self.env['product.product'].create([dict(name='P5 Bench %04d' % i,
            is_storable=True, categ_id=self.child.id, list_price=100, standard_price=60,
            taxes_id=[Command.clear()]) for i in range(count)])
        locations = self.env['stock.location'].create([dict(name='P5 Bench location %s'%i,
            usage='internal', location_id=self.warehouse.lot_stock_id.id, company_id=self.company.id) for i in range(4)])
        timestamp = fields.Datetime.now()
        self.env['stock.quant'].create([dict(product_id=p.id, location_id=loc.id, quantity=20,
            in_date=timestamp-timedelta(days=100)) for p in products for loc in locations])
        w = self.wizard(product_ids=[Command.set(products.ids)])
        values = w._build_results(timestamp)
        campaigns = self.env['gt.markdown.campaign'].with_user(self.planner).with_context(allowed_company_ids=self.company.ids).create([
            dict(name='P5 Bench campaign %03d'%i, company_id=self.company.id,
                warehouse_id=self.warehouse.id, pricelist_id=self.pricelist.id, **self.dates()) for i in range(500)])
        lm = self.env['gt.markdown.campaign.line'].with_context(allowed_company_ids=self.company.ids)
        lines = []
        for index, c in enumerate(campaigns):
            c._set(dict(scan_timestamp=timestamp))
            lines.extend(dict(lm._values(dict(v, scan_timestamp=timestamp)), campaign_id=c.id)
                         for v in values[index*10:(index+1)*10])
        super(CampaignLine, lm).create(lines)
        for c in campaigns[:5]:
            c.action_submit()
            c.with_user(self.approver).action_approve()
            c.with_user(self.approver).action_publish()
        for c in campaigns[5:10]:
            c.action_submit()
        for c in campaigns[10:15]:
            c.action_submit()
            c.with_user(self.approver).action_reject('Controlled benchmark rejection')
        self.env['product.product'].browse(campaigns[:5].line_ids.product_id.ids).standard_price = 70
        for c in campaigns[:5]:
            c.with_user(self.approver).action_check_publication_integrity()
        # A separate authorized company and currency are present, never consolidated.
        self.other.currency_id = self.env.ref('base.EUR')
        self.env.flush_all()
        service = self.service()
        timings = {}
        def measure(label, operation):
            queries = self.cr.sql_log_count
            started = time.perf_counter()
            result = operation()
            timings[label] = dict(seconds=round(time.perf_counter()-started, 4), queries=self.cr.sql_log_count-queries)
            return result
        measure('inventory_refresh', lambda: service.refresh_inventory(self.filters()))
        # Drop ORM caches for the first data response; database buffers remain warm.
        self.env.invalidate_all()
        result = measure('dashboard_initial', lambda: service.get_dashboard(self.filters()))
        self.assertEqual(result['campaign_count'], 500)
        self.assertEqual(result['margin_count'], 50)
        measure('dashboard_filtered', lambda: service.get_dashboard(self.filters(state='submitted')))
        measure('campaign_analytics', lambda: self.env['gt.markdown.campaign'].with_user(self.viewer).search_read(
            [('id','in',campaigns.ids)], ['reference','report_total_estimated_clearance_revenue','report_total_estimated_gross_profit'], limit=500))
        measure('exception_report', lambda: self.env['gt.markdown.publication.exception'].with_user(self.viewer).search_read(
            [('publication_id.campaign_id','in',campaigns.ids)], ['summary','report_severity','report_product_id','last_checked_at'], limit=100))
        receipt = dict(products=5000, quants=20000, campaigns=500, campaign_lines=5000,
            publications=5, publication_lines=50, margin_exceptions=50, companies=2,
            company_b_note='Separate currency/warehouse/pricelist in fixture; measured campaigns and quants are company A.',
            environment=dict(platform=platform.platform(), processor=platform.processor(), python=platform.python_version()),
            measurements=timings, basis='Warm database, initial dashboard has invalidated ORM cache; fixture creation excluded.')
        (Path(__file__).resolve().parents[1]/'.test/phase5-benchmark.json').write_text(json.dumps(receipt,indent=2))

    def test_p5_end_to_end_stock_change_calendar_native_pricing_and_expiry(self):
        """P5-T38..49,55,56,61,89..92; full business path through existing services."""
        from lxml import etree
        q = self.quant(days=190)
        w, line = self.scan()
        self.assertEqual(line.result_status, 'margin')
        line.proposed_discount_pct = 20
        w.action_select_eligible()
        c = self.env['gt.markdown.campaign'].with_user(self.planner).browse(w.action_create_campaign()['res_id'])
        c.write(self.dates())
        c.action_submit()
        self.planner.write({'group_ids': [Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_approver').id)]})
        with self.assertRaises(AccessError): c.action_approve()
        c.with_user(self.approver).action_approve()
        with self.assertRaises(UserError): c.write({'date_start': c.date_start+timedelta(days=1)})
        arch = self.env.ref('gt_stock_markdown_planner.offer_calendar').arch_db
        calendar = etree.fromstring(arch.encode())
        for attribute in ('create','edit','delete','quick_create'):
            self.assertEqual(calendar.get(attribute), '0')
        conflict = self.env['product.pricelist.item'].create(dict(pricelist_id=self.pricelist.id,
            applied_on='0_product_variant', product_id=self.product.id, compute_price='fixed', fixed_price=90))
        manager = c.with_user(self.approver)
        with self.assertRaises(ValidationError): manager.action_publish()
        self.assertFalse(c.publication_ids)
        conflict.unlink()
        manager.action_publish()
        original = c.report_total_inventory_cost
        service = self.service(self.approver)
        self.assertEqual(service.get_dashboard(self.filters())['queues']['starting']['count'], 1)
        self.assertEqual(self.pricelist._get_product_price(self.product,1,date=c.date_start-timedelta(seconds=1)),100)
        self.assertEqual(self.pricelist._get_product_price(self.product,1,date=c.date_start),80)
        q.quantity = 40
        inv = self.service().refresh_inventory(self.filters())['inventory']
        self.assertEqual(inv['aging_cost'], 2400)
        self.assertEqual(c.report_total_inventory_cost, original)

        with patch('odoo.fields.Datetime.now', return_value=c.date_start+timedelta(seconds=1)):
            before = service.get_dashboard(self.filters())
            self.assertEqual(before['mismatch_count'], 1)
            self.env['gt.markdown.campaign'].with_context(allowed_company_ids=self.company.ids)._cron_reconcile_publications()
            current = service.get_dashboard(self.filters())
            self.assertEqual({s['key']:s['count'] for s in current['states']}['active'], 1)
            self.assertEqual(current['queues']['expiring']['count'], 1)
        with patch('odoo.fields.Datetime.now', return_value=c.date_end+timedelta(seconds=1)):
            self.env['gt.markdown.campaign'].with_context(allowed_company_ids=self.company.ids)._cron_reconcile_publications()
            expired = service.get_dashboard(self.filters())
            self.assertEqual({s['key']:s['count'] for s in expired['states']}['expired'], 1)
            self.assertEqual(expired['queues']['expiring']['count'], 0)
        self.assertEqual(self.pricelist._get_product_price(self.product,1,date=c.date_end+timedelta(seconds=1)),100)
        self.assertEqual(c.report_total_inventory_cost, original)


    def test_p5_cross_company_campaign_and_exception_isolation(self):
        """P5-T03,69..74,77: shared variant, distinct currencies, costs and real publications."""
        self.quant()
        a = self.approved().with_user(self.approver)
        a.action_publish()
        self.other.currency_id = self.env.ref('base.EUR')
        self.pricelist2.currency_id = self.other.currency_id
        self.product.with_company(self.other).standard_price = 45
        self.approver.company_ids = [Command.set((self.company | self.other).ids)]
        self.env['gt.markdown.policy'].with_context(allowed_company_ids=self.other.ids).create(dict(
            name='B company policy',company_id=self.other.id,active=True,line_ids=[Command.create(dict(
                minimum_age_days=0,suggested_discount_pct=20,minimum_margin_pct=25))]))
        self.quant(location=self.warehouse2.lot_stock_id, qty=10)
        w, lines = self.scan(company_id=self.other.id,warehouse_id=self.warehouse2.id,pricelist_id=self.pricelist2.id)
        w.action_select_eligible()
        b = self.env['gt.markdown.campaign'].with_user(self.planner).with_context(
            allowed_company_ids=self.other.ids).browse(w.action_create_campaign()['res_id'])
        b.write(self.dates())
        b.action_submit()
        manager = b.with_user(self.approver)
        manager.action_approve()
        manager.action_publish()
        self.product.with_company(self.other).standard_price = 70
        manager.action_check_publication_integrity()
        f = dict(company_id=self.other.id,warehouse_id=self.warehouse2.id,pricelist_id=self.pricelist2.id,minimum_age_days=30)
        service = self.service(self.approver)
        da, db = service.get_dashboard(self.filters()), service.get_dashboard(f)
        self.assertEqual(da['campaign_count'],1)
        self.assertEqual(db['campaign_count'],1)
        self.assertEqual(da['margin_count'],0)
        self.assertEqual(db['margin_count'],1)
        self.assertEqual(da['estimates']['total_inventory_cost'],4800)
        self.assertEqual(db['estimates']['total_inventory_cost'],450)
        self.assertNotEqual(da['currency'],db['currency'])
        self.viewer.write({'group_ids':[Command.link(self.env.ref('base.group_allow_export').id)]})
        hidden = b.publication_ids.exception_ids.with_user(self.viewer).with_context(allowed_company_ids=self.company.ids)
        with self.assertRaises(AccessError): hidden.export_data(['summary'])
        with self.assertRaises(AccessError): self.service(self.viewer).get_dashboard(f)

    def test_p5_all_lifecycle_counts_and_equivalent_navigation(self):
        """P5-T37..50: every lifecycle count uses real protected transitions."""
        states = ['draft','submitted','approved','rejected','scheduled','active','expired','cancelled']
        campaigns = {}
        for state in states:
            product = self.env['product.product'].create(dict(name='Lifecycle '+state,is_storable=True,
                categ_id=self.child.id,list_price=100,standard_price=60,taxes_id=[Command.clear()]))
            self.quant(product=product,qty=10)
            c = self.campaign(product_ids=[Command.set(product.ids)])
            if state in ('scheduled','approved'):
                c.write(self.dates(days=6))
            if state=='expired':
                c.write(dict(date_start=fields.Datetime.now()+timedelta(days=1),date_end=fields.Datetime.now()+timedelta(days=2)))
            if state!='draft': c.action_submit()
            manager = c.with_user(self.approver)
            if state=='rejected': manager.action_reject('Review the clearance assortment')
            elif state not in ('draft','submitted'):
                manager.action_approve()
                if state!='approved': manager.action_publish()
                if state=='cancelled': manager.action_cancel_published('Controlled lifecycle reporting cancellation')
            campaigns[state] = c
        inventory = self.service().refresh_inventory(self.filters())['inventory']
        self.assertEqual(inventory['aging_cost'],4800)
        service = self.service(self.approver)
        with patch('odoo.fields.Datetime.now',return_value=fields.Datetime.now()+timedelta(days=3)):
            self.env['gt.markdown.campaign'].with_context(allowed_company_ids=self.company.ids)._cron_reconcile_publications()
            data = service.get_dashboard(self.filters())
            counts = {s['key']:s['count'] for s in data['states']}
            self.assertEqual(counts,dict.fromkeys(states,1))
            self.assertEqual(data['campaign_count'],8)
            self.assertEqual(data['queues']['starting']['count'],1)
            self.assertEqual(data['queues']['expiring']['count'],1)
            self.assertEqual(data['queues']['unpublished']['count'],1)
            self.assertTrue(data['inventory']['stale'])
            for state in states:
                action = service.drilldown(self.filters(),state)
                actual = self.env[action['res_model']].with_user(self.approver).search(action['domain'])
                self.assertEqual(actual.ids,campaigns[state].ids)
            for target in ('starting','expiring','unpublished','pending'):
                action = service.drilldown(self.filters(),target)
                self.assertEqual(self.env[action['res_model']].with_user(self.approver).search_count(action['domain']),data['queues'][target]['count'])
            action = service.drilldown(self.filters(category_id=self.root.id),'campaigns')
            self.assertEqual(action['res_model'],'gt.markdown.campaign.line')
            self.assertEqual(self.env[action['res_model']].search_count(action['domain']),8)
            action = service.drilldown(self.filters(),'aging_inventory')
            self.assertEqual(self.env[action['res_model']].search_count(action['domain']),8)
            (Path(__file__).resolve().parents[1]/'.test/phase5-lifecycle.json').write_text(json.dumps(dict(
                counts=counts,starting=data['queues']['starting']['count'],expiring=data['queues']['expiring']['count'],
                unpublished=data['queues']['unpublished']['count'],inventory_cost=inventory['aging_cost'],
                native_effective_mismatches=data['mismatch_count']),indent=2))

    def test_p5_incompatible_units_remain_separate(self):
        """P5-T24: two independent native UoM roots; costs can sum, quantities cannot."""
        self.quant()
        metre = self.env['uom.uom'].create({'name':'Reporting metres'})
        textile = self.env['product.product'].create(dict(name='Textile in metres',is_storable=True,
            uom_id=metre.id,list_price=20,standard_price=10,taxes_id=[Command.clear()]))
        self.quant(product=textile,qty=5)
        inventory = self.service().refresh_inventory(self.filters())['inventory']
        self.assertEqual(inventory['aging_cost'],4850)
        lines = self.env['gt.markdown.inventory.line'].search([('snapshot_id','=',inventory['id'])])
        self.assertEqual(len(lines.uom_id),2)
        self.assertFalse(any('qty' in key or 'quantity' in key for key in inventory))
        groups = self.env['gt.markdown.inventory.bucket'].with_user(self.viewer)._read_group(
            [('snapshot_id','=',inventory['id'])],['uom_id'],['__count'])
        self.assertEqual({uom.id:count for uom,count in groups},{self.product.uom_id.id:1,metre.id:1})
        (Path(__file__).resolve().parents[1]/'.test/phase5-uom.json').write_text(json.dumps(dict(
            available_quantities=[dict(product=l.product_id.id,quantity=l.total_warehouse_available_qty,uom=l.uom_id.name) for l in lines],
            monetary_cost=inventory['aging_cost'],quantity_grand_total_exposed=False),indent=2))

    def test_p5_company_currency_cannot_relabel_saved_analysis(self):
        """A live company-currency edit must never relabel an older inventory value."""
        self.quant()
        self.campaign()
        original = self.company.currency_id
        alternative = self.env.ref('base.EUR') if original!=self.env.ref('base.EUR') else self.env.ref('base.USD')
        with self.assertRaises(UserError): self.company.currency_id=alternative
        self.service().refresh_inventory(self.filters())
        with self.assertRaises(UserError): self.company.currency_id=alternative
        self.assertEqual(self.company.currency_id,original)
        # New companies without reporting evidence can still be configured normally.
        self.other.currency_id=alternative
        self.assertEqual(self.other.currency_id,alternative)

    def test_p5_current_inputs_require_revision_without_rewriting_estimates(self):
        q = self.quant()
        c = self.campaign()
        service = self.service()
        service.refresh_inventory(self.filters())
        self.assertEqual(service.get_dashboard(self.filters())['requires_revision_count'],0)
        activities = self.env['mail.activity'].search_count([])
        self.product.standard_price = 65
        data = service.get_dashboard(self.filters())
        self.assertEqual(data['requires_revision_ids'],c.ids)
        self.assertEqual(data['estimates']['total_estimated_clearance_revenue'],6400)
        self.assertEqual(data['estimates']['total_estimated_gross_profit'],1600)
        self.assertEqual(service.drilldown(self.filters(),'revision')['domain'],[('id','in',c.ids)])
        self.product.standard_price = 60
        self.assertEqual(service.get_dashboard(self.filters())['requires_revision_count'],0)
        q.quantity = 40
        service.refresh_inventory(self.filters())
        self.assertEqual(service.get_dashboard(self.filters())['requires_revision_count'],1)
        c.action_refresh_calculations()
        data = service.get_dashboard(self.filters())
        self.assertEqual(data['requires_revision_count'],0)
        self.assertEqual(data['estimates']['total_estimated_clearance_revenue'],3200)
        self.assertEqual(self.env['mail.activity'].search_count([]),activities)

    def test_p5_category_exception_scope_matches_navigation(self):
        b = self.env['product.product'].create(dict(name='Different category',is_storable=True,
            standard_price=25,list_price=50,taxes_id=[Command.clear()]))
        self.quant()
        self.quant(product=b,qty=100)
        c = self.campaign(product_ids=[Command.set((self.product|b).ids)])
        c.action_submit()
        c.with_user(self.approver).action_approve()
        c = c.with_user(self.approver)
        c.action_publish()
        b.standard_price=35
        c.action_check_publication_integrity()
        service = self.service()
        self.assertEqual(service.get_dashboard(self.filters())['margin_count'],1)
        filters = self.filters(category_id=self.root.id)
        self.assertEqual(service.get_dashboard(filters)['margin_count'],0)
        self.assertEqual(service.drilldown(filters,'margin')['domain'],[('id','in',[])])

    def test_p5_fractional_campaign_totals_reconcile_exactly(self):
        products = self.env['product.product'].create([dict(name='Small price %s'%i,is_storable=True,
            standard_price=0.03,list_price=0.10,taxes_id=[Command.clear()]) for i in range(30)])
        for product in products:
            self.quant(product=product,qty=1)
        c = self.campaign(product_ids=[Command.set(products.ids)])
        expected = dict(total_original_retail_value=3.0,total_inventory_cost=0.9,
            total_estimated_clearance_revenue=2.4,total_estimated_gross_profit=1.5,
            total_estimated_markdown_value=0.6)
        for approved in (False,True):
            if approved:
                c.action_submit()
                c.with_user(self.approver).action_approve()
            data = self.service().get_dashboard(self.filters())['estimates']
            for key,value in expected.items():
                self.assertEqual(c[key],value)
                self.assertEqual(c['report_'+key],value)
                self.assertEqual(data[key],value)
