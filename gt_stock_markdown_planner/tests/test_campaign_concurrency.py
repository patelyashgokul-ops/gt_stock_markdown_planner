"""Real independent PostgreSQL transactions, committed fixtures only in isolated test DBs."""
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
import psycopg2
from odoo import api, fields, Command, SUPERUSER_ID
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import DummyRLock
from odoo.orm.registry import Registry
from odoo.exceptions import UserError, ValidationError


def committed_fixture(registry, submitted=False, second=False, empty=False):
    """Dedicated companies intentionally retained as evidence in the disposable test DB."""
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {'install_demo': True, 'no_reset_password': True})
        env.ref('base.group_user').write({'implied_ids': [Command.link(env.ref('product.group_product_pricelist').id)]})
        company = env['res.company'].create({'name': 'P3 race ' + uuid.uuid4().hex[:8]})
        cid = company.id
        scoped = env(context={**env.context, 'allowed_company_ids': [cid]})
        warehouse = scoped['stock.warehouse'].search([('company_id', '=', cid)], limit=1)
        if not warehouse:
            warehouse = scoped['stock.warehouse'].create({'name': company.name, 'code': 'R%03d' % cid, 'company_id': cid})
        pricelist = scoped['product.pricelist'].create({'name': company.name, 'company_id': cid, 'currency_id': company.currency_id.id})
        users = []
        for role in ('planner', 'approver', 'approver'):
            users.append(scoped['res.users'].create({'name': role, 'login': uuid.uuid4().hex,
                'company_id': cid, 'company_ids': [Command.set([cid])], 'group_ids': [Command.set([
                    env.ref('gt_stock_markdown_planner.group_markdown_' + role).id])]}))
        product = scoped['product.product'].create({'name': company.name, 'is_storable': True, 'list_price': 100,
            'standard_price': 60, 'taxes_id': [Command.clear()]})
        scoped['gt.markdown.policy'].create({'name': company.name, 'company_id': cid, 'active': True,
            'line_ids': [Command.create({'minimum_age_days': 0, 'suggested_discount_pct': 20, 'minimum_margin_pct': 25})]})
        scoped['stock.quant'].create({'product_id': product.id, 'location_id': warehouse.lot_stock_id.id,
            'quantity': 80, 'in_date': fields.Datetime.now() - timedelta(days=100)})
        ids, scan_ids = [], []
        for _ in range(0 if empty else (2 if second else 1)):
            scan = scoped['gt.markdown.scan.wizard'].with_user(users[0]).create({'company_id': cid,
                'warehouse_id': warehouse.id, 'pricelist_id': pricelist.id, 'product_ids': [Command.set(product.ids)]})
            scan.action_scan()
            scan.action_select_eligible()
            scan_ids.append(scan.id)
            c = scoped['gt.markdown.campaign'].with_user(users[0]).browse(scan.action_create_campaign()['res_id'])
            c.write({'date_start': fields.Datetime.now() + timedelta(days=2), 'date_end': fields.Datetime.now() + timedelta(days=4)})
            if submitted:
                c.action_submit()
            ids.append(c.id)
        cr.commit()  # Test harness only. Business models never commit.
        return dict(company=cid, campaigns=ids, scans=scan_ids, planner=users[0].id, reviewers=[u.id for u in users[1:]],
                    warehouse=warehouse.id, pricelist=pricelist.id, product=product.id)


