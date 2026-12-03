import math
from contextvars import ContextVar
from contextlib import contextmanager
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError, AccessError, UserError
from odoo.tools import SQL

# Python-only nesting state: RPC context cannot bypass final validation.
_pending = ContextVar('markdown_policy_pending', default=None)


@contextmanager
def _definition_batch(env):
    pending = _pending.get()
    if pending is not None:
        yield pending
        return
    token = _pending.set(set())
    try:
        yield _pending.get()
        env['gt.markdown.policy'].browse(sorted(_pending.get()))._validate_definition()
    finally:
        _pending.reset(token)


class Policy(models.Model):
    _name = 'gt.markdown.policy'
    _description = 'Markdown Policy'
    _order = 'company_id, name, id'
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=False, help='Activate only after adding an age-zero rule.')
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    category_id = fields.Many2one('product.category', check_company=True, index=True, help='Empty means company fallback.')
    description = fields.Text()
    line_ids = fields.One2many('gt.markdown.policy.line', 'policy_id', string='Age Rules', copy=True)
    _active_category = models.UniqueIndex('(company_id, category_id) WHERE active AND category_id IS NOT NULL')
    _active_fallback = models.UniqueIndex('(company_id) WHERE active AND category_id IS NULL')

    def _scope(self, company_ids=None):
        allowed = self.env.companies.ids
        ids = company_ids if company_ids is not None else self.company_id.ids
        if any(cid not in allowed for cid in ids):
            raise AccessError(_('The policy company must be an allowed company.'))

    def _lock(self):
        self.check_access('write')
        self._scope()
        if self.ids:
            self.env.cr.execute(SQL('SELECT id FROM gt_markdown_policy WHERE id IN %s ORDER BY id FOR UPDATE', tuple(self.ids)))
            self.invalidate_recordset(['line_ids'])

    def _validate_definition(self):
        for policy in self:
            if policy.active and not any(line.minimum_age_days == 0 for line in policy.line_ids):
                raise ValidationError(_('An active policy requires an age-zero rule.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._scope([v.get('company_id', self.env.company.id) for v in vals_list])
        with _definition_batch(self.env) as pending:
            records = super().create(vals_list)
            pending.update(records.ids)
        return records

    def write(self, vals):
        self._lock()
        if 'company_id' in vals:
            self._scope([vals['company_id']])
            if any(p.company_id.id != vals['company_id'] for p in self):
                raise ValidationError(_('Policy company cannot change; archive and create another policy.'))
        with _definition_batch(self.env) as pending:
            result = super().write(vals)
            pending.update(self.ids)
        return result

    def unlink(self):
        self.check_access('unlink')
        self._scope()
        raise UserError(_('Archive policies to preserve historical references.'))

    @api.model
    def _resolve_policy(self, company, category):
        company.ensure_one()
        company.check_access('read')
        self._scope(company.ids)
        if category:
            category.ensure_one()
            category.check_access('read')
            if category.company_id and category.company_id != company:
                raise ValidationError(_('Category must be shared or belong to the policy company.'))
        # parent_path avoids a search per ancestor.
        ancestors = [int(x) for x in (category.parent_path or '').split('/') if x] if category else []
        policies = self.search([('active', '=', True), ('company_id', '=', company.id),
                                ('category_id', 'in', ancestors + [False])])
        by_category = {p.category_id.id: p for p in policies}
        for cid in reversed(ancestors):
            if cid in by_category:
                return by_category[cid]
        return by_category.get(False, self.browse())

    def _resolve_rule(self, age_days):
        self.ensure_one()
        self.check_access('read')
        self._scope()
        if isinstance(age_days, bool) or not isinstance(age_days, (int, float)) or not math.isfinite(age_days) or age_days < 0:
            raise ValidationError(_('Stock age must be finite and non-negative.'))
        self._validate_definition()
        if not self.active:
            return self.env['gt.markdown.policy.line']
        return self.line_ids.filtered(lambda r: r.minimum_age_days <= age_days).sorted(
            key=lambda r: (r.minimum_age_days, r.id), reverse=True)[:1]


class PolicyLine(models.Model):
    _name = 'gt.markdown.policy.line'
    _description = 'Markdown Policy Age Rule'
    _order = 'minimum_age_days, sequence, id'
    _check_company_auto = True
    _rec_name = 'minimum_age_days'

    policy_id = fields.Many2one('gt.markdown.policy', required=True, ondelete='cascade', check_company=True, index=True)
    company_id = fields.Many2one(related='policy_id.company_id', store=True, index=True)
    sequence = fields.Integer(default=10)
    minimum_age_days = fields.Integer(required=True, default=0)
    suggested_discount_pct = fields.Float(required=True, default=0)
    minimum_margin_pct = fields.Float(required=True, default=25)
    notes = fields.Text()
    _age_unique = models.Constraint('UNIQUE(policy_id, minimum_age_days)', 'Age thresholds must be unique within a policy.')
    _age_nonnegative = models.Constraint('CHECK(minimum_age_days >= 0)', 'Age must be non-negative.')
    _discount_range = models.Constraint('CHECK(suggested_discount_pct >= 0 AND suggested_discount_pct < 100)', 'Discount must be at least zero and below 100%.')
    _margin_range = models.Constraint('CHECK(minimum_margin_pct >= 0 AND minimum_margin_pct < 100)', 'Margin must be at least zero and below 100%.')

    @api.model
    def _validate_values(self, vals):
        if 'company_id' in vals:
            raise ValidationError(_('Rule company is derived from its policy.'))
        age = vals.get('minimum_age_days', 0)
        if isinstance(age, bool) or not isinstance(age, int) or age < 0:
            raise ValidationError(_('Age must be a non-negative integer.'))
        for field in ('suggested_discount_pct', 'minimum_margin_pct'):
            value = vals.get(field, 0)
            if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value < 100:
                raise ValidationError(_('Discount and margin must be finite, at least zero and below 100%.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._validate_values(vals)
        parents = self.env['gt.markdown.policy'].browse([v['policy_id'] for v in vals_list])
        parents._lock()
        with _definition_batch(self.env) as pending:
            result = super().create(vals_list)
            pending.update(parents.ids)
        return result

    def write(self, vals):
        self._validate_values(vals)
        parents = self.policy_id | self.env['gt.markdown.policy'].browse(vals.get('policy_id', []))
        parents._lock()
        with _definition_batch(self.env) as pending:
            result = super().write(vals)
            pending.update(parents.ids)
        return result

    def unlink(self):
        parents = self.policy_id
        parents._lock()
        with _definition_batch(self.env) as pending:
            result = super().unlink()
            pending.update(parents.ids)
        return result

