import json
import logging
import platform
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from odoo import Command, fields, models
from odoo.tests import tagged
from odoo.exceptions import AccessError, ValidationError, UserError
from .common import MarkdownCase
from ..models.calculation import financial, age_days, bucket, BUCKETS

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestScan(MarkdownCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.planner = cls.env['res.users'].create({
            'name': 'Scan planner', 'login': 'scan_planner', 'company_id': cls.company.id,
            'company_ids': [Command.set((cls.company | cls.other).ids)],
            'group_ids': [Command.set([cls.env.ref('gt_stock_markdown_planner.group_markdown_planner').id])]})
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.company.id)], limit=1)
        cls.warehouse2 = cls.env['stock.warehouse'].create({'name': 'Other scan WH', 'code': 'S02', 'company_id': cls.other.id})
        cls.pricelist = cls.env['product.pricelist'].create({'name': 'Scan Catalog', 'company_id': cls.company.id, 'currency_id': cls.company.currency_id.id})
        cls.pricelist2 = cls.env['product.pricelist'].create({'name': 'Other Catalog', 'company_id': cls.other.id, 'currency_id': cls.other.currency_id.id})
        cls.product = cls.env['product.product'].create({'name': 'Clearance Jacket', 'is_storable': True,
            'categ_id': cls.child.id, 'list_price': 100, 'standard_price': 60, 'taxes_id': [Command.clear()]})
        cls.product.with_company(cls.other).standard_price = 45
        cls.env['gt.markdown.policy'].create({'name': 'Scan fallback', 'company_id': cls.company.id, 'active': True,
            'line_ids': [Command.create({'minimum_age_days': 0, 'suggested_discount_pct': 20, 'minimum_margin_pct': 25}),
                         Command.create({'minimum_age_days': 181, 'suggested_discount_pct': 30, 'minimum_margin_pct': 25})]})
        cls.env['gt.markdown.policy'].create({'name': 'Other fallback', 'company_id': cls.other.id, 'active': True,
            'line_ids': [Command.create({'minimum_age_days': 0, 'suggested_discount_pct': 10, 'minimum_margin_pct': 10})]})

    def wizard(self, **vals):
        values = {'company_id': self.company.id, 'warehouse_id': self.warehouse.id,
                  'pricelist_id': self.pricelist.id, 'product_ids': [Command.set(self.product.ids)]}
        values.update(vals)
        return self.env['gt.markdown.scan.wizard'].with_user(self.planner).with_context(
            allowed_company_ids=(self.company | self.other).ids).create(values)

    def quant(self, qty=80, days=100, location=None, product=None, **vals):
        # Direct quant construction represents already-received stock, without generating moves.
        # Special reservations/dates intentionally reproduce corrupted imported historical records.
        values = {'product_id': (product or self.product).id,
                  'location_id': (location or self.warehouse.lot_stock_id).id,
                  'quantity': qty, 'in_date': fields.Datetime.now() - timedelta(days=days)}
        values.update(vals)
        return self.env['stock.quant'].create(values)

    def scan(self, **vals):
        wizard = self.wizard(**vals)
        wizard.action_scan()
        return wizard, wizard.line_ids

    def test_financial_examples_and_boundaries(self):
        """P2-T38..56: all mandatory financial examples and invalid inputs."""
        currency = self.company.currency_id
        a, errors = financial(100, 60, 20, 25, 80, currency)
        self.assertFalse(errors)
        expected = dict(proposed_unit_price=80, minimum_allowed_price=80, original_gross_margin_pct=40,
            proposed_gross_margin_pct=25, inventory_cost_value=4800, original_stock_retail_value=8000,
            estimated_clearance_revenue=6400, estimated_gross_profit=1600, estimated_markdown_value=1600,
            estimated_margin_reduction=15, maximum_allowed_discount_pct=20)
        for field, value in expected.items():
            self.assertAlmostEqual(a[field], value)
        b, errors = financial(100, 60, 30, 25, 80, currency)
        self.assertIn('margin', errors)
        self.assertEqual(b['proposed_unit_price'], 70)
        self.assertAlmostEqual(b['proposed_gross_margin_pct'], 14.2857142857)
        for increment, floor, fail in ((0.01, 14.29, 14.28), (0.05, 14.30, 14.25)):
            currency.rounding = increment
            for proposed, passes in ((fail, False), (floor, True)):
                amounts, errors = financial(20, 10, (1 - proposed / 20) * 100, 30, 1, currency)
                self.assertAlmostEqual(amounts['minimum_allowed_price'], floor)
                self.assertEqual('margin' not in errors, passes)
        currency.rounding = .01
        e, errors = financial(100, 90, 20, 20, 1, currency)
        self.assertEqual(e['minimum_allowed_price'], 112.5)
        self.assertEqual(e['maximum_allowed_discount_pct'], 0)
        self.assertIn('baseline', errors)
        for key, position, invalid in [('cost', 1, [0, -1, float('nan'), float('inf')]),
                                       ('price', 0, [0, -1, float('nan')]),
                                       ('input', 2, [-1, 100, float('inf')]),
                                       ('input', 3, [-1, 100, float('nan')]),
                                       ('quantity', 4, [0, -1, float('inf')])]:
            for value in invalid:
                args = [100, 60, 20, 25, 80]
                args[position] = value
                self.assertIn(key, financial(*args, currency)[1])
        self.assertIn('no_markdown', financial(100, 60, 0, 25, 80, currency)[1])
        self.assertIn('price', financial(.01, .001, 1, 0, 1, currency)[1])
        _logger.info('P2 FINANCIAL A=%s B=%s E=%s; C=14.29; D=14.30', expected, b, e)

    def test_scope_and_reservations(self):
        """P2-T01..08,T16: nested scope, company ownership and net available stock."""
        nested = self.env['stock.location'].create({'name': 'Nested', 'location_id': self.warehouse.lot_stock_id.id, 'usage': 'internal', 'company_id': self.company.id})
        deeper = self.env['stock.location'].create({'name': 'Deeper', 'location_id': nested.id, 'usage': 'internal', 'company_id': self.company.id})
        self.quant(20, location=nested, reserved_quantity=5)
        self.quant(30, location=deeper)
        self.quant(10, reserved_quantity=10)
        owner = self.env['res.partner'].create({'name': 'Consignor'})
        self.quant(500, owner_id=owner.id)
        for usage in ('customer', 'supplier', 'inventory', 'production', 'transit'):
            location = self.env['stock.location'].create({'name': usage, 'usage': usage,
                'location_id': self.warehouse.view_location_id.id, 'company_id': self.company.id})
            self.quant(100, location=location)
        self.quant(700, location=self.warehouse2.lot_stock_id)
        wh = self.env['stock.warehouse'].create({'name': 'Same company different WH', 'code': 'S03', 'company_id': self.company.id})
        self.quant(200, location=wh.lot_stock_id)
        w, line = self.scan()
        self.assertEqual(len(line), 1)
        self.assertEqual(line.total_warehouse_available_qty, 45)
        self.assertEqual(line.eligible_aging_qty, 45)
        self.assertEqual(line.result_status, 'eligible')

    def test_fully_reserved_excluded(self):
        self.quant(80, reserved_quantity=80)
        self.assertFalse(self.scan()[1])

    def test_inventory_inconsistency(self):
        """P2-T09,T10: negative and invalid reservations remain visible and blocked."""
        good = self.quant(80)
        for vals in ({'quantity': -10, 'reserved_quantity': 0}, {'quantity': 10, 'reserved_quantity': 20}, {'quantity': 10, 'reserved_quantity': -1}):
            q = self.quant(**dict(qty=vals['quantity'], reserved_quantity=vals['reserved_quantity']))
            w, line = self.scan()
            self.assertEqual(line.result_status, 'inventory')
            self.assertEqual(line.total_warehouse_available_qty, good.quantity + q.quantity - q.reserved_quantity)
            with self.assertRaises(ValidationError):
                line.selected = True
            q.unlink()

    def test_filters_and_variants(self):
        """P2-T11..15: product/category/minimum filters and distinct variants."""
        self.quant()
        other = self.product.copy({'name': 'Other variant', 'categ_id': self.root.id})
        self.quant(25, product=other)
        service = self.env['product.product'].create({'name': 'Service', 'type': 'service'})
        not_saleable = self.product.copy({'name': 'Internal use', 'sale_ok': False})
        self.quant(500, product=not_saleable)
        w, lines = self.scan(product_ids=[Command.clear()])
        self.assertEqual(set(lines.product_id.ids), {self.product.id, other.id})
        self.assertEqual(len(lines), 2)
        w, lines = self.scan(category_ids=[Command.set(self.root.ids)], include_child_categories=True)
        self.assertEqual(lines.product_id, self.product)
        self.assertFalse(self.scan(category_ids=[Command.set(self.root.ids)], include_child_categories=False)[1])
        self.assertEqual(self.scan(minimum_available_qty=81)[1].result_status, 'quantity')
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.wizard(product_ids=[Command.set(service.ids)])

    def test_age_and_buckets(self):
        """P2-T17..26: UTC whole days, weighted age, bucket partition and unknown exclusion."""
        timestamp = datetime(2026, 1, 1, 12)
        self.assertEqual(age_days(timestamp - timedelta(days=30, seconds=86399), timestamp), 30)
        self.assertEqual(age_days(timestamp.replace(tzinfo=timezone.utc), timestamp), 0)
        for value in (False, 'invalid', timestamp + timedelta(seconds=1)):
            self.assertIsNone(age_days(value, timestamp))
        boundaries = [(0, '0_30'), (30, '0_30'), (31, '31_60'), (60, '31_60'), (61, '61_90'),
            (90, '61_90'), (91, '91_180'), (180, '91_180'), (181, '181_365'), (365, '181_365'), (366, '366_plus'), (None, 'unknown')]
        for age, expected in boundaries:
            self.assertEqual(bucket(age), expected)
        self.quant(20, days=100)
        self.quant(80, days=200)
        w, line = self.scan()
        self.assertEqual(line.weighted_average_age_days, 180)
        self.assertEqual(line.oldest_estimated_age_days, 200)
        self.assertEqual(line.suggested_discount_pct, 20)  # unrounded average below 181
        self.assertEqual(sum(line['bucket_' + b + '_qty'] for b in BUCKETS), 100)
        self.quant(7, days=-1)
        w.action_scan()
        self.assertEqual(w.line_ids.eligible_aging_qty, 100)
        self.assertEqual(w.line_ids.unknown_age_qty, 7)
        self.assertEqual(w.line_ids.result_status, 'unknown_age')
        # in_date is required in Odoo 20: helper covers missing legacy/import data without dropping constraints.
        self.assertIsNone(age_days(None, timestamp))

    def test_age_boundary_and_tracking(self):
        for tracking in ('lot', 'serial'):
            product = self.product.copy({'name': tracking, 'tracking': tracking})
            for index in range(2):
                lot = self.env['stock.lot'].create({'name': '%s-%s' % (tracking, index), 'product_id': product.id, 'company_id': self.company.id})
                self.quant(1, days=30, product=product, lot_id=lot.id)
            w, line = self.scan(product_ids=[Command.set(product.ids)])
            self.assertEqual(line.eligible_aging_qty, 2)
            self.assertEqual(len(line), 1)
            w.minimum_age_days = 31
            w.action_scan()
            self.assertEqual(w.line_ids.result_status, 'quantity')

    def test_policy_resolution_and_refresh(self):
        """P2-T27..32,T65: Phase 1 resolver and current rules on rescan."""
        self.quant()
        fallback = self.Policy.search([('company_id', '=', self.company.id), ('active', '=', True)])
        w, line = self.scan()
        self.assertEqual(line.policy_id, fallback)
        parent = self.policy(category_id=self.root.id)
        w.action_scan()
        self.assertEqual(w.line_ids.policy_id, parent)
        exact = self.policy(category_id=self.child.id)
        w.action_scan()
        self.assertEqual(w.line_ids.policy_id, exact)
        exact.line_ids.suggested_discount_pct = 15
        w.action_scan()
        self.assertEqual(w.line_ids.suggested_discount_pct, 15)
        self.assertEqual(exact._resolve_rule(180.99999), exact.line_ids)
        (fallback | parent | exact).active = False
        w.action_scan()
        self.assertEqual(w.line_ids.result_status, 'missing_policy')

    def test_pricing_restrictions(self):
        """P2-T35..37: no foreign currency, included taxes or existing pricing rules."""
        self.quant()
        foreign = self.env['res.currency'].with_context(active_test=False).search([('id', '!=', self.company.currency_id.id)], limit=1)
        self.pricelist.currency_id = foreign
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.wizard()
        self.pricelist.currency_id = self.company.currency_id
        rule = self.env['product.pricelist.item'].create({'pricelist_id': self.pricelist.id, 'compute_price': 'fixed', 'fixed_price': 100})
        self.assertEqual(self.scan()[1].result_status, 'pricing')
        rule.unlink()
        tax = self.env['account.tax'].create({'name': 'Included', 'amount': 10, 'company_id': self.company.id,
            'country_id': self.env.ref('base.us').id,
            'price_include_override': 'tax_included', 'tax_group_id': self.env['account.tax.group'].create({
                'name': 'Scan tax group', 'company_id': self.company.id, 'country_id': self.env.ref('base.us').id}).id})
        self.product.taxes_id = tax
        self.assertEqual(self.scan()[1].result_status, 'pricing')

    def test_variant_extra(self):
        attribute = self.env['product.attribute'].create({'name': 'Scan Size'})
        value = self.env['product.attribute.value'].create({'name': 'Large', 'attribute_id': attribute.id})
        small = self.env['product.attribute.value'].create({'name': 'Small', 'attribute_id': attribute.id})
        template = self.env['product.template'].create({'name': 'Extra', 'is_storable': True, 'list_price': 100, 'standard_price': 60,
            'taxes_id': [Command.clear()], 'attribute_line_ids': [Command.create({'attribute_id': attribute.id, 'value_ids': [Command.set((value | small).ids)]})]})
        template.attribute_line_ids.product_template_value_ids.filtered(lambda v: v.product_attribute_value_id == value).price_extra = 15
        for product in template.product_variant_ids:
            product.standard_price = 60
            self.quant(product=product)
        w, lines = self.scan(product_ids=[Command.set(template.product_variant_ids.ids)])
        self.assertEqual(len(lines), 2)
        self.assertEqual(sorted(lines.mapped('original_unit_price')), [100, 115])

    def test_multicompany_and_rpc(self):
        """P2-T05,T34,T71,T72,T76: stock, policy, costs and restricted context."""
        self.quant()
        self.quant(25, location=self.warehouse2.lot_stock_id)
        w, line = self.scan()
        self.assertEqual(line.estimated_unit_cost, 60)
        self.assertEqual(line.total_warehouse_available_qty, 80)
        wb, lb = self.scan(company_id=self.other.id, warehouse_id=self.warehouse2.id, pricelist_id=self.pricelist2.id)
        self.assertEqual(lb.estimated_unit_cost, 45)
        self.assertEqual(lb.total_warehouse_available_qty, 25)
        self.assertEqual(lb.policy_id.company_id, self.other)
        for vals in ({'warehouse_id': self.warehouse2.id}, {'pricelist_id': self.pricelist2.id}):
            with self.assertRaises((ValidationError, UserError)), self.cr.savepoint():
                w.write(vals)
        with self.assertRaises(AccessError):
            wb.with_context(allowed_company_ids=self.company.ids).action_scan()
        restricted = self.make_user('planner')
        with self.assertRaises(AccessError), self.cr.savepoint():
            wb.with_user(restricted).with_context(allowed_company_ids=self.other.ids).action_scan()

    def test_revision_selection_and_contract(self):
        """P2-T57..61: demo correction, immutable suggestion, validated extraction."""
        self.quant(days=190)
        w, line = self.scan()
        self.assertEqual(line.result_status, 'margin')
        self.assertEqual(line.suggested_discount_pct, 30)
        with self.assertRaises(ValidationError):
            line.selected = True
        line.proposed_discount_pct = 20
        self.assertEqual(line.suggested_discount_pct, 30)
        self.assertEqual(line.result_status, 'eligible')
        self.assertEqual(line.estimated_clearance_revenue, 6400)
        self.assertEqual(line.estimated_gross_profit, 1600)
        w.action_select_eligible()
        self.assertTrue(line.selected)
        self.assertIn('Selected estimates', w.summary)
        selected_summary = next(row for row in w.summary.splitlines() if row.startswith('Selected estimates'))
        for label, amount in (('cost', 4800), ('revenue', 6400), ('gross profit', 1600), ('markdown', 1600)):
            self.assertIn('%s %s' % (label, w.currency_id.format(amount)), selected_summary)
        proposal = w._validated_proposals()[0]
        self.assertEqual(proposal['proposed_unit_price'], 80)
        self.assertEqual(proposal['result_status'], 'eligible')
        self.assertTrue(proposal['requires_independent_revalidation'])
        line.proposed_discount_pct = 30
        self.assertFalse(line.selected)
        w.action_select_eligible()
        self.assertFalse(line.selected)
        line.proposed_discount_pct = 0
        self.assertEqual(line.result_status, 'no_markdown')
        line.proposed_discount_pct = 20
        w.action_select_eligible()
        w.action_clear_selection()
        self.assertFalse(line.selected)

    def test_rescan_atomic_and_stale(self):
        """P2-T62..66: replacement, current stock/cost, rollback on unexpected errors."""
        quant = self.quant()
        w, line = self.scan()
        w.action_select_eligible()
        quant.quantity = 40
        with self.assertRaises(ValidationError):
            w._validated_proposals()
        w.action_scan()
        self.assertEqual(len(w.line_ids), 1)
        self.assertEqual(w.line_ids.eligible_aging_qty, 40)
        self.assertFalse(w.line_ids.selected)
        self.product.standard_price = 65
        w.action_scan()
        self.assertEqual(w.line_ids.estimated_unit_cost, 65)
        old_ids = w.line_ids.ids
        model = type(self.env['gt.markdown.scan.line'])
        with patch.object(model, '_classification', side_effect=RuntimeError('Controlled technical failure')):
            with self.assertRaises(RuntimeError):
                w.action_scan()
        self.assertEqual(w.line_ids.ids, old_ids)
        def fail_after_unlink(*args, **kwargs):
            self.assertFalse(self.env['gt.markdown.scan.line'].browse(old_ids).exists())
            raise RuntimeError('Controlled result insertion failure')
        with patch.object(models.Model, 'create', side_effect=fail_after_unlink):
            with self.assertRaises(RuntimeError):
                w.action_scan()
        self.assertEqual(w.line_ids.ids, old_ids)

    def test_precision_unknown_and_default_context(self):
        """Extra regressions: native cost precision, unrounded weighted ages, no default/context bypass."""
        self.quant(1, days=100)
        self.product.standard_price = 60.004
        w = self.wizard()
        w = w.with_context(default_selected=True, no_variant_attributes_price_extra=99999,
                           default_source_exception_code=False, default_proposed_unit_price=99999)
        w.action_scan()
        line = w.line_ids
        self.assertEqual(line.estimated_unit_cost, 60.004)
        self.assertEqual(line.original_unit_price, 100)
        self.assertFalse(line.selected)
        self.assertEqual(line.minimum_allowed_price, 80.01)
        self.assertEqual(line.result_status, 'margin')
        line.proposed_discount_pct = 20
        self.assertEqual(line.result_status, 'margin')
        # Missing/invalid quant date is impossible via normal ORM (required in_date).
        # Simulate the date accessor's unavailable value without weakening the schema.
        with patch('odoo.addons.gt_stock_markdown_planner.models.scan.age_days', return_value=None):
            w.action_scan()
        self.assertEqual(w.line_ids.result_status, 'unknown_age')
        self.assertEqual(w.line_ids.unknown_age_qty, 1)
        self.assertEqual(w.line_ids.eligible_aging_qty, 0)
        clean = self.env['gt.markdown.scan.wizard'].with_user(self.planner).with_context(
            default_scan_status='done', default_line_ids=[Command.create({'product_id': self.product.id})],
            default_calculation_basis='fabricated').create({
                'company_id': self.company.id, 'warehouse_id': self.warehouse.id, 'pricelist_id': self.pricelist.id})
        self.assertEqual(clean.scan_status, 'draft')
        self.assertFalse(clean.line_ids)
        self.assertNotEqual(clean.calculation_basis, 'fabricated')

    def test_unrounded_weighted_policy_and_shared_location(self):
        self.quant(1, days=180)
        self.quant(999, days=181)
        w, line = self.scan()
        self.assertAlmostEqual(line.weighted_average_age_days, 180.999)
        self.assertEqual(line.suggested_discount_pct, 20)
        self.assertEqual(line.policy_threshold_days, 0)
        with self.assertRaises(UserError), self.cr.savepoint():
            self.env['stock.location'].create({'name': 'Invalid shared child', 'usage': 'internal',
                'company_id': False, 'location_id': self.warehouse.lot_stock_id.id})
        shared = self.env['stock.location'].create({'name': 'Shared internal', 'usage': 'internal',
            'company_id': False})
        self.quant(500, location=shared)
        # Native quant company is related to location: shared-location quants have no company.
        # The scanner conservatively omits these unassigned quants rather than attributing ownership.
        w.action_scan()
        self.assertEqual(w.line_ids.total_warehouse_available_qty, 1000)

    def test_security_and_fabrication(self):
        """P2-T67..70,T73..75: role, owner and direct ORM protections."""
        self.quant()
        w, line = self.scan()
        for role in ('viewer', 'approver'):
            user = self.make_user(role)
            with self.assertRaises(AccessError), self.cr.savepoint():
                w.with_user(user).action_scan()
            with self.assertRaises(AccessError), self.cr.savepoint():
                line.with_user(user).read(['estimated_unit_cost'])
        stranger = self.make_user('planner')
        for record in (w, line):
            with self.assertRaises(AccessError), self.cr.savepoint():
                record.with_user(stranger).read()
        for vals in ({'estimated_unit_cost': 1}, {'minimum_margin_pct': 0}, {'result_status': 'eligible'},
                     {'company_id': self.other.id}, {'wizard_id': w.id}, {'proposed_unit_price': 100}):
            with self.assertRaises(AccessError):
                line.with_context(skip_validation=True).write(vals)
        with self.assertRaises(AccessError):
            line.create({'wizard_id': w.id})
        for discount in (-1, 100, float('nan')):
            with self.assertRaises(ValidationError):
                line.write({'proposed_discount_pct': discount})
        line.proposed_discount_pct = 99
        with self.assertRaises(ValidationError):
            line.write({'selected': True})

    def test_no_business_side_effects_and_views(self):
        """P2-T77..82: read-only simulation including manual revision."""
        quant = self.quant()
        def snapshot():
            return (quant.quantity, quant.reserved_quantity, self.product.list_price, self.product.standard_price,
                    self.env['product.pricelist.item'].search_count([]), self.env['account.move'].search_count([]),
                    self.env['stock.move'].search_count([]))
        before = snapshot()
        w, line = self.scan()
        line.proposed_discount_pct = 15
        self.assertEqual(snapshot(), before)
        for model, xmlid, view_type in [('gt.markdown.scan.wizard', 'scan_form', 'form'),
                ('gt.markdown.scan.line', 'scan_line_list', 'list'), ('gt.markdown.scan.line', 'scan_line_form', 'form')]:
            view = self.env.ref('gt_stock_markdown_planner.' + xmlid)
            self.assertTrue(self.env[model].with_user(self.planner).get_view(view_id=view.id, view_type=view_type)['arch'])

    def test_performance_1000_products_5000_quants(self):
        """P2-T83: controlled real ORM scan, no invented timing."""
        products = self.env['product.product'].create([{'name': 'Benchmark %04d' % i, 'is_storable': True,
            'categ_id': self.child.id, 'list_price': 100, 'standard_price': 60, 'taxes_id': [Command.clear()]} for i in range(1000)])
        locations = self.env['stock.location'].create([{'name': 'Bench %d' % i, 'usage': 'internal',
            'location_id': self.warehouse.lot_stock_id.id, 'company_id': self.company.id} for i in range(5)])
        self.env['stock.quant'].create([{'product_id': p.id, 'location_id': loc.id, 'quantity': 10,
            'in_date': fields.Datetime.now() - timedelta(days=100)} for p in products for loc in locations])
        self.env.flush_all()
        w = self.wizard(product_ids=[Command.set(products.ids)])
        original_build = type(w)._build_results
        timings = {}
        def timed_build(record, timestamp):
            started = time.perf_counter()
            values = original_build(record, timestamp)
            timings['read_aggregate_price_calculate_seconds'] = round(time.perf_counter() - started, 4)
            return values
        queries = self.cr.sql_log_count
        with patch.object(type(w), '_build_results', timed_build):
            started = time.perf_counter()
            w.action_scan()
            duration = time.perf_counter() - started
        self.assertEqual(len(w.line_ids), 1000)
        self.assertEqual(len(w.line_ids.filtered(lambda l: l.result_status == 'eligible')), 1000)
        evidence = {'products': 1000, 'quants': 5000,
            'duration_seconds': round(duration, 4), 'result_count': len(w.line_ids),
            'queries': self.cr.sql_log_count - queries,
            'environment': 'Windows; Python 3.14; PostgreSQL 18; Odoo 20 Community; TransactionCase warm ORM',
            'platform': platform.platform(), 'processor': platform.processor(), **timings}
        evidence['remaining_orm_insert_and_workflow_seconds'] = round(duration - timings['read_aggregate_price_calculate_seconds'], 4)
        (Path(__file__).resolve().parents[1] / '.test/phase4-regression-phase2-benchmark.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
        _logger.info('P2 BENCHMARK %s', json.dumps(evidence))