@tagged('post_install', '-at_install')
class TestCampaignConcurrency(TransactionCase):
    def test_release_concurrent_same_product_added_to_campaign(self):
        """Two independent selected scans cannot add the same variant twice."""
        self.evidence_file = 'release/campaign-product-concurrency.json'
        f = committed_fixture(self.registry)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [f['company']]})
            campaign = env['gt.markdown.campaign'].browse(f['campaigns'][0])
            product = env['product.product'].create(dict(name='Release race shoes', is_storable=True,
                list_price=50, standard_price=25, taxes_id=[Command.clear()]))
            env['stock.quant'].create(dict(product_id=product.id,
                location_id=campaign.warehouse_id.lot_stock_id.id, quantity=100,
                in_date=fields.Datetime.now()-timedelta(days=100)))
            scans = []
            for _ in range(2):
                scan = env['gt.markdown.scan.wizard'].with_user(env['res.users'].browse(f['planner'])).create(dict(
                    company_id=f['company'], warehouse_id=campaign.warehouse_id.id,
                    pricelist_id=campaign.pricelist_id.id, product_ids=[Command.set(product.ids)]))
                scan._set_target(campaign.with_user(env['res.users'].browse(f['planner'])))
                scan.action_scan()
                scan.action_select_eligible()
                scans.append(scan.id)
            product_id = product.id
            cr.commit()
        results = self.race(f, [(f['planner'], 'gt.markdown.scan.wizard', sid,
                                'action_create_campaign', []) for sid in scans])
        self.assertEqual(sorted(r['result'] for r in results), ['blocked', 'success'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [f['company']]})
            campaign = env['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertEqual(len(campaign.line_ids.filtered(lambda line: line.product_id.id == product_id)), 1)
            self.assertEqual(len(campaign.audit_ids.filtered(lambda event:
                event.event_type == 'product_added' and event.affected_product_id.id == product_id)), 1)

    def test_p5_first_inventory_refresh_and_currency_change_serialize(self):
        """First analysis and company-currency reconfiguration cannot cross in flight."""
        self.evidence_file='phase5-currency-concurrency.json'
        f=committed_fixture(self.registry,empty=True)
        with self.registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[f['company']]})
            original=env['res.company'].browse(f['company']).currency_id.id
            alternative=env.ref('base.EUR').id if original!=env.ref('base.EUR').id else env.ref('base.USD').id
        filters=dict(company_id=f['company'],warehouse_id=f['warehouse'],pricelist_id=f['pricelist'],minimum_age_days=30)
        results=self.race(f,[(SUPERUSER_ID,'res.company',f['company'],'write',[{'currency_id':alternative}]),
            (f['planner'],'gt.markdown.dashboard',0,'refresh_inventory',[filters])])
        self.assertEqual(sorted(r['result'] for r in results),['blocked','success'])
        with self.registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[f['company']]})
            snapshots=env['gt.markdown.inventory.snapshot'].search([('company_id','=',f['company'])])
            company=env['res.company'].browse(f['company'])
            if snapshots:
                self.assertEqual(company.currency_id.id,original)
                self.assertEqual(sum(snapshots.line_ids.mapped('aging_cost_value')),4800)
            else:
                self.assertEqual(company.currency_id.id,alternative)

    def race(self, fixture, calls):
        self.assertTrue(self.env.cr.dbname.startswith('gt_markdown_p01_'), 'Concurrency fixtures require a dedicated test database.')
        barrier = threading.Barrier(2)
        def worker(call):
            uid, model, rid, action, args = call
            retries = 0
            for attempt in range(5):
                try:
                    with self.registry.cursor() as cr:
                        cr.execute('SET LOCAL lock_timeout = %s', ('15s',))
                        env = api.Environment(cr, uid, {'allowed_company_ids': [fixture['company']]})
                        record = env[model].browse(rid)
                        if model == 'gt.markdown.dashboard':
                            env['res.company'].browse(fixture['company']).read(['currency_id'])
                        else:
                            record.read(['id'])  # Establish both repeatable-read snapshots before lock acquisition.
                        if attempt == 0:
                            barrier.wait(timeout=20)
                        result = getattr(record, action)(*args)
                        env.flush_all()
                        cr.commit()
                        return {'result': 'success', 'action': action, 'retries': retries, 'return': result}
                except psycopg2.errors.SerializationFailure:
                    retries += 1
                except (UserError, ValidationError) as error:
                    return {'result': 'blocked', 'action': action, 'retries': retries, 'reason': str(error)}
            raise AssertionError('Serialization retry budget exhausted')
        # Registry.new holds its Python lock during post-install tests. Match the
        # supported HttpCase test technique; DB cursors remain genuinely separate.
        with patch.object(Registry, '_lock', DummyRLock()), ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(worker, calls))
        path = Path(__file__).resolve().parents[1] / ('.test/' + getattr(self, 'evidence_file', 'phase4-regression-phase3-concurrency.json'))
        evidence = json.loads(path.read_text()) if path.exists() else {}
        evidence[self._testMethodName] = results
        path.write_text(json.dumps(evidence, indent=2, default=str))
        return results

    def test_concurrent_duplicate_approval(self):
        """P3-T99: one approved event and exact approved revision under simultaneous requests."""
        f = committed_fixture(self.registry, submitted=True)
        calls = [(u, 'gt.markdown.campaign', f['campaigns'][0], 'action_approve', []) for u in f['reviewers']]
        results = self.race(f, calls)
        self.assertEqual(sorted(r['result'] for r in results), ['blocked', 'success'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            c = env['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertEqual(c.state, 'approved')
            self.assertEqual(len(c.audit_ids.filtered(lambda a: a.event_type == 'approved')), 1)
            self.assertEqual(c.approval_snapshot_id, c.submission_snapshot_id)

    def test_concurrent_approval_rejection(self):
        """P3-T100: one final decision; never both successful audit events."""
        f = committed_fixture(self.registry, submitted=True)
        results = self.race(f, [(f['reviewers'][0], 'gt.markdown.campaign', f['campaigns'][0], 'action_approve', []),
            (f['reviewers'][1], 'gt.markdown.campaign', f['campaigns'][0], 'action_reject', ['Concurrent rejection'])])
        self.assertEqual(sorted(r['result'] for r in results), ['blocked', 'success'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            c = env['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertIn(c.state, ('approved', 'rejected'))
            self.assertEqual(len(c.audit_ids.filtered(lambda a: a.event_type in ('approved', 'rejected'))), 1)

    def test_concurrent_conflicting_submissions(self):
        """P3-T101: two Draft campaigns, one winning submission, one retained Draft."""
        f = committed_fixture(self.registry, second=True)
        results = self.race(f, [(f['planner'], 'gt.markdown.campaign', cid, 'action_submit', []) for cid in f['campaigns']])
        self.assertEqual(sorted(r['result'] for r in results), ['blocked', 'success'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            campaigns = env['gt.markdown.campaign'].browse(f['campaigns'])
            self.assertEqual(sorted(campaigns.mapped('state')), ['draft', 'submitted'])
            self.assertEqual(len(campaigns.revision_ids), 1)

    def test_concurrent_scan_idempotency(self):
        """Repeated simultaneous scan requests return the same durable campaign."""
        f = committed_fixture(self.registry)
        results = self.race(f, [(f['planner'], 'gt.markdown.scan.wizard', f['scans'][0], 'action_create_campaign', [])] * 2)
        self.assertEqual([r['result'] for r in results], ['success', 'success'])
        self.assertEqual([r['return']['res_id'] for r in results], f['campaigns'] * 2)

    def test_concurrent_first_scan_application(self):
        """First application itself is idempotent across two independent requests."""
        f = committed_fixture(self.registry)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, f['planner'], {'allowed_company_ids': [f['company']]})
            old = env['gt.markdown.scan.wizard'].browse(f['scans'][0])
            scan = env['gt.markdown.scan.wizard'].create({'company_id': f['company'], 'warehouse_id': old.warehouse_id.id,
                'pricelist_id': old.pricelist_id.id, 'product_ids': [Command.set(old.product_ids.ids)]})
            scan.action_scan()
            scan.action_select_eligible()
            f['scans'] = scan.ids
            cr.commit()
        results = self.race(f, [(f['planner'], 'gt.markdown.scan.wizard', f['scans'][0], 'action_create_campaign', [])] * 2)
        self.assertEqual([r['result'] for r in results], ['success', 'success'])
        self.assertEqual(results[0]['return']['res_id'], results[1]['return']['res_id'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.assertEqual(env['gt.markdown.campaign'].search_count([('company_id', '=', f['company'])]), 2)

    def test_concurrent_duplicate_submission(self):
        f = committed_fixture(self.registry)
        results = self.race(f, [(f['planner'], 'gt.markdown.campaign', f['campaigns'][0], 'action_submit', [])] * 2)
        self.assertEqual(sorted(r['result'] for r in results), ['blocked', 'success'])
        with self.registry.cursor() as cr:
            c = api.Environment(cr, SUPERUSER_ID, {})['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertEqual(len(c.revision_ids), 1)
            self.assertEqual(len(c.workflow_activity_ids), 1)

    def test_concurrent_product_edit_and_submission(self):
        f = committed_fixture(self.registry)
        with self.registry.cursor() as cr:
            line_id = api.Environment(cr, SUPERUSER_ID, {})['gt.markdown.campaign'].browse(f['campaigns'][0]).line_ids.id
        self.race(f, [(f['planner'], 'gt.markdown.campaign.line', line_id, 'write', [{'proposed_discount_pct': 10}]),
            (f['planner'], 'gt.markdown.campaign', f['campaigns'][0], 'action_submit', [])])
        with self.registry.cursor() as cr:
            c = api.Environment(cr, SUPERUSER_ID, {})['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertEqual(c.state, 'submitted')
            self.assertEqual(c.line_ids.proposed_discount_pct, c.submission_snapshot_id.payload['lines'][0]['proposed_discount_pct'])

    def test_concurrent_edit_and_approval(self):
        f = committed_fixture(self.registry, submitted=True)
        results = self.race(f, [(f['planner'], 'gt.markdown.campaign', f['campaigns'][0], 'write', [{'name': 'Invalid submitted edit'}]),
            (f['reviewers'][0], 'gt.markdown.campaign', f['campaigns'][0], 'action_approve', [])])
        self.assertEqual([r['result'] for r in results], ['blocked', 'success'])

    def test_concurrent_approval_and_cancellation(self):
        f = committed_fixture(self.registry, submitted=True)
        self.race(f, [(f['reviewers'][0], 'gt.markdown.campaign', f['campaigns'][0], 'action_approve', []),
            (f['reviewers'][1], 'gt.markdown.campaign', f['campaigns'][0], 'action_cancel', ['Concurrent cancellation'])])
        with self.registry.cursor() as cr:
            c = api.Environment(cr, SUPERUSER_ID, {})['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertEqual(c.state, 'cancelled')
            self.assertFalse(c.approval_snapshot_id)
            self.assertEqual(len(c.audit_ids.filtered(lambda a: a.event_type == 'cancelled')), 1)
