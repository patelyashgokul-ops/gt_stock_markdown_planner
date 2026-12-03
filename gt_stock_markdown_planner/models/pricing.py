"""Native rule ownership and serialization. No client context grants authority."""
from datetime import timezone
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL


def overlaps(a, b, c, d):
    # Native _get_applicable_rules_domain uses <= start and >= end (both inclusive).
    a, b, c, d = [v.astimezone(timezone.utc).replace(tzinfo=None) if v and v.tzinfo else v for v in (a, b, c, d)]
    return (not b or not c or c <= b) and (not d or not a or a <= d)


def applies(item, product):
    return (item.applied_on == '3_global'
        or item.applied_on == '0_product_variant' and item.product_id == product
        or item.applied_on == '1_product' and item.product_tmpl_id == product.product_tmpl_id
        or item.applied_on == '2_product_category' and bool(product.categ_id.parent_path)
        and str(item.categ_id.id) in product.categ_id.parent_path.strip('/').split('/'))


def lock_pricelists(env, ids):
    # UPDATE, rather than advisory lock alone, forces stale REPEATABLE READ snapshots
    # to raise SerializationFailure; Odoo's service retries the whole request.
    for pid in sorted(set(ids)):
        env.cr.execute(SQL('UPDATE product_pricelist SET gt_markdown_lock_version = '
                           'COALESCE(gt_markdown_lock_version, 0) + 1 WHERE id = %s', pid))


OWNERSHIP = {'gt_markdown_managed', 'gt_markdown_campaign_id', 'gt_markdown_publication_id',
             'gt_markdown_publication_line_id', 'gt_markdown_reference'}


class PricelistItem(models.Model):
    _inherit = 'product.pricelist.item'

    gt_markdown_managed = fields.Boolean(string='Managed by Stock Markdown Planner', readonly=True, copy=False, index=True)
    gt_markdown_campaign_id = fields.Many2one('gt.markdown.campaign', string='Markdown Campaign', readonly=True, copy=False, ondelete='restrict', groups='gt_stock_markdown_planner.group_markdown_viewer')
    gt_markdown_publication_id = fields.Many2one('gt.markdown.publication', string='Publication', readonly=True, copy=False, ondelete='restrict', index=True, groups='gt_stock_markdown_planner.group_markdown_viewer')
    gt_markdown_publication_line_id = fields.Many2one('gt.markdown.publication.line', string='Publication Product', readonly=True, copy=False, ondelete='restrict', index=True, groups='gt_stock_markdown_planner.group_markdown_viewer')
    gt_markdown_reference = fields.Char(string='Publication Reference', readonly=True, copy=False, groups='gt_stock_markdown_planner.group_markdown_viewer')
    _markdown_line_unique = models.Constraint('UNIQUE(gt_markdown_publication_line_id)', 'One generated rule per publication product.')

    def _check_markdown_conflicts(self):
        # Deliberately elevated read: native editors need not read confidential campaigns.
        # Errors reveal no campaign or product financial values.
        lines = self.env['gt.markdown.publication.line'].sudo().search([
            ('publication_id.pricelist_id', 'in', self.pricelist_id.ids),
            ('publication_id.publication_status', 'in', ['scheduled', 'active'])])
        for item in self:
            for line in lines:
                p = line.publication_id
                if p.pricelist_id == item.pricelist_id and applies(item, line.product_id) and overlaps(
                        item.date_start, item.date_end, p.approved_date_start, p.approved_date_end):
                    raise ValidationError(_('Native pricing conflict with a protected markdown offer. Use the markdown workflow to cancel or revise the offer.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(OWNERSHIP.intersection(v) for v in vals_list) or any(self.env.context.get('default_' + k) for k in OWNERSHIP):
            raise AccessError(_('Markdown rule ownership is server-controlled.'))
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_gt_markdown_')})
        with self.env.cr.savepoint():
            ids = [v.get('pricelist_id') or clean.default_get(['pricelist_id']).get('pricelist_id') for v in vals_list]
            lock_pricelists(self.env, [i for i in ids if i])
            records = super(PricelistItem, clean).create(vals_list)
            records._check_markdown_conflicts()
            return records

    def write(self, vals):
        if OWNERSHIP.intersection(vals) or self.sudo().filtered('gt_markdown_managed'):
            raise AccessError(_('Managed prices must be cancelled or revised through Stock Markdown Planner.'))
        with self.env.cr.savepoint():
            lock_pricelists(self.env, self.pricelist_id.ids + ([vals['pricelist_id']] if vals.get('pricelist_id') else []))
            result = super().write(vals)
            self._check_markdown_conflicts()
            return result

    def unlink(self):
        if self.sudo().filtered('gt_markdown_managed'):
            raise AccessError(_('Managed rules can only be removed by authorized offer cancellation.'))
        lock_pricelists(self.env, self.pricelist_id.ids)
        return super().unlink()

    def copy(self, default=None):
        if self.sudo().filtered('gt_markdown_managed'):
            raise AccessError(_('Managed rules cannot be duplicated.'))
        return super().copy(default)


class Pricelist(models.Model):
    _inherit = 'product.pricelist'
    gt_markdown_lock_version = fields.Integer(default=0, readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        if any('gt_markdown_lock_version' in v for v in vals_list) or self.env.context.get('default_gt_markdown_lock_version'):
            raise AccessError(_('Internal transaction counter.'))
        return super(Pricelist, self.with_context({k: v for k, v in self.env.context.items()
            if k != 'default_gt_markdown_lock_version'})).create(vals_list)

    def _protect_markdown_configuration(self):
        if self.env['gt.markdown.publication'].sudo().search_count([
                ('pricelist_id', 'in', self.ids), ('publication_status', 'in', ['scheduled', 'active'])]):
            raise ValidationError(_('Cancel dependent markdown offers before changing or deleting this pricelist configuration.'))

    def write(self, vals):
        if 'gt_markdown_lock_version' in vals:
            raise AccessError(_('Internal transaction counter.'))
        if {'company_id', 'currency_id', 'active'} & vals.keys():
            lock_pricelists(self.env, self.ids)
            changed = self.filtered(lambda record: any(
                (record[key].id if record._fields[key].type == 'many2one' else record[key]) != value
                for key, value in vals.items() if key in {'company_id', 'currency_id', 'active'}))
            changed._protect_markdown_configuration()
        return super().write(vals)

    def unlink(self):
        lock_pricelists(self.env, self.ids)
        self._protect_markdown_configuration()
        return super().unlink()
