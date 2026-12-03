"""Phase 4 native offer integration; requirement IDs identify asserted boundaries."""
from datetime import timedelta, timezone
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
        with self.assertRaises((ValidationError,UserError)): c.action_publish()
        self.assertEqual(self.product.list_price,100)
        self.assertEqual(self.product.standard_price,60)
        self.assertEqual(q.quantity,80)
        self.assertEqual(q.reserved_quantity,0)
        self.assertEqual(counts,{m:self.env[m].search_count([]) for m in counts})

    def test_p4_end_to_end_margin_revision_conflict_publication_cancel(self):
        """Full Phase 1 -> 4 scenario, including an initially invalid scanner suggestion."""
        q=self.quant(days=190)
        stock=(q.quantity,q.reserved_quantity)
        counts={m:self.env[m].search_count([]) for m in ('stock.move','account.move','account.move.line')}
        w,line=self.scan()
        self.assertEqual(line.result_status,'margin')
        self.assertEqual(line.proposed_unit_price,70)
        line.proposed_discount_pct=20
        line.selected=True
        c=self.env['gt.markdown.campaign'].with_user(self.planner).browse(w.action_create_campaign()['res_id'])
        c.write(self.dates())
        self.planner.group_ids=[Command.link(self.env.ref('gt_stock_markdown_planner.group_markdown_approver').id)]
        c.action_submit()
        with self.assertRaises(AccessError) as error: c.action_approve()
        self.assertIn('Independent review required',str(error.exception))
        self.planner.group_ids=[Command.unlink(self.env.ref('gt_stock_markdown_planner.group_markdown_approver').id)]
        c=c.with_user(self.approver)
        c.action_approve()
        revision=c.approval_snapshot_id
        digest=revision.digest
        c._publication_preflight()
        conflict=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'product_id':self.product.id,
            'applied_on':'0_product_variant','compute_price':'fixed','fixed_price':90,'date_start':c.date_start,'date_end':c.date_end})
        with self.assertRaises(ValidationError): c.action_publish()
        self.assertFalse(c.publication_ids)
        self.assertEqual(c.state,'approved')
        conflict.unlink()
        c.action_publish()
        p=c.publication_ids
        before=self.pricelist._get_product_price(self.product,1,date=c.date_start-timedelta(seconds=1))
        during=self.pricelist._get_product_price(self.product,1000,date=c.date_start)
        after=self.pricelist._get_product_price(self.product,1,date=c.date_end+timedelta(seconds=1))
        self.assertEqual((before,during,after),(100,80,100))
        with patch('odoo.fields.Datetime.now',return_value=c.date_start):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(c.state,'active')
        self.product.standard_price=70
        c.action_check_publication_integrity()
        self.assertEqual(p.publication_line_ids.current_gross_margin,12.5)
        self.assertEqual(p.publication_line_ids.approved_fixed_price,80)
        self.assertEqual(p.publication_line_ids.approved_unit_cost,60)
        c.action_cancel_published('Manager cancelled after current cost increased')
        self.assertTrue(p.exception_ids.filtered(lambda e:e.exception_key.startswith('margin:')).resolved_at)
        cancelled=self.pricelist._get_product_price(self.product,1,date=c.date_start)
        self.assertEqual(cancelled,100)
        self.assertEqual(c.approval_snapshot_id,revision)
        self.assertEqual(revision.digest,digest)
        self.assertEqual(self.product.list_price,100)
        self.assertEqual((q.quantity,q.reserved_quantity),stock)
        self.assertEqual(counts,{m:self.env[m].search_count([]) for m in counts})
        self.assertEqual((c.total_inventory_cost,c.total_estimated_clearance_revenue,c.total_estimated_gross_profit,c.total_estimated_markdown_value),(4800,6400,1600,1600))
        events=c.audit_ids.mapped('event_type')
        for event in ('approved','publication_completed','active_status_observed','current_margin_violation','published_offer_cancelled'):
            self.assertEqual(events.count(event),1)
        result={'result':'pass','before_offer':before,'during_offer':during,'after_expiry':after,'after_cancellation':cancelled,
                'current_margin_after_cost_70':p.publication_line_ids.current_gross_margin,'historical_cost':60,'approved_price':80,
                'inventory_cost':4800,'clearance_revenue':6400,'gross_profit':1600,'markdown_value':1600,
                'stock_and_accounting_unchanged':True,'independent_self_approval_rejected':True,'audit_events':events}
        (Path(__file__).resolve().parents[1]/'.test/phase4-e2e.json').write_text(json.dumps(result,indent=2))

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
        ordinary=self.env['res.users'].create({'name':'P4 ordinary product manager','login':'p4_native_manager',
            'company_id':self.company.id,'company_ids':[Command.set(self.company.ids)],
            'group_ids':[Command.set([self.env.ref('base.group_user').id,self.env.ref('product.group_product_manager').id])]})
        self.assertFalse(ordinary.has_group('gt_stock_markdown_planner.group_markdown_viewer'))
        with self.assertRaises(AccessError): r.with_user(ordinary).read(['gt_markdown_reference'])
        with self.assertRaises(AccessError): self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'gt_markdown_managed':True})
        for model in ('gt.markdown.publication','gt.markdown.publication.line','gt.markdown.publication.exception'):
            with self.assertRaises(AccessError): self.env[model].sudo().create({})
        with self.assertRaises(AccessError): p.write({'published_at':fields.Datetime.now()})
        with self.assertRaises(AccessError): p.publication_line_ids.write({'approved_fixed_price':1})
        with self.assertRaises((AccessError,UserError)): p.copy()
        with self.assertRaises((AccessError,UserError)): p.unlink()
        with self.assertRaises(AccessError): c.write({'state':'active'})
        with self.assertRaises(AccessError): c.with_user(self.planner).action_cancel_published('Unauthorized cancellation')

    def test_p4_review_wizard_revalidates_current_margin_and_identity(self):
        self.quant()
        c=self.approved().with_user(self.approver)
        action=c.action_publication_review()
        w=self.env['gt.markdown.publish.wizard'].with_user(self.approver).browse(action['res_id'])
        conflict=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'applied_on':'3_global','compute_price':'fixed','fixed_price':90})
        w.action_validate()
        self.assertEqual(w.conflicting_rule_ids,conflict)
        with self.assertRaises(AccessError): w.write({'conflicting_rule_ids':[Command.clear()]})
        conflict.unlink()
        w.action_validate()
        self.assertEqual(w.margin_violation_count,0)
        self.assertIn('Valid approved offer',w.validation_report)
        self.product.standard_price=70
        w.action_validate()
        self.assertEqual(w.margin_violation_count,1)
        with self.assertRaises(AccessError): w.write({'validation_report':'Forged success'})
        with self.assertRaises(AccessError): w.with_user(self.admin).action_publish()
        with self.assertRaises(ValidationError): w.action_publish()
        w.acknowledged=True
        with self.assertRaises(ValidationError): w.action_publish()
        self.product.standard_price=60
        w.action_publish()
        self.assertEqual(c.state,'scheduled')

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

    def test_p4_inaccessible_native_conflict_blocks_without_disclosure(self):
        self.quant()
        c=self.approved().with_user(self.approver)
        rule=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'applied_on':'3_global','compute_price':'fixed','fixed_price':90,'min_quantity':100})
        original=type(rule).check_access
        def check(records,operation):
            if not records.env.su and operation=='read' and rule.id in records.ids:
                raise AccessError('Injected ordinary pricing record restriction')
            return original(records,operation)
        with patch.object(type(rule),'check_access',check):
            with self.assertRaises(ValidationError) as error: c.action_publish()
        self.assertIn('details require an authorized pricing manager',str(error.exception))
        self.assertNotIn('rule #%s'%rule.id,str(error.exception))
        self.assertFalse(c.publication_ids)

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
        self.product.standard_price=70
        c.action_check_publication_integrity()
        self.assertEqual(p.current_margin_exception_count,1)
        with patch('odoo.fields.Datetime.now',return_value=c.date_end+timedelta(seconds=1)):
            c.action_check_publication_integrity()
            self.assertEqual(c.state,'active')  # Stored lifecycle awaits cron observation.
            self.assertEqual(p.current_margin_exception_count,0)  # Native exposure already ended.
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(c.state,'expired')
        self.assertTrue(p.publication_line_ids.generated_pricelist_item_id)
        self.assertEqual(p.current_margin_exception_count,0)
        self.assertTrue(all(p.exception_ids.mapped('resolved_at')))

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

    def test_p4_twentieth_rule_failure_rolls_back(self):
        """P4-T85..88: a final product failure leaves no partial 19-product success."""
        products=self.env['product.product'].create([dict(name='P4 atomic %s'%i,is_storable=True,list_price=100,standard_price=60,taxes_id=[Command.clear()]) for i in range(20)])
        for product in products: self.quant(product=product)
        c=self.campaign(product_ids=[Command.set(products.ids)])
        c.action_submit()
        c=c.with_user(self.approver)
        c.action_approve()
        original=type(self.env['gt.markdown.publication'])._rule_errors
        calls=[]
        def check(record,line):
            calls.append(line.id)
            return ['Injected final product integrity failure'] if len(calls)==20 else original(record,line)
        counts={m:self.env[m].search_count([]) for m in ('gt.markdown.publication','gt.markdown.publication.line','product.pricelist.item')}
        with patch.object(type(self.env['gt.markdown.publication']),'_rule_errors',check):
            with self.assertRaises(ValidationError): c.action_publish()
        self.assertEqual(len(calls),20)
        self.assertEqual(c.state,'approved')
        self.assertEqual(counts,{m:self.env[m].search_count([]) for m in counts})
        self.assertFalse(c.audit_ids.filtered(lambda a:a.event_type=='publication_completed'))

    def test_p4_start_elapsed_during_final_notification_rolls_back(self):
        self.quant()
        c=self.approved().with_user(self.approver)
        clock=[fields.Datetime.now()]
        original=type(c)._activity
        def activity(record,user,summary):
            result=original(record,user,summary)
            clock[0]=record.date_start
            return result
        with patch('odoo.fields.Datetime.now',side_effect=lambda:clock[0]),patch.object(type(c),'_activity',activity):
            with self.assertRaises(ValidationError): c.action_publish()
        self.assertEqual(c.state,'approved')
        self.assertFalse(c.publication_ids)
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

    def test_p4_confirmed_order_and_invoice_are_unchanged(self):
        """P4-T110..115: actual confirmed order and invoice keep historical prices."""
        self.quant()
        partner=self.env['res.partner'].create({'name':'P4 historical transaction customer'})
        order=self.env['sale.order'].create({'partner_id':partner.id,'company_id':self.company.id,'pricelist_id':self.pricelist.id,
            'order_line':[Command.create({'product_id':self.product.id,'product_uom_qty':1})]})
        order.action_confirm()
        income=self.env['account.account'].create({'name':'P4 revenue','code':'P4REV','account_type':'income','company_ids':[Command.set(self.company.ids)]})
        receivable=self.env['account.account'].create({'name':'P4 receivable','code':'P4REC','account_type':'asset_receivable','reconcile':True,'company_ids':[Command.set(self.company.ids)]})
        partner.property_account_receivable_id=receivable
        journal=self.env['account.journal'].create({'name':'P4 sales','code':'P4S','type':'sale','company_id':self.company.id,'default_account_id':income.id})
        invoice=self.env['account.move'].create({'move_type':'out_invoice','partner_id':partner.id,'journal_id':journal.id,
            'invoice_date':fields.Date.today(),'invoice_line_ids':[Command.create({'product_id':self.product.id,'quantity':1,'price_unit':100,'account_id':income.id,'tax_ids':[Command.clear()]})]})
        invoice.action_post()
        counts={m:self.env[m].search_count([]) for m in ('stock.move','account.move','account.move.line')}
        quants=self.env['stock.quant'].search([('product_id','=',self.product.id)])
        stock=[(q.id,q.quantity,q.reserved_quantity) for q in quants]
        c=self.published()
        self.assertEqual(order.order_line.price_unit,100)
        self.assertEqual(invoice.invoice_line_ids.price_unit,100)
        c.action_cancel_published('Historical transaction preservation check')
        self.assertEqual(order.order_line.price_unit,100)
        self.assertEqual(invoice.invoice_line_ids.price_unit,100)
        self.assertEqual(counts,{m:self.env[m].search_count([]) for m in counts})
        self.assertEqual(stock,[(q.id,q.quantity,q.reserved_quantity) for q in quants])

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
        with self.assertRaises(AccessError):
            c.publication_ids.publication_line_ids.generated_pricelist_item_id.with_user(isolated).with_context(allowed_company_ids=self.other.ids).write({'gt_markdown_managed':False})

    def test_p4_variant_extras_and_uom_conversion(self):
        """P4-T19,27,109: variant absolute prices include approved extras and UoM conversion."""
        attribute=self.env['product.attribute'].create({'name':'P4 size'})
        values=self.env['product.attribute.value'].create([{'name':s,'attribute_id':attribute.id} for s in ['Small','Large']])
        template=self.env['product.template'].create({'name':'P4 extra variant jacket','is_storable':True,'list_price':100,'taxes_id':[Command.clear()],
            'attribute_line_ids':[Command.create({'attribute_id':attribute.id,'value_ids':[Command.set(values.ids)]})]})
        target,other=template.product_variant_ids
        target.product_template_attribute_value_ids.price_extra=10
        target.standard_price=60
        self.quant(product=target)
        c=self.campaign(product_ids=[Command.set(target.ids)])
        c.action_submit()
        c=c.with_user(self.approver)
        c.action_approve()
        c.action_publish()
        self.assertEqual(c.line_ids.original_unit_price,110)
        self.assertEqual(c.line_ids.proposed_unit_price,88)
        self.assertEqual(c.pricelist_id._get_product_price(other,1,date=c.date_start),100)
        pack=self.env['uom.uom'].create({'name':'P4 Pack six','relative_uom_id':target.uom_id.id,'relative_factor':6})
        self.assertEqual(c.pricelist_id._get_product_price(target,1,uom=pack,date=c.date_start),528)
        c.publication_ids._verify_native()

    def test_p4_second_company_cost_and_cron(self):
        """P4-T44,103,104: shared variant has independent costs, offers and cron scope."""
        self.quant()
        a=self.published()
        self.quant(location=self.warehouse2.lot_stock_id)
        self.product.with_company(self.other).standard_price=45
        self.policy(company_id=self.other.id,line_ids=[Command.create(self.rule_values(discount=20,margin=25))])
        self.approver.company_ids=[Command.link(self.other.id)]
        b_reviewer=self.env['res.users'].create({'name':'P4 company B independent manager','login':'p4_company_b_manager',
            'company_id':self.other.id,'company_ids':[Command.set(self.other.ids)],
            'group_ids':[Command.set([self.env.ref('gt_stock_markdown_planner.group_markdown_approver').id])]})
        w,lines=self.scan(company_id=self.other.id,warehouse_id=self.warehouse2.id,pricelist_id=self.pricelist2.id)
        w.action_select_eligible()
        b=self.env['gt.markdown.campaign'].with_user(self.planner).with_context(allowed_company_ids=self.other.ids).browse(w.action_create_campaign()['res_id'])
        b.write(self.dates())
        self.assertEqual(b.line_ids.estimated_unit_cost,45)
        b.action_submit()
        b=b.with_user(b_reviewer)
        b.action_approve()
        b.action_publish()
        self.assertEqual(b.publication_ids.publication_line_ids.approved_unit_cost,45)
        self.assertEqual(a.publication_ids.publication_line_ids.approved_unit_cost,60)
        with patch('odoo.fields.Datetime.now',return_value=max(a.date_start,b.date_start)):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(a.state,'active')
        self.assertEqual(b.state,'active')
        self.assertEqual(b.publication_ids.publication_line_ids.current_unit_cost,45)
        a.action_cancel_published('Cancel company A offer independently')
        self.assertTrue(b.publication_ids.publication_line_ids.generated_pricelist_item_id)

    def test_p4_cancel_atomic_and_active(self):
        """P4-T60,69: audit failure rolls back exact removal and lifecycle metadata."""
        self.quant()
        c=self.published()
        with patch('odoo.fields.Datetime.now',return_value=c.date_start):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        with patch.object(type(c),'_audit',side_effect=ValidationError('Injected cancellation audit failure')):
            with self.assertRaises(ValidationError): c.action_cancel_published('Manager requested cancellation')
        self.assertEqual(c.state,'active')
        self.assertTrue(c.publication_ids.publication_line_ids.generated_pricelist_item_id)
        self.assertFalse(c.publication_ids.cancelled_at)
        c.action_cancel_published('Manager requested cancellation')
        self.assertEqual(c.state,'cancelled')

    def test_p4_interval_matrix_and_timezone(self):
        """P4-T38..41,58: UTC-inclusive containment, partial, equal and open intervals."""
        start=fields.Datetime.now()
        end=start+timedelta(days=3)
        for a,b,expected in [(start,end,True),(start+timedelta(days=1),end-timedelta(days=1),True),
                             (start-timedelta(days=1),start+timedelta(seconds=1),True),
                             (end,end+timedelta(days=1),True),(None,None,True),
                             (None,start-timedelta(seconds=1),False),(end+timedelta(seconds=1),None,False)]:
            self.assertEqual(overlaps(start,end,a,b),expected)
        utc=start.replace(tzinfo=timezone.utc)
        india=utc.astimezone(timezone(timedelta(hours=5,minutes=30)))
        self.assertTrue(overlaps(start,end,india,india+timedelta(hours=1)))

    def test_p4_unrelated_offers_and_rule_edits(self):
        """P4-T45,46,63..65: same pricelist unrelated products and offers remain usable."""
        self.quant()
        a=self.published()
        second=self.env['product.product'].create({'name':'P4 second offer product','is_storable':True,'categ_id':self.child.id,
            'list_price':100,'standard_price':60,'taxes_id':[Command.clear()]})
        self.quant(product=second)
        b=self.campaign(product_ids=[Command.set(second.ids)])
        b.action_submit()
        b=b.with_user(self.approver)
        b.action_approve()
        b.action_publish()
        third=self.env['product.product'].create({'name':'P4 unrelated native product','is_storable':True,'categ_id':self.child.id,
            'list_price':100,'standard_price':60,'taxes_id':[Command.clear()]})
        r=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'applied_on':'0_product_variant',
            'product_id':third.id,'compute_price':'fixed','fixed_price':90})
        r.fixed_price=85
        self.pricelist.write({'active':True,'currency_id':self.pricelist.currency_id.id,'company_id':self.company.id})
        with self.assertRaises(ValidationError),self.cr.savepoint(): r.product_id=self.product
        with self.assertRaises(ValidationError),self.cr.savepoint(): self.pricelist.active=False
        with self.assertRaises(ValidationError),self.cr.savepoint(): self.pricelist.unlink()
        a.action_cancel_published('Cancel one offer without unrelated changes')
        self.assertTrue(b.publication_ids.publication_line_ids.generated_pricelist_item_id)
        self.assertEqual(r.fixed_price,85)
        self.assertEqual(r.product_id,third)

    def test_p4_modified_rule_and_native_mismatch(self):
        """P4-T78,83: external bypass is detected and resolution is recorded."""
        self.quant()
        c=self.published()
        p=c.publication_ids
        rule=p.publication_line_ids.generated_pricelist_item_id.sudo()
        super(PricelistItem,rule).write({'fixed_price':1})
        c.action_check_publication_integrity()
        self.assertEqual(p.integrity_status,'attention')
        self.assertTrue(p.exception_ids.filtered(lambda e:e.exception_key=='native'))
        self.assertEqual(p.publication_line_ids.rule_status,'modified')
        self.assertEqual(p.publication_line_ids.approved_fixed_price,80)
        self.assertEqual(c.state,'scheduled')
        super(PricelistItem,rule).write({'fixed_price':80})
        c.action_check_publication_integrity()
        self.assertEqual(p.integrity_status,'healthy')
        self.assertTrue(all(p.exception_ids.mapped('resolved_at')))
        self.assertEqual(p.publication_line_ids.rule_status,'present')

    def test_p4_nonapproved_states_and_bad_configuration(self):
        """P4-T02..06,10,16,17: reject every non-approved state and unsupported basis."""
        self.quant()
        c=self.campaign()
        with self.assertRaises(ValidationError): c.with_user(self.approver).action_publish()
        c.action_submit()
        with self.assertRaises(ValidationError): c.with_user(self.approver).action_publish()
        c.with_user(self.approver).action_reject('Pricing proposal requires revision')
        with self.assertRaises(ValidationError): c.with_user(self.approver).action_publish()
        c.action_reset_to_draft('Revise pricing proposal')
        c.action_submit()
        c=c.with_user(self.approver)
        c.action_approve()
        old_end=c.date_end
        c._set({'date_end':c.date_start})  # Simulate a corrupt approved date, without editing its snapshot.
        with self.assertRaises(ValidationError): c.action_publish()
        c._set({'date_end':old_end})
        foreign=self.env['res.currency'].with_context(active_test=False).search([('id','!=',self.company.currency_id.id)],limit=1)
        old=self.pricelist.currency_id
        self.pricelist.currency_id=foreign
        with self.assertRaises(ValidationError): c.action_publish()
        self.pricelist.currency_id=old
        self.company.account_price_include='tax_included'
        with self.assertRaises(ValidationError): c.action_publish()
        self.company.account_price_include='tax_excluded'
        c.action_cancel('Unpublished campaign cancellation')
        with self.assertRaises(ValidationError): c.action_publish()

    def test_p4_uninstall_hook_exact_owned_rules(self):
        """P4-T119: supported uninstall hook removes exact ownership only."""
        from ..hooks import uninstall_hook
        self.quant()
        c=self.published()
        unrelated=self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist2.id,'compute_price':'fixed','fixed_price':99})
        uninstall_hook(self.env)
        self.assertFalse(c.publication_ids.publication_line_ids.generated_pricelist_item_id)
        self.assertTrue(unrelated.exists())

    def test_p4_reporting_contract_deduplicates_stock(self):
        """Phase 5 contract only: overlapping plans do not double-count stock cost."""
        self.quant()
        published=self.published()
        draft=self.campaign()
        campaigns=(published|draft).with_user(self.approver)
        data=campaigns._reporting_data()
        self.assertEqual(data['draft_count'],1)
        self.assertEqual(data['scheduled_count'],1)
        self.assertEqual(data['eligible_aging_stock_value'],4800)
        self.assertEqual(data['estimated_clearance_revenue'],12800)
        self.assertEqual(data['company_id'],self.company.id)
        with self.assertRaises(AccessError): campaigns.with_user(self.viewer)._reporting_data()

    def test_p4_cron_technical_failure_isolated_and_deduplicated(self):
        self.quant()
        c=self.published()
        other=self.env['product.product'].create({'name':'P4 healthy cron product','is_storable':True,'list_price':100,'standard_price':60,'taxes_id':[Command.clear()]})
        self.quant(product=other)
        b=self.campaign(product_ids=[Command.set(other.ids)])
        b.action_submit()
        b=b.with_user(self.approver)
        b.action_approve()
        b.action_publish()
        pub=c.publication_ids
        original=type(pub)._monitor
        def monitor(record):
            if record.id==pub.id:
                raise RuntimeError('Injected record-specific technical failure')
            return original(record)
        with patch.object(type(pub),'_monitor',monitor), self.assertLogs('odoo.addons.gt_stock_markdown_planner.models.publication',level='ERROR'):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
        self.assertEqual(pub.integrity_status,'attention')
        self.assertEqual(len(pub.exception_ids.filtered(lambda e:e.exception_key=='technical')),1)
        self.assertEqual(b.publication_ids.integrity_status,'healthy')
        self.assertTrue(b.publication_ids.last_integrity_check_at)
        c.action_check_publication_integrity()
        self.assertEqual(pub.integrity_status,'healthy')
        self.assertTrue(pub.exception_ids.resolved_at)

    def test_p4_exception_recipient_role_revocation(self):
        self.quant()
        c=self.published()
        self.product.standard_price=70
        c.action_check_publication_integrity()
        self.assertEqual(c.workflow_activity_ids.user_id,self.approver)
        self.approver.group_ids=[Command.set([self.env.ref('base.group_user').id])]
        c=c.with_user(self.admin)
        c.action_check_publication_integrity()
        self.assertEqual(c.workflow_activity_ids.user_id,self.admin)
        activity_ids=c.workflow_activity_ids.ids
        c.action_check_publication_integrity()
        self.assertEqual(c.workflow_activity_ids.ids,activity_ids)
        self.assertEqual(c.approved_by_id,self.approver)
        c.action_cancel_published('Authorized current manager cancelled offer')
        self.assertEqual(c.state,'cancelled')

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
        self.assertEqual(p.publication_line_ids.rule_status,'missing')

    def test_p4_benchmark_publication_100(self):
        """P4-T120: measured warm ORM publication, native verification and cancellation."""
        products=self.env['product.product'].create([dict(name='P4 benchmark %s'%i,is_storable=True,list_price=100,standard_price=60,taxes_id=[Command.clear()]) for i in range(100)])
        for product in products: self.quant(product=product)
        history=self.campaign(product_ids=[Command.set(products.ids)])
        history.action_submit()
        history=history.with_user(self.approver)
        history.action_approve()
        history.action_publish()
        self.env['product.pricelist.item'].create({'pricelist_id':self.pricelist.id,'product_id':self.product.id,
            'applied_on':'0_product_variant','compute_price':'fixed','fixed_price':95})
        with patch('odoo.fields.Datetime.now',return_value=history.date_end+timedelta(seconds=1)):
            self.env['gt.markdown.campaign']._cron_reconcile_publications()
            self.assertEqual(history.state,'expired')
            self.assertEqual(len(history.publication_ids.publication_line_ids.generated_pricelist_item_id),100)
            companions=self.env['product.product'].create([dict(name='P4 other scheduled %s'%i,is_storable=True,list_price=100,standard_price=60,taxes_id=[Command.clear()]) for i in range(2)])
            for product in companions: self.quant(product=product)
            other_offer=self.campaign(product_ids=[Command.set(companions.ids)])
            other_offer.action_submit()
            other_offer=other_offer.with_user(self.approver)
            other_offer.action_approve()
            other_offer.action_publish()
            c=self.campaign(product_ids=[Command.set(products.ids)])
            c.action_submit()
            c=c.with_user(self.approver)
            c.action_approve()
            times={'products':100,'historical_managed_rules':100,'unrelated_native_rules':1,'other_scheduled_offers':1,'companies_in_fixture':2}
            for name,operation in [('preflight',c._publication_preflight),('publication',c.action_publish),
                                   ('native_verification',lambda:c.publication_ids._verify_native()),
                                   ('integrity',c.action_check_publication_integrity),
                                   ('cancellation',lambda:c.action_cancel_published('Benchmark controlled offer cancellation'))]:
                start=time.perf_counter();operation();times[name+'_seconds']=time.perf_counter()-start
                if name=='publication':
                    self.assertEqual(len(c.publication_ids.publication_line_ids),100)
                    self.assertEqual(len(c.publication_ids.publication_line_ids.generated_pricelist_item_id),100)
            self.assertTrue(other_offer.publication_ids.publication_line_ids.generated_pricelist_item_id)
        (Path(__file__).resolve().parents[1]/'.test/phase4-benchmark.json').write_text(json.dumps(times,indent=2))
