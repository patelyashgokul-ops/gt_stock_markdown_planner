"""Uninstall is transactional: fail safely if native rule identity is inconsistent."""
from odoo.exceptions import UserError
from .models.pricing import PricelistItem, lock_pricelists


def uninstall_hook(env):
    publications = env['gt.markdown.publication'].sudo().search([])
    lock_pricelists(env, publications.pricelist_id.ids)
    rules = env['product.pricelist.item'].sudo().search([('gt_markdown_managed', '=', True)])
    verified = env['product.pricelist.item']
    for publication in publications:
        for line in publication.publication_line_ids:
            rule = line.generated_pricelist_item_id.exists()
            if not rule and publication.publication_status == 'cancelled':
                continue
            if publication._rule_errors(line):
                raise UserError('Uninstall blocked: review inconsistent markdown rules, then cancel offers before uninstalling Stock Markdown Planner.')
            verified |= rule
    if set(verified.ids) != set(rules.ids):
        raise UserError('Uninstall blocked: unverified managed pricing ownership requires authorized technical review.')
    super(PricelistItem, verified.sudo().with_context({})).unlink()
