from odoo.tests import TransactionCase
from odoo import Command

class MarkdownCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Policy = cls.env['gt.markdown.policy']
        cls.other = cls.env['res.company'].create({'name': 'Markdown isolated company'})
        cls.root = cls.env['product.category'].create({'name': 'Markdown Root'})
        cls.child = cls.env['product.category'].create({'name': 'Markdown Child', 'parent_id': cls.root.id})

    def policy(self, **vals):
        values = {'name': 'Test Policy', 'active': True, 'line_ids': [Command.create({'minimum_age_days': 0})]}
        values.update(vals)
        return self.Policy.create(values)

