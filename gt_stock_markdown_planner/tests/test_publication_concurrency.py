import json
from odoo import api, SUPERUSER_ID
from odoo.tests import tagged
from unittest.mock import patch
from .test_campaign_concurrency import TestCampaignConcurrency, committed_fixture


@tagged('post_install', '-at_install')
class TestPublicationConcurrency(TestCampaignConcurrency):
    evidence_file = 'phase4-concurrency.json'

    def approved_fixture(self):
        f = committed_fixture(self.registry, submitted=True)
        with self.registry.cursor() as cr:
            env=api.Environment(cr,f['reviewers'][0],{'allowed_company_ids':[f['company']]})
            env['gt.markdown.campaign'].browse(f['campaigns'][0]).action_approve()
            cr.commit()
        return f

    def check_result(self,f):
        with self.registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[f['company']]})
            c=env['gt.markdown.campaign'].browse(f['campaigns'][0])
            self.assertLessEqual(len(c.publication_ids),1)
            self.assertLessEqual(len(c.audit_ids.filtered(lambda a:a.event_type=='publication_completed')),1)
            if c.state=='scheduled':
                self.assertEqual(len(c.publication_ids.publication_line_ids.generated_pricelist_item_id),1)
            elif c.state=='cancelled':
                self.assertFalse(c.publication_ids.publication_line_ids.generated_pricelist_item_id)
            return c.state

    def test_p4_concurrent_duplicate_publication(self):
        """P4-T89: independent connections, a single successful publication."""
        f=self.approved_fixture()
        result=self.race(f,[(u,'gt.markdown.campaign',f['campaigns'][0],'action_publish',[]) for u in f['reviewers']])
        self.assertEqual(sorted(r['result'] for r in result),['blocked','success'])
        self.assertEqual(self.check_result(f),'scheduled')

    def test_p4_concurrent_publication_withdrawal(self):
        """P4-T91: publication and approval withdrawal have a serial result."""
        f=self.approved_fixture()
        self.race(f,[(f['reviewers'][0],'gt.markdown.campaign',f['campaigns'][0],'action_publish',[]),
                     (f['reviewers'][1],'gt.markdown.campaign',f['campaigns'][0],'action_withdraw_approval',['Concurrent approval withdrawal'])])
        self.assertIn(self.check_result(f),['draft','scheduled'])

    def test_p4_concurrent_native_creation(self):
        """P4-T92: ordinary native editors participate in the same pricelist lock."""
        f=self.approved_fixture()
        with self.registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[f['company']]})
            c=env['gt.markdown.campaign'].browse(f['campaigns'][0])
            vals=dict(pricelist_id=c.pricelist_id.id,applied_on='3_global',compute_price='fixed',fixed_price=1)
        result=self.race(f,[(f['reviewers'][0],'gt.markdown.campaign',f['campaigns'][0],'action_publish',[]),
                           (SUPERUSER_ID,'product.pricelist.item',0,'create',[vals])])
        self.assertEqual(sorted(r['result'] for r in result),['blocked','success'])
        self.assertIn(self.check_result(f),['approved','scheduled'])

    def test_p4_concurrent_publish_cancel(self):
        """P4-T93: cancellation cannot leave half-published owned rules."""
        f=self.approved_fixture()
        self.race(f,[(f['reviewers'][0],'gt.markdown.campaign',f['campaigns'][0],'action_publish',[]),
                     (f['reviewers'][1],'gt.markdown.campaign',f['campaigns'][0],'action_cancel_published',['Concurrent cancellation request'])])
        self.assertIn(self.check_result(f),['scheduled','cancelled'])

    def test_p4_concurrent_overlapping_approved_campaigns(self):
        """P4-T90: even externally admitted competing approvals cannot both publish."""
        f=committed_fixture(self.registry,second=True)
        with self.registry.cursor() as cr:
            env=api.Environment(cr,f['planner'],{'allowed_company_ids':[f['company']]})
            campaigns=env['gt.markdown.campaign'].browse(f['campaigns'])
            # Simulate legacy/external competing approvals, retaining valid snapshots.
            # The normal Phase 3 gate already prevents this precondition.
            with patch.object(type(campaigns),'_conflicts',return_value=None):
                for c in campaigns:
                    c.action_submit()
                    c.with_user(env['res.users'].browse(f['reviewers'][0])).action_approve()
            cr.commit()
        results=self.race(f,[(f['reviewers'][0],'gt.markdown.campaign',cid,'action_publish',[]) for cid in f['campaigns']])
        self.assertTrue(all(r['result']=='blocked' for r in results))
        with self.registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[f['company']]})
            self.assertFalse(env['gt.markdown.publication'].search([('campaign_id','in',f['campaigns'])]))
