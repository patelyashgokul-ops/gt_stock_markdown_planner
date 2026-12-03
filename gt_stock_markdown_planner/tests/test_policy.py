from odoo.tests import TransactionCase, tagged
from odoo import Command, api, SUPERUSER_ID
from psycopg2 import IntegrityError
import threading
import uuid
from odoo.exceptions import ValidationError, AccessError, UserError

from .common import MarkdownCase

@tagged('post_install', '-at_install')
class TestPolicy(MarkdownCase):
    def test_valid_and_boundaries(self):
        p = self.policy(line_ids=[Command.create({'minimum_age_days': a}) for a in (0,31,61)])
        for age, expected in self.AGE_BOUNDARIES:
            self.assertEqual(p._resolve_rule(age).minimum_age_days, expected)
        p.active = False
        self.assertFalse(p._resolve_rule(31))
        p.active = True
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.line_ids.filtered(lambda r: r.minimum_age_days == 0).unlink()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.write({'line_ids': [Command.clear()]})

    def test_invalid_numbers(self):
        for values in [{'minimum_age_days': -1}, {'minimum_age_days': 1.5},
                       {'suggested_discount_pct': -1}, {'suggested_discount_pct': 100},
                       {'minimum_margin_pct': -1}, {'minimum_margin_pct': 100},
                       {'suggested_discount_pct': float('nan')}, {'minimum_margin_pct': float('inf')}]:
            with self.subTest(values=values), self.assertRaises(ValidationError), self.cr.savepoint():
                self.policy(line_ids=[Command.create(values)])

    def test_incomplete(self):
        for lines in ([], [Command.create({'minimum_age_days': 31})]):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.policy(line_ids=lines)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.Policy.with_context(skip_validation=True, markdown_policy_nested=True).create(
                {'name':'RPC bypass attempt','active':True})
        p = self.policy(active=False, line_ids=[])
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.active = True

    def test_resolution(self):
        self.assertFalse(self.Policy._resolve_policy(self.env.company, self.child))
        fallback = self.policy()
        self.assertEqual(self.Policy._resolve_policy(self.env.company, self.child), fallback)
        parent = self.policy(category_id=self.root.id)
        self.assertEqual(self.Policy._resolve_policy(self.env.company, self.child), parent)
        exact = self.policy(category_id=self.child.id)
        self.assertEqual(self.Policy._resolve_policy(self.env.company, self.child), exact)
        exact.active = False
        self.assertEqual(self.Policy._resolve_policy(self.env.company, self.child), parent)

    def test_security(self):
        p = self.policy()
        for role in ('viewer', 'planner', 'approver', 'admin'):
            user = self.make_user(role)
            scoped = p.with_user(user)
            self.assertEqual(scoped.name, p.name)
            if role == 'admin':
                scoped.write({'description': 'Allowed'})
                self.Policy.with_user(user).create({'name':'Admin draft','active':False})
                with self.assertRaises(AccessError), self.cr.savepoint():
                    self.Policy.with_user(user).create({'name':'Forbidden company','company_id':self.other.id})
            else:
                with self.assertRaises(AccessError), self.cr.savepoint():
                    scoped.write({'name': 'Denied'})
            foreign = self.Policy.with_company(self.other).create({'name':'Foreign', 'active':False})
            with self.assertRaises(AccessError), self.cr.savepoint():
                foreign.with_user(user).read(['name'])
            with self.assertRaises(AccessError), self.cr.savepoint():
                foreign.with_user(user).write({'description':'Denied'})

    def test_company_and_direct_orm(self):
        p = self.policy()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.line_ids.write({'company_id': self.other.id})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.company_id = self.other
        with self.assertRaises(ValidationError), self.cr.savepoint():
            p.line_ids.create({'policy_id':p.id, 'minimum_age_days':-1})

    def test_metadata_and_views(self):
        module = self.env['ir.module.module'].search([('name','=','gt_stock_markdown_planner')])
        self.assertEqual(module.license, 'OPL-1')
        for name in ('policy_form','policy_list','policy_search','menu_policies'):
            self.assertTrue(self.env.ref('gt_stock_markdown_planner.'+name))
        demo = self.env.ref('gt_stock_markdown_planner.demo_policy', raise_if_not_found=False)
        self.assertEqual(bool(demo), bool(module.demo))
        if demo:
            self.assertFalse(demo.active)

    def test_uniqueness(self):
        p = self.policy()
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.policy()
            self.env.flush_all()
        self.policy(category_id=self.root.id)
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.policy(category_id=self.root.id)
            self.env.flush_all()
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            p.line_ids.create({'policy_id':p.id, 'minimum_age_days':0})
            self.env.flush_all()

    def test_concurrent_uniqueness(self):
        # Independent transactions against the dedicated test database main company.
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            cid = env.ref('base.main_company').id
            cr.commit()
        started = threading.Event()
        results = []
        contender_cursor = self.registry.cursor()
        contender_env = api.Environment(contender_cursor, SUPERUSER_ID, {'allowed_company_ids':[cid]})
        def contender():
            try:
                with contender_cursor as cr:
                    env = contender_env
                    started.set()
                    env['gt.markdown.policy'].create({'name':'Contender','company_id':cid,'active':True,
                        'line_ids':[Command.create({'minimum_age_days':0})]})
                    cr.commit()
                    results.append('unexpected success')
            except IntegrityError:
                results.append('blocked')
            except Exception as exc:
                results.append(repr(exc))
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[cid]})
            winner = env['gt.markdown.policy'].create({'name':'Winner','company_id':cid,'active':True,
                'line_ids':[Command.create({'minimum_age_days':0})]})
            env.flush_all()
            thread = threading.Thread(target=contender)
            thread.start()
            self.assertTrue(started.wait(10))
            cr.commit()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, ['blocked'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[cid]})
            env['gt.markdown.policy'].search([('company_id','=',cid)]).write({'active':False})
            cr.commit()

    def test_category_company(self):
        foreign = self.env['product.category'].create({'name':'Foreign category','company_id':self.other.id})
        with self.assertRaises(UserError), self.cr.savepoint():
            self.policy(category_id=foreign.id)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.Policy._resolve_policy(self.env.company, foreign)

    def test_valid_transactional_rule_replacement(self):
        p = self.policy()
        old = p.line_ids.id
        p.write({'line_ids':[Command.delete(old), Command.create({'minimum_age_days':0,'minimum_margin_pct':20})]})
        self.assertEqual(p.line_ids.minimum_margin_pct,20)

    def test_demo_loader_inactive(self):
        from odoo.tools.convert import convert_file
        if not self.env.ref('gt_stock_markdown_planner.demo_policy', raise_if_not_found=False):
            convert_file(self.env, 'gt_stock_markdown_planner', 'demo/policies.xml', {}, mode='init')
        demo = self.env.ref('gt_stock_markdown_planner.demo_policy')
        self.assertFalse(demo.active)
        self.assertEqual(demo.line_ids.mapped('minimum_age_days'), [0,31,61,91,181,366])

    def test_nested_rule_move_preserves_source_policy(self):
        source = self.policy(category_id=self.root.id)
        target = self.policy(category_id=self.child.id)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            target.write({'line_ids': [Command.delete(target.line_ids.id), Command.link(source.line_ids.id)]})
        self.assertEqual(source.line_ids.minimum_age_days, 0)
        self.assertEqual(target.line_ids.minimum_age_days, 0)
