import hashlib
from odoo import fields, models, _
from odoo.exceptions import ValidationError, UserError
from .scan import ScanWizard
from .campaign import CampaignLine, Immutable, canonical


class CampaignScan(models.TransientModel):
    _inherit = 'gt.markdown.scan.wizard'

    target_campaign_id = fields.Many2one('gt.markdown.campaign', readonly=True, ondelete='cascade')

    def _set_target(self, campaign):
        self._authorize()
        campaign._owner()
        super(ScanWizard, self).write({'target_campaign_id': campaign.id})

    def action_create_campaign(self):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._lock()
            proposals = self._validated_proposals()
            token = hashlib.sha256(canonical(dict(wizard=self.id, scan=fields.Datetime.to_string(self.scan_timestamp),
                scope=(self.company_id.id, self.warehouse_id.id, self.pricelist_id.id,
                    self.minimum_age_days, self.minimum_available_qty),
                selected=[{key: v[key] for key in ('product_id', 'proposed_discount_pct', 'source_basis_hash',
                    'estimated_unit_cost', 'original_unit_price', 'eligible_aging_qty', 'total_warehouse_available_qty',
                    'policy_id', 'policy_line_id', 'suggested_discount_pct', 'minimum_margin_pct', 'policy_threshold_days')}
                    for v in proposals])).encode()).hexdigest()
            campaigns = self.env['gt.markdown.campaign']
            previous = self.env['gt.markdown.scan.origin'].search([('token', '=', token)], limit=1).campaign_id
            if previous:
                return self._campaign_action(previous)
            campaign = self.target_campaign_id
            if campaign:
                campaign._lock()
                campaign._owner()
                if campaign.state != 'draft':
                    raise UserError(_('Only Draft campaigns can receive products.'))
                if (campaign.company_id, campaign.warehouse_id, campaign.pricelist_id) != (self.company_id, self.warehouse_id, self.pricelist_id):
                    raise ValidationError(_('Scanner scope must match the target campaign.'))
                if campaign.line_ids and (campaign.minimum_age_days != self.minimum_age_days or campaign.minimum_available_qty != self.minimum_available_qty):
                    raise ValidationError(_('Use the campaign age and quantity thresholds for additional products.'))
                duplicates = campaign.line_ids.product_id.filtered(lambda p: p.id in [v['product_id'] for v in proposals])
                if duplicates:
                    raise ValidationError(_('Products already present: %s', ', '.join(duplicates.mapped('display_name'))))
            else:
                campaign = campaigns.create(dict(name='Clearance — %s' % self.warehouse_id.name,
                    company_id=self.company_id.id, warehouse_id=self.warehouse_id.id, pricelist_id=self.pricelist_id.id))
                campaign._set({'origin_token': token})
            campaign._set(dict(minimum_age_days=self.minimum_age_days, minimum_available_qty=self.minimum_available_qty,
                scan_timestamp=self.scan_timestamp))
            lm = self.env['gt.markdown.campaign.line'].with_context({}, allowed_company_ids=campaign.company_id.ids)
            lines = super(CampaignLine, lm).create([dict(lm._values(v), campaign_id=campaign.id) for v in proposals])
            for line in lines:
                campaign._audit('product_added', product=line.product_id, after=line._payload())
            super(Immutable, self.env['gt.markdown.scan.origin'].sudo().with_context({})).create(dict(
                campaign_id=campaign.id, company_id=campaign.company_id.id, user_id=self.env.uid, token=token))
            return self._campaign_action(campaign)

    def _campaign_action(self, campaign):
        return {'type': 'ir.actions.act_window', 'res_model': campaign._name, 'res_id': campaign.id, 'view_mode': 'form', 'target': 'current'}
