from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError, UserError
from .calculation import financial


class PublishWizard(models.TransientModel):
    _name = 'gt.markdown.publish.wizard'
    _description = 'Review Approved Markdown Publication'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, readonly=True)
    company_id = fields.Many2one(related='campaign_id.company_id', store=True)
    approved_revision_id = fields.Many2one(related='campaign_id.approval_snapshot_id')
    warehouse_id = fields.Many2one(related='campaign_id.warehouse_id')
    pricelist_id = fields.Many2one(related='campaign_id.pricelist_id')
    date_start = fields.Datetime(related='campaign_id.date_start')
    date_end = fields.Datetime(related='campaign_id.date_end')
    product_count = fields.Integer(related='campaign_id.total_product_count')
    estimated_cost = fields.Float(related='campaign_id.total_inventory_cost')
    estimated_revenue = fields.Float(related='campaign_id.total_estimated_clearance_revenue')
    estimated_profit = fields.Float(related='campaign_id.total_estimated_gross_profit')
    acknowledged = fields.Boolean()
    validation_report = fields.Text(readonly=True)
    conflict_count = fields.Integer(readonly=True)
    conflicting_rule_ids = fields.Many2many('product.pricelist.item', readonly=True, string='Conflicting Native Rules')
    margin_violation_count = fields.Integer(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any(set(v) - {'campaign_id', 'acknowledged'} for v in vals_list):
            raise AccessError(_('Validation results are server-controlled.'))
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        records = super(PublishWizard, clean).create(vals_list)
        records.campaign_id._role('approver')
        return records

    def write(self, vals):
        if set(vals) - {'acknowledged'}:
            raise AccessError(_('Publication review identity and results cannot be edited.'))
        self._authorize()
        return super().write(vals)

    def _authorize(self):
        self.ensure_one()
        self.check_access('read')
        if self.create_uid != self.env.user:
            raise AccessError(_('This review belongs to another user.'))
        self.campaign_id._role('approver')

    def action_validate(self):
        self._authorize()
        c = self.campaign_id
        conflicts = c._native_conflicts()
        try:
            with self.env.cr.savepoint():
                c._publication_preflight()
            report = _('Valid approved offer. Final publication repeats all checks.')
        except (ValidationError, UserError) as exc:
            report = str(exc)
        margin_count = 0
        try:
            current = c._current()
            for line in c.line_ids:
                data = current.get(line.product_id.id)
                if data:
                    values, errors = financial(data['original_unit_price'], data['estimated_unit_cost'],
                        line.proposed_discount_pct, max(line.minimum_margin_pct, data['minimum_margin_pct']),
                        data['eligible_aging_qty'], c.currency_id)
                    margin_count += bool(values and line.proposed_unit_price < values['minimum_allowed_price'])
        except (ValidationError, UserError):
            pass  # The authoritative validation report already explains unsupported scope.
        super(PublishWizard, self).write({'validation_report': report, 'conflict_count': len(conflicts),
            'margin_violation_count': margin_count,
            'conflicting_rule_ids': [(6, 0, c._native_conflicts(return_rules=True).ids)]})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'new'}

    def action_publish(self):
        self._authorize()
        if not self.acknowledged:
            raise ValidationError(_('Acknowledge the pricelist scope before publishing.'))
        self.campaign_id.action_publish()
        return {'type': 'ir.actions.act_window_close'}


class CancelWizard(models.TransientModel):
    _name = 'gt.markdown.cancel.wizard'
    _description = 'Cancel Published Markdown Offer'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, readonly=True)
    company_id = fields.Many2one(related='campaign_id.company_id', store=True)
    publication_ids = fields.One2many(related='campaign_id.publication_ids')
    pricelist_id = fields.Many2one(related='campaign_id.pricelist_id')
    state = fields.Selection(related='campaign_id.state')
    product_count = fields.Integer(related='campaign_id.total_product_count')
    date_start = fields.Datetime(related='campaign_id.date_start')
    date_end = fields.Datetime(related='campaign_id.date_end')
    reason = fields.Text(required=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any(set(v) - {'campaign_id', 'reason'} for v in vals_list):
            raise AccessError(_('Cancellation identity is server-controlled.'))
        vals_list = [dict(v, campaign_id=v.get('campaign_id') or self.env.context.get('default_campaign_id')) for v in vals_list]
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        records = super(CancelWizard, clean).create(vals_list)
        records.campaign_id._role('approver')
        return records

    def write(self, vals):
        if set(vals) - {'reason'}:
            raise AccessError(_('Cancellation campaign cannot change.'))
        return super().write(vals)

    def action_confirm(self):
        self.ensure_one()
        self.check_access('read')
        if self.create_uid != self.env.user:
            raise AccessError(_('This cancellation belongs to another user.'))
        result = self.campaign_id.action_cancel_published(self.reason)
        return result if isinstance(result, dict) else {'type': 'ir.actions.act_window_close'}
