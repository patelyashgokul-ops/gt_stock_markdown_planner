"""Phase 4 native offer integration; requirement IDs identify asserted boundaries."""
from datetime import timedelta
from unittest.mock import patch
from pathlib import Path
import json
import time
from odoo import fields, Command
from odoo.tests import tagged
from odoo.exceptions import AccessError, ValidationError, UserError
from .test_campaign import TestCampaign
from ..models.pricing import overlaps, PricelistItem


@tagged('post_install', '-at_install')
class TestPublication(TestCampaign):
    # Inherit controlled scanner/approval fixtures. Inherited Phase 3 tests also
    # run against publication extensions, providing cross-phase regression.
    def published(self):
        c = self.approved().with_user(self.approver)
        c.action_publish()
        return c

    def test_p4_native_example_and_cancellation(self):
        """P4-T01,18..30,43,45,47..52,59,61..68,80,81,112..115."""
        q = self.quant()
        counts = {m: self.env[m].search_count([]) for m in ('stock.move', 'account.move', 'stock.reservation') if m in self.env}
        c = self.published()
        p, line = c.publication_ids, c.publication_ids.publication_line_ids
        self.assertEqual(c.state, 'scheduled')
        self.assertEqual(line.approved_fixed_price, 80)
        self.assertEqual(line.approved_unit_cost, 60)
        self.assertEqual(c.total_inventory_cost, 4800)
        self.assertEqual(c.total_estimated_clearance_revenue, 6400)
        self.assertEqual(c.total_estimated_gross_profit, 1600)
        p._verify_native()
        for date, price in ((c.date_start-timedelta(seconds=1),100),(c.date_start,80),(c.date_end,80),(c.date_end+timedelta(seconds=1),100)):
            self.assertEqual(c.pricelist_id._get_product_price(self.product, 1, date=date),price)
        self.assertEqual(self.pricelist2._get_product_price(self.product, 1, date=c.date_start),100)
        with self.assertRaises((ValidationError, UserError)):
            c.action_publish()
        for reason in ['', 'short']:
            with self.assertRaises(ValidationError):
                c.action_cancel_published(reason)
        rid = line.generated_rule_database_id
        c.action_cancel_published('Retail manager ended the offer')
        self.assertEqual(c.state, 'cancelled')
        self.assertEqual(line.generated_rule_database_id, rid)
        self.assertFalse(line.generated_pricelist_item_id)
        self.assertEqual(line.rule_status, 'removed')
        self.assertEqual(c.pricelist_id._get_product_price(self.product,1,date=c.date_start),100)
        c.action_cancel_published('Repeated cancellation request')
        self.assertEqual(len(c.audit_ids.filtered(lambda a: a.event_type == 'published_offer_cancelled')),1)
        self.assertEqual(self.product.list_price,100)
        self.assertEqual(self.product.standard_price,60)
        self.assertEqual(q.quantity,80)
        self.assertEqual(q.reserved_quantity,0)
        self.assertEqual(counts,{m:self.env[m].search_count([]) for m in counts})

    def test_p4_roles_and_evidence(self):
        """P4-T08,62,71..76,94..98,102: all ORM entry points remain guarded."""
        self.quant()
        c = self.approved()
        for user in (self.viewer,self.planner):
            with self.assertRaises(AccessError):
                c.with_user(user).action_publish()
        c = c.with_user(self.approver)
        c.action_publish()
        p = c.publication_ids
        r = p.publication_line_ids.generated_pricelist_item_id.sudo()
        for vals in ({'fixed_price':1},{'date_end':fields.Datetime.now()},{'gt_markdown_managed':False},{'product_id':self.product.id}):
            with self.assertRaises(AccessError):
                r.with_context(gt_markdown_authorized=True).write(vals)
        with self.assertRaises(AccessError): r.unlink()
        with self.assertRaises(AccessError): r.copy()
        with self.assertRaises(AccessError): self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'gt_markdown_managed':True})
        for model in ('gt.markdown.publication','gt.markdown.publication.line','gt.markdown.publication.exception'):
            with self.assertRaises(AccessError): self.env[model].sudo().create({})
        with self.assertRaises(AccessError): p.write({'published_at':fields.Datetime.now()})
        with self.assertRaises(AccessError): c.write({'state':'active'})
        with self.assertRaises(AccessError): c.with_user(self.planner).action_cancel_published('Unauthorized cancellation')

    def test_p4_conflict_scopes_and_intervals(self):
        """P4-T31..42,46: includes ancestor, quantities, open ends and touching dates."""
        self.quant()
        c = self.approved().with_user(self.approver)
        Rule = self.env['product.pricelist.item']
        scopes = [dict(applied_on='0_product_variant',product_id=self.product.id),
                  dict(applied_on='1_product',product_tmpl_id=self.product.product_tmpl_id.id),
                  dict(applied_on='2_product_category',categ_id=self.child.id),
                  dict(applied_on='2_product_category',categ_id=self.root.id),dict(applied_on='3_global')]
        for scope in scopes:
            r = Rule.create(dict(pricelist_id=c.pricelist_id.id,compute_price='fixed',fixed_price=90,min_quantity=100,**scope))
            with self.assertRaises(ValidationError): c.action_publish()
            self.assertFalse(c.publication_ids)
            r.unlink()
        r=Rule.create(dict(pricelist_id=c.pricelist_id.id,product_id=self.product.id,applied_on='0_product_variant',compute_price='fixed',fixed_price=90,
                           date_start=fields.Datetime.now()-timedelta(days=3),date_end=fields.Datetime.now()-timedelta(days=1)))
        c.action_publish()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            Rule.create(dict(pricelist_id=c.pricelist_id.id,applied_on='3_global',compute_price='fixed',fixed_price=1,date_start=c.date_end,date_end=c.date_end+timedelta(days=1)))
        self.assertTrue(r.exists())
        self.assertTrue(overlaps(None,None,c.date_start,c.date_end))
        self.assertTrue(overlaps(c.date_start,c.date_end,c.date_end,None))
        self.assertFalse(overlaps(None,c.date_start-timedelta(seconds=1),c.date_start,None))

    def test_p4_stale_inputs_and_states(self):
        """P4-T02..17: current authoritative inputs and past start cannot publish."""
        q=self.quant()
        c=self.approved().with_user(self.approver)
        for record,key,value in [(self.product,'standard_price',70),(self.product,'list_price',101),(q,'quantity',79),
                                 (self.policy_record.line_ids[:1],'minimum_margin_pct',26),(self.product,'active',False)]:
            old=record[key]
            record.write({key:value})
            with self.assertRaises((ValidationError,UserError)): c.action_publish()
            self.assertFalse(c.publication_ids)
            record.write({key:old})
        with patch('odoo.fields.Datetime.now',return_value=c.date_start+timedelta(seconds=1)):
            with self.assertRaises(ValidationError): c.action_publish()
        c.action_withdraw_approval('Revise proposal before publishing')
        with self.assertRaises((ValidationError,UserError)): c.action_publish()

    def test_p4_lifecycle_margin_dedup_and_expiry(self):
        """P4-T53..58,60,77,79..84: cron observations are separate from effectiveness."""
        self.quant()
        c=self.published()
        p=c.publication_ids
        with patch('odoo.fields.Datetime.now',return_value=c.date_start):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(c.state,'active')
        self.product.standard_price=70
        c.action_check_publication_integrity()
        self.assertEqual(p.integrity_status,'attention')
        self.assertEqual(p.publication_line_ids.approved_unit_cost,60)
        self.assertEqual(p.publication_line_ids.approved_fixed_price,80)
        self.assertEqual(p.publication_line_ids.current_gross_margin,12.5)
        activities=c.workflow_activity_ids.ids
        c.action_check_publication_integrity()
        self.assertEqual(c.workflow_activity_ids.ids,activities)
        self.assertEqual(len(p.exception_ids.filtered(lambda e:not e.resolved_at)),1)
        self.product.standard_price=60
        c.action_check_publication_integrity()
        self.assertTrue(p.exception_ids.resolved_at)
        with patch('odoo.fields.Datetime.now',return_value=c.date_end+timedelta(seconds=1)):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(c.state,'expired')
        self.assertTrue(p.publication_line_ids.generated_pricelist_item_id)

    def test_p4_atomic_failure_after_rules(self):
        """P4-T85..88: injected native verification failure rolls back all evidence."""
        self.quant()
        c=self.approved().with_user(self.approver)
        before=self.env['product.pricelist.item'].search_count([])
        with patch.object(type(self.env['gt.markdown.publication']),'_verify_native',side_effect=ValidationError('Injected native verification failure')):
            with self.assertRaises(ValidationError): c.action_publish()
        self.assertEqual(c.state,'approved')
        self.assertFalse(c.publication_ids)
        self.assertEqual(self.env['product.pricelist.item'].search_count([]),before)
        self.assertFalse(c.audit_ids.filtered(lambda a:a.event_type=='publication_completed'))

    def test_p4_sales_quotation_dates_and_existing_prices(self):
        """P4-T105..111: sale.order uses order date; existing values are retained."""
        self.quant()
        c=self.published()
        partner=self.env['res.partner'].create({'name':'P4 Clearance Customer'})
        orders=self.env['sale.order']
        for date,price in [(c.date_start-timedelta(seconds=1),100),(c.date_start,80),(c.date_end+timedelta(seconds=1),100)]:
            order=orders.create({'partner_id':partner.id,'company_id':self.company.id,'pricelist_id':c.pricelist_id.id,
                'date_order':date,'order_line':[Command.create({'product_id':self.product.id,'product_uom_qty':1})]})
            self.assertEqual(order.order_line.price_unit,price)
            self.assertEqual(order.order_line.discount,0)
            orders |= order
        prior=orders.order_line.mapped('price_unit')
        c.action_cancel_published('Quotation preservation verification')
        self.assertEqual(orders.order_line.mapped('price_unit'),prior)
        # Supported native repricing keeps the quotation's pricing date.
        orders[1]._recompute_prices()
        self.assertEqual(orders[1].order_line.price_unit,100)

    def test_p4_company_access_after_publication(self):
        """P4-T99..104: publication evidence and all business actions are scoped."""
        self.quant()
        c=self.published()
        isolated=self.env['res.users'].create({'name':'P4 isolated approver','login':'p4_isolated_approver',
            'company_id':self.other.id,'company_ids':[Command.set(self.other.ids)],'group_ids':[Command.set(self.approver.group_ids.ids)]})
        for rec in (c.publication_ids,c.publication_ids.publication_line_ids):
            with self.assertRaises(AccessError): rec.with_user(isolated).with_context(allowed_company_ids=self.other.ids).read()
        for action,args in [('action_publish',[]),('action_cancel_published',['Unauthorized company cancellation']),('action_check_publication_integrity',[])]:
            with self.assertRaises(AccessError): getattr(c.with_user(isolated).with_context(allowed_company_ids=self.company.ids),action)(*args)

    def test_p4_uninstall_hook_exact_owned_rules(self):
        """P4-T119: supported uninstall hook removes exact ownership only."""
        from ..hooks import uninstall_hook
        self.quant()
        c=self.published()
        unrelated=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist2.id,'compute_price':'fixed','fixed_price':99})
        uninstall_hook(self.env)
        self.assertFalse(c.publication_ids.publication_line_ids.generated_pricelist_item_id)
        self.assertTrue(unrelated.exists())

    def test_p4_missed_active_interval_and_repeat_cron(self):
        """P4-T56,57: observed Scheduled -> Expired creates no invented Active event."""
        self.quant()
        c=self.published()
        with patch('odoo.fields.Datetime.now',return_value=c.date_end+timedelta(seconds=1)):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(c.state,'expired')
        self.assertFalse(c.audit_ids.filtered(lambda a:a.event_type=='active_status_observed'))
        self.assertEqual(len(c.audit_ids.filtered(lambda a:a.event_type=='expired_status_observed')),1)

    def test_p4_missing_rule_blocks_cancellation_and_records_exception(self):
        """P4-T70,77: unexpected removal never becomes false successful cancellation."""
        self.quant()
        c=self.published()
        p=c.publication_ids
        r=p.publication_line_ids.generated_pricelist_item_id.sudo()
        super(PricelistItem,r).unlink()  # Simulate an external custom module bypass.
        result=c.action_cancel_published('Review unexpected external deletion')
        self.assertIsInstance(result,dict)
        self.assertEqual(c.state,'scheduled')
        self.assertEqual(p.integrity_status,'attention')
        self.assertFalse(p.publication_line_ids.rule_removal_timestamp)

    def test_p4_benchmark_publication_100(self):
        """P4-T120: measured warm ORM publication, native verification and cancellation."""
        products=self.env['product.product'].create([dict(name='P4 benchmark %s'%i,is_storable=True,list_price=100,standard_price=60,taxes_id=[Command.clear()]) for i in range(100)])
        for product in products: self.quant(product=product)
        c=self.campaign(product_ids=[Command.set(products.ids)])
        c.action_submit()
        c=c.with_user(self.approver)
        c.action_approve()
        times={}
        for name,operation in [('preflight',c._publication_preflight),('publication',c.action_publish),
                               ('native_verification',lambda:c.publication_ids._verify_native()),
                               ('integrity',c.action_check_publication_integrity),
                               ('cancellation',lambda:c.action_cancel_published('Benchmark controlled offer cancellation'))]:
            start=time.perf_counter();operation();times[name+'_seconds']=time.perf_counter()-start
        (Path(__file__).resolve().parents[1]/'.test/phase4-benchmark.json').write_text(json.dumps(times,indent=2))
