from odoo.tests import TransactionCase
from odoo import Command

class MarkdownCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Publication uses the native Pricelists feature. This also prevents stock
        # settings from legitimately archiving pricelists during warehouse setup.
        cls.env.ref('base.group_user').write({'implied_ids': [Command.link(cls.env.ref('product.group_product_pricelist').id)]})
        cls.Policy = cls.env['gt.markdown.policy']
        cls.other = cls.env['res.company'].create({'name': 'Markdown isolated company'})
        cls.root = cls.env['product.category'].create({'name': 'Markdown Root'})
        cls.child = cls.env['product.category'].create({'name': 'Markdown Child', 'parent_id': cls.root.id})

    def policy(self, **vals):
        values = {'name': 'Test Policy', 'active': True, 'line_ids': [Command.create({'minimum_age_days': 0})]}
        values.update(vals)
        return self.Policy.create(values)


    AGE_BOUNDARIES = ((0, 0), (30, 0), (31, 31), (60, 31), (61, 61), (999, 61))

    def rule_values(self, age=0, discount=0, margin=25):
        return {'minimum_age_days': age, 'suggested_discount_pct': discount,
                'minimum_margin_pct': margin}

    def make_user(self, role):
        return self.env['res.users'].create({
            'name': role, 'login': 'markdown_' + role,
            'company_id': self.env.company.id,
            'company_ids': [Command.set(self.env.company.ids)],
            'group_ids': [Command.set([self.env.ref(
                'gt_stock_markdown_planner.group_markdown_' + role).id])],
        })
