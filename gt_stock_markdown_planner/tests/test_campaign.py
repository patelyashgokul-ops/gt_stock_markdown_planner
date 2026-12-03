"""Phase 3 requirements are consolidated by business boundary, not test-count targets."""
import json
import logging
import time
import platform
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from psycopg2 import IntegrityError
from odoo import Command, fields, models
from odoo.tests import tagged
from odoo.exceptions import AccessError, UserError, ValidationError
from .common import MarkdownCase
from .test_scan import TestScan

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestCampaign(MarkdownCase):
    quant = TestScan.quant
    scan = TestScan.scan
    wizard = TestScan.wizard

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.planner = cls.make_user(cls, 'planner')
        cls.planner.company_ids = [Command.set((cls.company | cls.other).ids)]
        cls.approver = cls.make_user(cls, 'approver')
        cls.admin = cls.make_user(cls, 'admin')
        cls.viewer = cls.make_user(cls, 'viewer')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.company.id)], limit=1)
        cls.warehouse2 = cls.env['stock.warehouse'].create({'name': 'P3 Other', 'code': 'P3B', 'company_id': cls.other.id})
        cls.pricelist = cls.env['product.pricelist'].create({'name': 'P3 Catalog', 'company_id': cls.company.id, 'currency_id': cls.company.currency_id.id})
        cls.pricelist2 = cls.env['product.pricelist'].create({'name': 'P3 Other Catalog', 'company_id': cls.other.id, 'currency_id': cls.other.currency_id.id})
        cls.product = cls.env['product.product'].create({'name': 'Clearance Jacket', 'is_storable': True,
            'categ_id': cls.child.id, 'list_price': 100, 'standard_price': 60, 'taxes_id': [Command.clear()]})
        cls.policy_record = cls.env['gt.markdown.policy'].create({'name': 'P3 Policy', 'active': True, 'company_id': cls.company.id,
            'line_ids': [Command.create({'minimum_age_days': 0, 'suggested_discount_pct': 20, 'minimum_margin_pct': 25}),
                         Command.create({'minimum_age_days': 181, 'suggested_discount_pct': 30, 'minimum_margin_pct': 25})]})

    def campaign(self, dates=True, **scan_vals):
        w, lines = self.scan(**scan_vals)
        w.action_select_eligible()
        action = w.action_create_campaign()
        c = self.env['gt.markdown.campaign'].with_user(self.planner).browse(action['res_id'])
        if dates:
            c.write(self.dates())
        return c

    def dates(self, days=2):
        return {'date_start': fields.Datetime.now() + timedelta(days=days), 'date_end': fields.Datetime.now() + timedelta(days=days + 3)}

    def submitted(self):
        c = self.campaign()
        c.action_submit()
        return c

    def approved(self):
        c = self.submitted()
        c.with_user(self.approver).action_approve()
        return c

    def test_creation_valid_idempotent_and_atomic(self):
        """P3-T01,T06,T07,T08,T12: authoritative scan, durable token and unique variant."""
        self.quant()
        w, lines = self.scan()
        w.action_select_eligible()
        first = w.action_create_campaign()
        second = w.action_create_campaign()
        self.assertEqual(first['res_id'], second['res_id'])
        c = self.env['gt.markdown.campaign'].browse(first['res_id'])
        self.assertEqual(c.state, 'draft')
        self.assertTrue(c.reference.startswith('MD/%s/' % fields.Date.today().year))
        self.assertEqual(c.creator_id, self.planner)
        self.assertEqual(c.responsible_user_id, self.planner)
        self.assertEqual(c.line_ids.eligible_aging_qty, 80)
        self.assertEqual(c.line_ids.estimated_unit_cost, 60)
        with self.assertRaises(AccessError):
            c.line_ids.with_user(self.planner).create({'campaign_id': c.id, 'product_id': self.product.id, 'eligible_aging_qty': 999})
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            # Exercise the DB constraint separately from the stricter public create guard.
            from ..models.campaign import CampaignLine
            super(CampaignLine, c.line_ids).create(dict(c.line_ids.copy_data()[0], campaign_id=c.id))

    def test_selection_authorization_stale_and_empty(self):
        """P3-T02..05: never omit invalid selected products."""
        q = self.quant()
        w, line = self.scan()
        with self.assertRaises(ValidationError):
            w.action_create_campaign()
        line.proposed_discount_pct = 30
        with self.assertRaises(ValidationError):
            line.selected = True
        line.proposed_discount_pct = 20
        line.selected = True
        with self.assertRaises(AccessError):
            w.with_user(self.admin).action_create_campaign()
        q.quantity = 70
        with self.assertRaises(ValidationError) as changed:
            w.action_create_campaign()
        self.assertIn(self.product.name, str(changed.exception))
        self.assertFalse(self.env['gt.markdown.campaign'].search([('creator_id', '=', self.planner.id)]))

    def test_same_second_rescan_uses_current_basis_in_origin(self):
        """Second-resolution timestamps cannot alias two materially different scans."""
        self.quant()
        timestamp = fields.Datetime.now()
        with patch('odoo.fields.Datetime.now', return_value=timestamp):
            w, lines = self.scan()
            w.action_select_eligible()
            first = w.action_create_campaign()['res_id']
            self.product.standard_price = 58
            w.action_scan()
            w.action_select_eligible()
            second = w.action_create_campaign()['res_id']
            self.assertNotEqual(first, second)
            self.assertEqual(w.action_create_campaign()['res_id'], second)
            c = self.env['gt.markdown.campaign'].with_user(self.planner).browse(second)
            self.assertEqual(c.line_ids.estimated_unit_cost, 58)

    def test_scope_foreign_currency_and_client_defaults(self):
        """P3-T10,T11,T12,T91..94: create and default context are equally guarded."""
        base = dict(name='Manual Draft', company_id=self.company.id, warehouse_id=self.warehouse.id, pricelist_id=self.pricelist.id)
        Campaign = self.env['gt.markdown.campaign'].with_user(self.planner)
        for key, value in [('state', 'approved'), ('creator_id', self.approver.id), ('approved_by_id', self.approver.id),
                           ('total_inventory_cost', 1), ('line_ids', [Command.create({'product_id': self.product.id})])]:
            with self.subTest(key=key), self.assertRaises(AccessError), self.cr.savepoint():
                Campaign.create(dict(base, **{key: value}))
        c = Campaign.with_context(default_state='approved', default_creator_id=self.approver.id,
            default_line_ids=[Command.create({'product_id': self.product.id})]).create(base)
        self.assertEqual(c.state, 'draft')
        self.assertEqual(c.creator_id, self.planner)
        self.assertFalse(c.line_ids)
        with self.assertRaises((ValidationError, UserError)), self.cr.savepoint():
            Campaign.create(dict(base, warehouse_id=self.warehouse2.id))
        foreign = self.env['res.currency'].with_context(active_test=False).search([('id', '!=', self.company.currency_id.id)], limit=1)
        self.pricelist.currency_id = foreign
        with self.assertRaises(ValidationError), self.cr.savepoint():
            Campaign.create(base)

    def test_two_product_financial_example(self):
        """P3-T13..18,T24: extended amounts and revenue-weighted campaign margins."""
        shoes = self.product.copy({'name': 'Clearance Shoes', 'list_price': 50, 'standard_price': 25})
        category = self.env['product.category'].create({'name': 'Shoes'})
        shoes.categ_id = category
        self.policy(category_id=category.id, line_ids=[Command.create(self.rule_values(discount=20, margin=30))])
        self.quant()
        self.quant(100, product=shoes)
        c = self.campaign(product_ids=[Command.set((self.product | shoes).ids)])
        a, b = c.line_ids.filtered(lambda l: l.product_id == self.product), c.line_ids.filtered(lambda l: l.product_id == shoes)
        for line, expected in ((a, [80, 4800, 8000, 6400, 1600, 1600, 25]), (b, [40, 2500, 5000, 4000, 1500, 1000, 37.5])):
            self.assertEqual([line[f] for f in ('proposed_unit_price', 'inventory_cost_value', 'original_stock_retail_value',
                'estimated_clearance_revenue', 'estimated_gross_profit', 'estimated_markdown_value', 'proposed_gross_margin_pct')], expected)
        expected = dict(total_product_count=2, total_inventory_cost=7300, total_original_retail_value=13000,
            total_estimated_clearance_revenue=10400, total_estimated_gross_profit=3100, total_estimated_markdown_value=2600,
            estimated_gross_profit_reduction=2600, original_weighted_gross_margin_pct=5700 / 13000 * 100,
            proposed_weighted_gross_margin_pct=3100 / 10400 * 100)
        for k, value in expected.items():
            self.assertAlmostEqual(c[k], value)
        self.assertNotAlmostEqual(c.proposed_weighted_gross_margin_pct, (25 + 37.5) / 2)
        actual = {k: c[k] for k in expected}
        (Path(__file__).resolve().parents[1] / '.test/phase4-regression-phase3-financial.json').write_text(json.dumps({'expected': expected, 'actual': actual}, indent=2))
        b.proposed_discount_pct = 50
        self.assertEqual(c.blocked_product_count, 1)
        self.assertEqual(c.total_estimated_clearance_revenue, 6400)
        self.assertEqual(c.blocked_retail_exposure, 5000)

    def test_manual_discount_recalculation_and_floor(self):
        """P3-T19..23,T27,T38: suggestion is preserved; approval never overrides margin."""
        self.quant()
        c = self.campaign()
        line = c.line_ids
        c.write({'line_ids': [Command.update(line.id, {'proposed_discount_pct': 10})]})
        self.assertEqual(line.proposed_unit_price, 90)
        line.proposed_discount_pct = 10
        self.assertEqual(line.suggested_discount_pct, 20)
        self.assertEqual(line.suggested_discount_snapshot, 20)
        self.assertEqual(line.proposed_unit_price, 90)
        self.assertEqual(c.total_estimated_clearance_revenue, 7200)
        self.assertTrue(line.manual_discount)
        line.proposed_discount_pct = 30
        self.assertEqual(line.validation_status, 'margin')
        self.assertEqual(c.total_estimated_clearance_revenue, 0)
        with self.assertRaises(ValidationError):
            c.action_submit()
        self.product.standard_price = 0
        c.action_refresh_calculations()
        self.assertEqual(line.validation_status, 'cost')
        self.product.standard_price = 60.004
        line.proposed_discount_pct = 20
        c.action_refresh_calculations()
        self.assertEqual(line.minimum_allowed_price, 80.01)
        self.assertEqual(line.validation_status, 'margin')

    def test_submission_dates_and_empty(self):
        """P3-T25..30: dates required at transition, UTC future start, nonempty products."""
        self.quant()
        c = self.campaign(dates=False)
        for values in ({}, dict(date_start=fields.Datetime.now() - timedelta(days=1), date_end=fields.Datetime.now() + timedelta(days=1)),
                       dict(date_start=fields.Datetime.now() + timedelta(days=3), date_end=fields.Datetime.now() + timedelta(days=2))):
            c.write(values)
            with self.assertRaises(ValidationError):
                c.action_submit()
        c.write(self.dates())
        c.action_submit()
        self.assertEqual(c.state, 'submitted')
        self.assertEqual(c.submission_revision, 1)
        self.assertTrue(c.submission_snapshot_id)
        manual = self.env['gt.markdown.campaign'].with_user(self.planner).create(dict(name='Empty', company_id=self.company.id,
            warehouse_id=self.warehouse.id, pricelist_id=self.pricelist.id, **self.dates()))
        with self.assertRaises(ValidationError):
            manual.action_submit()

    def test_independent_approval_and_queue(self):
        """P3-T31..37,T40,T67: exact revision and independent current roles."""
        self.quant()
        c = self.campaign()
        with self.assertRaises(UserError):
            c.with_user(self.approver).action_approve()
        c.action_submit()
        for user in (self.planner, self.admin):
            if user == self.admin:
                # Creator gains administrator role after submission: no bypass.
                self.planner.group_ids = [Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_admin').id)]
                user = self.planner
            with self.assertRaises(AccessError):
                c.with_user(user).action_approve()
        queue = self.env['gt.markdown.campaign'].with_user(self.approver).search([('can_review', '=', True)])
        self.assertIn(c.id, queue.ids)
        c.with_user(self.approver).action_approve()
        self.assertEqual(c.state, 'approved')
        self.assertEqual(c.approved_by_id, self.approver)
        self.assertEqual(c.approval_snapshot_id, c.submission_snapshot_id)
        with self.assertRaises(UserError):
            c.with_user(self.approver).action_approve()

    def test_creator_submitter_responsible_independence(self):
        """P3-T33..36: each immutable identity independently prohibits approval."""
        self.quant()
        self.planner.group_ids = [Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_admin').id)]
        # Admin creator assigns another responsible planner; creator remains disqualified.
        c = self.campaign()
        c.write({'planner_id': self.admin.id})
        c.with_user(self.admin).action_submit()
        for u in (self.planner, self.admin):
            with self.assertRaises(AccessError):
                c.with_user(u).action_approve()
        # Admin submits on behalf of a separate planner; submitter remains disqualified.
        c.with_user(self.approver).action_reset_to_draft('Independent identities test')
        c.with_user(self.admin).write({'planner_id': self.planner.id})
        c.with_user(self.admin).action_submit()
        with self.assertRaises(AccessError):
            c.with_user(self.admin).action_approve()
        c.with_user(self.approver).action_reset_to_draft('Test distinct responsible identity')
        w = self.env['gt.markdown.scan.wizard'].with_user(self.admin).create(dict(company_id=self.company.id,
            warehouse_id=self.warehouse.id, pricelist_id=self.pricelist.id, product_ids=[Command.set(self.product.ids)]))
        w.action_scan()
        w.action_select_eligible()
        independent_roles = self.env['gt.markdown.campaign'].with_user(self.admin).browse(w.action_create_campaign()['res_id'])
        independent_roles.write(dict(self.dates(), planner_id=self.planner.id))
        independent_roles.action_submit()
        self.assertNotEqual(independent_roles.creator_id, self.planner)
        self.assertNotEqual(independent_roles.submitted_by_id, self.planner)
        with self.assertRaises(AccessError):
            independent_roles.with_user(self.planner).action_approve()

    def test_material_changes_block_approval(self):
        """P3-T41..47: changed authoritative inputs never mutate submitted evidence."""
        q = self.quant()
        c = self.submitted()
        revision = c.submission_snapshot_id
        before = json.dumps(revision.payload, sort_keys=True)
        changes = [(self.product, 'standard_price', 61), (self.product, 'list_price', 101),
                   (q, 'quantity', 79), (self.policy_record.line_ids[:1], 'minimum_margin_pct', 26),
                   (self.product, 'active', False), (self.pricelist, 'active', False)]
        for record, key, value in changes:
            with self.subTest(key=key):
                old = record[key]
                record.write({key: value})
                with self.assertRaises((ValidationError, UserError)):
                    c.with_user(self.approver).action_approve()
                self.assertEqual(c.state, 'submitted')
                self.assertEqual(json.dumps(revision.payload, sort_keys=True), before)
                record.write({key: old})
        with patch('odoo.fields.Datetime.now', return_value=c.date_start + timedelta(seconds=1)):
            with self.assertRaises(ValidationError):
                c.with_user(self.approver).action_approve()

    def test_refresh_preserves_discount_and_blocked_values(self):
        """P3-T48..52: timestamp-only changes allowed, explicit reset uses suggestions."""
        q = self.quant()
        c = self.campaign()
        l = c.line_ids
        l.proposed_discount_pct = 10
        q.write({'quantity': q.quantity})
        c.action_submit()
        c.with_user(self.approver).action_approve()
        c.with_user(self.approver).action_withdraw_approval('Recalculate with new costs')
        self.product.standard_price = 65
        c.action_refresh_calculations()
        self.assertEqual(l.estimated_unit_cost, 65)
        self.assertEqual(l.proposed_discount_pct, 10)
        self.assertEqual(l.validation_status, 'eligible')
        c.action_reset_suggestions()
        self.assertEqual(l.proposed_discount_pct, 20)
        self.assertEqual(l.validation_status, 'margin')
        self.assertEqual(c.total_estimated_clearance_revenue, 0)
        with self.assertRaises(ValidationError):
            c.action_submit()

    def test_rejection_revision_history_and_resubmission(self):
        """P3-T53..58,T86: rejection evidence survives correction and next revision."""
        self.quant()
        c = self.submitted()
        r = c.submission_snapshot_id
        with self.assertRaises(ValidationError):
            c.with_user(self.approver).action_reject('  ')
        c.with_user(self.approver).action_reject('Review offer period')
        self.assertEqual(c.state, 'rejected')
        self.assertEqual(c.rejected_by_id, self.approver)
        self.assertEqual(c.submission_snapshot_id, r)
        self.assertEqual(c.workflow_activity_ids.user_id, self.planner)
        with self.assertRaises(ValidationError):
            c.action_reset_to_draft('')
        c.action_reset_to_draft('Revised business rationale')
        self.assertEqual(c.rejection_reason, 'Review offer period')
        c.action_submit()
        self.assertEqual(c.submission_revision, 2)
        self.assertNotEqual(c.submission_snapshot_id, r)
        self.assertEqual(len(c.revision_ids), 2)
        self.assertEqual(r.number, 1)
        self.assertTrue(c.audit_ids.filtered(lambda a: a.event_type == 'rejected' and a.revision_id == r))

    def test_approval_freeze_withdrawal_and_publication(self):
        """P3-T59..62,T104,T111: withdrawal revokes pointer and retains approval event."""
        self.quant()
        c = self.approved()
        old = c.approval_snapshot_id
        for vals in ({'name': 'Forged'}, {'date_start': fields.Datetime.now()}, {'line_ids': [Command.clear()]}):
            with self.assertRaises((AccessError, UserError)):
                c.write(vals)
        with self.assertRaises(UserError):
            c.line_ids.write({'proposed_discount_pct': 10})
        self.assertEqual(c.with_user(self.approver)._publication_candidate()['revision_id'], old.id)
        with self.assertRaises(ValidationError):
            c.with_user(self.approver).action_withdraw_approval('')
        with self.assertRaises(AccessError):
            c.action_withdraw_approval('Planner cannot withdraw')
        c.with_user(self.approver).action_withdraw_approval('Cost basis to be reviewed')
        self.assertFalse(c.approval_snapshot_id)
        self.assertTrue(c.audit_ids.filtered(lambda a: a.event_type == 'approved' and a.revision_id == old))
        with self.assertRaises(ValidationError):
            c.with_user(self.approver)._publication_candidate()
        with self.assertRaises(UserError):
            c.copy()

    def test_cancellation_permissions_reasons_archival(self):
        """P3-T63..65,T78: controlled terminal lifecycle, no destructive deletion."""
        self.quant()
        c = self.campaign()
        with self.assertRaises(ValidationError):
            c.action_cancel('')
        with self.assertRaises(AccessError):
            c.with_user(self.viewer).action_cancel('Unauthorized')
        with self.assertRaises(UserError):
            c.active = False
        with self.assertRaises(UserError):
            c.write({'active': False, 'name': 'Combined archive bypass'})
        c.action_submit()
        with self.assertRaises(AccessError):
            c.action_cancel('Withdraw first')
        c.action_withdraw_submission('Change strategy')
        c.action_cancel('No longer required')
        self.assertEqual(c.state, 'cancelled')
        self.assertEqual(c.cancelled_by_id, self.planner)
        c.active = False
        with self.assertRaises(UserError):
            c.unlink()

    def test_snapshots_and_audit_are_immutable(self):
        """P3-T66..76: all historical business values retained in typed canonical JSON."""
        self.quant()
        c = self.approved()
        r = c.approval_snapshot_id
        required = {'date_start', 'date_end', 'creator_id', 'planner_id', 'submitted_by_id', 'totals', 'currency_rounding', 'lines'}
        self.assertTrue(required <= set(r.payload))
        line = r.payload['lines'][0]
        self.assertEqual(line['estimated_unit_cost'], 60)
        self.assertEqual(line['product_name_snapshot'], self.product.display_name)
        original = json.dumps(r.payload, sort_keys=True)
        self.product.write({'standard_price': 62, 'name': 'Renamed Product'})
        self.policy_record.line_ids[:1].suggested_discount_pct = 15
        self.assertEqual(json.dumps(r.payload, sort_keys=True), original)
        self.assertEqual(c.line_ids.estimated_unit_cost, 60)
        self.assertEqual(c.line_ids.product_name_snapshot, line['product_name_snapshot'])
        self.assertNotEqual(c.line_ids.product_name_snapshot, self.product.display_name)
        for rec in (r, r.line_ids, c.audit_ids):
            with self.assertRaises(AccessError):
                rec.with_user(self.admin).write({'company_id': self.other.id})
            with self.assertRaises(AccessError):
                rec.with_user(self.admin).unlink()
            with self.assertRaises(AccessError):
                rec.with_user(self.admin).create({})
        self.assertTrue(c.audit_ids.filtered(lambda a: a.event_type == 'approved'))
        self.assertEqual(c.audit_ids[-1].user_id, self.approver)
        with self.assertRaises(ValidationError):
            c.with_user(self.approver)._publication_candidate()

    def test_transaction_failure_rolls_back_all_evidence(self):
        """P3-T77,T102,T103: fail after snapshot/state writes, prove action savepoint."""
        self.quant()
        c = self.campaign()
        initial = c.audit_ids.ids
        with patch.object(type(c), '_activity', side_effect=RuntimeError('Controlled scheduling failure')):
            with self.assertRaises(RuntimeError):
                c.action_submit()
        self.assertEqual(c.state, 'draft')
        self.assertEqual(c.audit_ids.ids, initial)
        self.assertFalse(c.revision_ids)
        self.assertFalse(c.submission_snapshot_id)
        c.action_submit()
        with patch.object(type(c), '_audit', side_effect=RuntimeError('Controlled audit failure')):
            with self.assertRaises(RuntimeError):
                c.with_user(self.approver).action_approve()
        self.assertEqual(c.state, 'submitted')
        self.assertFalse(c.approval_snapshot_id)
        self.assertEqual(len(c.workflow_activity_ids), 1)

    def test_conflict_periods_and_pricelist_scope(self):
        """P3-T79..81: same product inclusive overlap, containment and distinct pricelists."""
        self.quant()
        first = self.submitted()
        second = self.campaign()
        with self.assertRaises(ValidationError):
            second.action_submit()
        second.write(dict(date_start=first.date_start + timedelta(hours=1), date_end=first.date_end - timedelta(hours=1)))
        with self.assertRaises(ValidationError):
            second.action_submit()
        second.write(dict(date_start=first.date_end, date_end=first.date_end + timedelta(days=1)))
        with self.assertRaises(ValidationError):
            second.action_submit()
        second.write(self.dates(days=10))
        second.action_submit()
        third = self.campaign(pricelist_id=self.env['product.pricelist'].create({'name': 'Independent Price',
            'company_id': self.company.id, 'currency_id': self.company.currency_id.id}).id)
        third.action_submit()
        self.assertEqual(third.state, 'submitted')

    def test_activity_ownership_and_retry(self):
        """P3-T83..88: close exact owned activities, retain unrelated tasks."""
        self.quant()
        c = self.submitted()
        activity = c.workflow_activity_ids
        self.assertEqual(len(activity), 1)
        self.assertTrue(c._independent(activity.user_id))
        with self.assertRaises(UserError):
            c.action_submit()
        self.assertEqual(c.workflow_activity_ids, activity)
        unrelated = c.sudo().with_context({}).activity_schedule('mail.mail_activity_data_todo', user_id=self.approver.id, summary='Unrelated follow-up')
        c.with_user(self.approver).action_approve()
        self.assertFalse(activity.active)
        self.assertTrue(activity.date_done)
        self.assertTrue(unrelated.exists())
        c.with_user(self.approver).action_cancel('Campaign no longer needed')
        self.assertFalse(c.workflow_activity_ids)
        self.assertTrue(unrelated.exists())

    def test_no_reviewer_and_context_cannot_skip_activity(self):
        """Additional edge: client mail automation context cannot suppress required review."""
        self.quant()
        c = self.campaign()
        with patch.object(type(c), '_reviewer', return_value=self.env['res.users']):
            with self.assertRaises(ValidationError):
                c.action_submit()
        self.assertEqual(c.state, 'draft')
        c.with_context(mail_activity_automation_skip=True).action_submit()
        self.assertEqual(len(c.workflow_activity_ids), 1)

    def test_security_direct_writes_and_one2many(self):
        """P3-T89..94: field guards supplement ACLs and protect one2many commands."""
        self.quant()
        c = self.campaign()
        with self.assertRaises(AccessError):
            self.env['gt.markdown.campaign'].with_user(self.viewer).create(dict(name='Forbidden'))
        with self.assertRaises(AccessError):
            c.with_user(self.viewer).write({'name': 'Forbidden'})
        for vals in ({'state': 'approved'}, {'approved_by_id': self.approver.id}, {'approval_date': fields.Datetime.now()},
                     {'submission_revision': 100}, {'approval_snapshot_id': 1}, {'currency_id': 1},
                     {'line_ids': [Command.update(c.line_ids.id, {'estimated_unit_cost': 1})]}):
            with self.assertRaises(AccessError):
                c.with_context(force_approve=True).write(vals)
        for vals in ({'estimated_unit_cost': 1}, {'eligible_aging_qty': 1000}, {'minimum_margin_pct': 0}, {'campaign_id': c.id}):
            with self.assertRaises(AccessError):
                c.line_ids.write(vals)

    def test_multicompany_records_and_allowed_context(self):
        """P3-T82,T95..98: read/read_group/public actions and forged company context."""
        self.quant()
        c = self.approved()
        isolated = self.env['res.users'].create({'name': 'Isolated P3 approver', 'login': 'p3_isolated',
            'company_id': self.other.id, 'company_ids': [Command.set(self.other.ids)],
            'group_ids': [Command.set(self.approver.group_ids.ids)]})
        for rec in (c, c.line_ids, c.revision_ids, c.revision_ids.line_ids, c.audit_ids):
            model = self.env[rec._name].with_user(isolated).with_context(allowed_company_ids=self.other.ids)
            self.assertFalse(model.search([('id', 'in', rec.ids)]))
            with self.assertRaises(AccessError):
                rec.with_user(isolated).with_context(allowed_company_ids=self.other.ids).read()
            self.assertFalse(model._read_group([('id', 'in', rec.ids)], ['company_id']))
        with self.assertRaises(AccessError):
            c.with_user(isolated).with_context(allowed_company_ids=self.company.ids).action_approve()
        attachment = self.env['ir.attachment'].create({'name': 'P3 financial evidence', 'type': 'binary',
            'raw': b'Private proposal', 'res_model': c._name, 'res_id': c.id})
        for record in (attachment, c.message_ids):
            with self.assertRaises(AccessError):
                record.with_user(isolated).with_context(allowed_company_ids=self.other.ids).read()
        # Legitimate company-B operation remains independent of A's overlapping campaign.
        isolated.group_ids = [Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_planner').id)]
        self.quant(location=self.warehouse2.lot_stock_id)
        self.product.with_company(self.other).standard_price = 45
        self.policy(company_id=self.other.id, line_ids=[Command.create(self.rule_values(discount=10, margin=10))])
        w = self.env['gt.markdown.scan.wizard'].with_user(isolated).with_context(allowed_company_ids=self.other.ids).create({
            'company_id': self.other.id, 'warehouse_id': self.warehouse2.id, 'pricelist_id': self.pricelist2.id,
            'product_ids': [Command.set(self.product.ids)]})
        w.action_scan()
        w.action_select_eligible()
        b = self.env['gt.markdown.campaign'].with_user(isolated).with_context(allowed_company_ids=self.other.ids).browse(w.action_create_campaign()['res_id'])
        b.write(self.dates())
        self.assertEqual(b.line_ids.estimated_unit_cost, 45)
        # Give the independent manager B access; planner itself is still disqualified.
        self.approver.company_ids = [Command.link(self.other.id)]
        b.action_submit()
        self.assertEqual(b.state, 'submitted')

    def test_add_remove_products_and_variants(self):
        """P3-T09 plus manual creation: controlled add, remove, scope rebuild."""
        self.quant()
        c = self.campaign()
        action = c.action_add_aging_products()
        w = self.env['gt.markdown.scan.wizard'].with_user(self.planner).browse(action['res_id'])
        w.action_scan()
        w.action_select_eligible()
        with self.assertRaises(ValidationError):
            w.action_create_campaign()
        c.line_ids.unlink()
        self.assertFalse(c.line_ids)
        w.action_create_campaign()
        self.assertEqual(len(c.line_ids), 1)
        with self.assertRaises(UserError):
            c.pricelist_id = self.pricelist

    def test_views_and_menu_load(self):
        """P3-T112: server architecture validation for planner and approver roles."""
        for user in (self.planner, self.approver):
            for model, xmlid, kind in [('gt.markdown.campaign', 'campaign_form', 'form'), ('gt.markdown.campaign', 'campaign_list', 'list'),
                ('gt.markdown.campaign', 'campaign_search', 'search'), ('gt.markdown.campaign.revision', 'revision_form', 'form'),
                ('gt.markdown.reason.wizard', 'reason_form', 'form')]:
                self.assertTrue(self.env[model].with_user(user).get_view(self.env.ref('gt_stock_markdown_planner.' + xmlid).id, kind)['arch'])
        self.assertTrue(self.env.ref('gt_stock_markdown_planner.menu_pending'))
        draft = self.env['gt.markdown.campaign'].with_user(self.planner).new({'planner_id': self.planner.id})
        self.assertTrue(draft.can_plan)
        self.assertFalse(draft.can_assign_planner)
        self.assertFalse(draft.is_approver)
        defaults = self.env['gt.markdown.campaign'].with_user(self.planner).default_get([
            'reference', 'currency_id', 'creator_id', 'currency_rounding'])
        self.assertEqual(defaults['reference'], 'New')
        self.assertEqual(defaults['currency_id'], self.company.currency_id.id)
        self.assertEqual(defaults['creator_id'], self.planner.id)
        self.assertEqual(defaults['currency_rounding'], self.company.currency_id.rounding)

    def test_reason_wizard_security_and_actions(self):
        self.quant()
        c = self.submitted()
        model = self.env['gt.markdown.reason.wizard'].with_user(self.approver)
        with self.assertRaises(AccessError):
            c.with_user(self.viewer).action_reject()
        self.assertEqual(c.with_user(self.approver).action_reject()['res_model'], model._name)
        w = model.with_context(default_campaign_id=c.id, default_operation='reject').create({'reason': 'Review dates and objective'})
        with self.assertRaises(AccessError):
            w.with_user(self.planner).action_confirm()
        with self.assertRaises(AccessError):
            w.write({'operation': 'cancel'})
        with self.assertRaises(AccessError):
            model.create({'campaign_id': c.id, 'operation': 'reject', 'reason': 'Spoof company', 'company_id': self.other.id})
        w.action_confirm()
        self.assertEqual(c.state, 'rejected')
        self.assertEqual(c.rejection_reason, 'Review dates and objective')

    def test_distinct_variants_and_current_change_report(self):
        """P3-T09 and age evidence: separate variants allowed; report never rewrites approval."""
        attribute = self.env['product.attribute'].create({'name': 'P3 Size'})
        values = self.env['product.attribute.value'].create([{'name': size, 'attribute_id': attribute.id} for size in ('S', 'L')])
        template = self.env['product.template'].create({'name': 'P3 Variant Garment', 'is_storable': True,
            'list_price': 100, 'standard_price': 60, 'taxes_id': [Command.clear()],
            'attribute_line_ids': [Command.create({'attribute_id': attribute.id, 'value_ids': [Command.set(values.ids)]})]})
        quants = self.env['stock.quant']
        for p in template.product_variant_ids:
            p.standard_price = 60
            quants |= self.quant(product=p)
        c = self.campaign(product_ids=[Command.set(template.product_variant_ids.ids)])
        self.assertEqual(len(c.line_ids), 2)
        c.action_submit()
        c.with_user(self.approver).action_approve()
        old = c.approval_snapshot_id.payload
        quants.in_date = fields.Datetime.now() - timedelta(days=120)
        result = c.with_user(self.approver).action_validate_current()
        report = self.env['gt.markdown.validation.wizard'].with_user(self.approver).browse(result['res_id'])
        self.assertIn('previous', report.report)
        self.assertEqual(c.approval_snapshot_id.payload, old)
        with self.assertRaises(ValidationError):
            c.with_user(self.approver)._publication_candidate()

    def test_currency_reconfiguration_preserves_approved_totals(self):
        """Historical totals must not use Monetary's live-increment cache rounding."""
        self.product.list_price = 100.01
        self.quant(qty=1)
        c = self.approved()
        self.assertEqual(c.total_estimated_clearance_revenue, 80.01)
        old = c.approval_snapshot_id.payload
        c.currency_id.sudo().rounding = 1
        c.invalidate_recordset()
        self.assertEqual(c.total_estimated_clearance_revenue, 80.01)
        self.assertEqual(c.currency_rounding, .01)
        self.assertEqual(c.approval_snapshot_id.payload, old)
        with self.assertRaises(ValidationError):
            c.with_user(self.approver)._publication_candidate()

    def test_integrated_approval_revision_no_business_mutation(self):
        """P3-T39,T68..70,T105..110,T114: Phase 1 -> 2 -> 3 -> stale -> revision."""
        q = self.quant(days=190)
        def business_state():
            return [q.quantity, q.reserved_quantity, self.product.list_price,
                *[self.env[m].search_count([]) for m in ('product.pricelist.item', 'stock.move', 'account.move')]]
        before = business_state()
        w, line = self.scan()
        self.assertEqual(line.validation_status if 'validation_status' in line._fields else line.result_status, 'margin')
        line.proposed_discount_pct = 20
        line.selected = True
        c = self.env['gt.markdown.campaign'].with_user(self.planner).browse(w.action_create_campaign()['res_id'])
        c.write(self.dates())
        self.assertEqual(c.total_estimated_clearance_revenue, 6400)
        self.planner.group_ids = [Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_approver').id)]
        c.action_submit()
        with self.assertRaises(AccessError):
            c.action_approve()
        c.with_user(self.approver).action_approve()
        old = c.approval_snapshot_id
        self.product.standard_price = 58
        self.assertEqual(c.line_ids.estimated_unit_cost, 60)
        with self.assertRaises(ValidationError):
            c.with_user(self.approver)._publication_candidate()
        c.with_user(self.approver).action_withdraw_approval('Changed cost requires new review')
        c.action_refresh_calculations()
        self.assertEqual(c.line_ids.proposed_discount_pct, 20)
        c.action_submit()
        c.with_user(self.approver).action_approve()
        self.assertEqual(c.submission_revision, 2)
        self.assertNotEqual(c.approval_snapshot_id, old)
        self.assertEqual(old.payload['lines'][0]['estimated_unit_cost'], 60)
        self.assertEqual(c.line_ids.estimated_unit_cost, 58)
        self.assertEqual(len(c.audit_ids.filtered(lambda a: a.event_type == 'approved')), 2)
        self.assertEqual(business_state(), before)

    def test_performance_100_variants(self):
        """100 real variants: creation, validation/submit, approve and snapshot timings."""
        products = self.env['product.product'].create([{'name': 'P3 benchmark %03d' % i, 'is_storable': True,
            'list_price': 100, 'standard_price': 60, 'taxes_id': [Command.clear()]} for i in range(100)])
        self.env['stock.quant'].create([dict(product_id=p.id, location_id=self.warehouse.lot_stock_id.id,
            quantity=80, in_date=fields.Datetime.now() - timedelta(days=100)) for p in products])
        w, lines = self.scan(product_ids=[Command.set(products.ids)])
        w.action_select_eligible()
        times = {'variants': 100, 'platform': platform.platform(), 'processor': platform.processor(),
            'basis': 'Odoo 20 Community, dedicated test database, warm ORM; fixture/scan setup excluded'}
        queries = self.cr.sql_log_count
        start = time.perf_counter()
        c = self.env['gt.markdown.campaign'].with_user(self.planner).browse(w.action_create_campaign()['res_id'])
        times['creation_seconds'] = time.perf_counter() - start
        c.write(self.dates())
        original = type(c)._snapshot
        original_validate = type(c)._revalidate
        phase = 'submission'
        def measured_validation(record):
            t = time.perf_counter()
            result = original_validate(record)
            times[phase + '_validation_seconds'] = time.perf_counter() - t
            return result
        def measured_snapshot(record, number):
            t = time.perf_counter()
            result = original(record, number)
            times['snapshot_seconds'] = time.perf_counter() - t
            return result
        with patch.object(type(c), '_snapshot', measured_snapshot), patch.object(type(c), '_revalidate', measured_validation):
            start = time.perf_counter()
            c.action_submit()
            times['submission_seconds'] = time.perf_counter() - start
        phase = 'approval'
        with patch.object(type(c), '_revalidate', measured_validation):
            start = time.perf_counter()
            c.with_user(self.approver).action_approve()
            times['approval_seconds'] = time.perf_counter() - start
        times['queries'] = self.cr.sql_log_count - queries
        self.assertEqual(len(c.approval_snapshot_id.line_ids), 100)
        self.assertEqual(c.total_estimated_clearance_revenue, 640000)
        (Path(__file__).resolve().parents[1] / '.test/phase4-regression-phase3-benchmark.json').write_text(json.dumps(times, indent=2))
        _logger.info('P3 BENCHMARK %s', times)
