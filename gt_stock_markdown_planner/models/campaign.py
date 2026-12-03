"""Persistent proposals. All privileged writes are Python-private, never context-enabled."""
import hashlib
import json
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tools import SQL, float_compare, float_round
from .calculation import financial, finite, STATUSES
from .scan import MONEY, FINANCIAL, BASIS

PREFIX = 'gt_stock_markdown_planner.'
STATES = [(s, s.title()) for s in ('draft', 'submitted', 'approved', 'rejected', 'scheduled', 'active', 'expired', 'cancelled')]
EDITABLE = {'name', 'campaign_objective', 'description', 'planner_id', 'date_start', 'date_end'}
SCOPE = {'company_id', 'warehouse_id', 'pricelist_id'}
QUANTITIES = ('eligible_aging_qty', 'total_warehouse_available_qty', 'unknown_age_qty')
MEASURES = QUANTITIES + ('oldest_estimated_age_days', 'weighted_average_age_days', 'policy_threshold_days',
    'suggested_discount_pct', 'minimum_margin_pct', 'proposed_discount_pct') + MONEY + FINANCIAL
MEASURES = tuple(dict.fromkeys(MEASURES))
SUMMARY = {'total_inventory_cost': 'inventory_cost_value', 'total_original_retail_value': 'original_stock_retail_value',
    'total_estimated_clearance_revenue': 'estimated_clearance_revenue', 'total_estimated_gross_profit': 'estimated_gross_profit',
    'total_estimated_markdown_value': 'estimated_markdown_value'}
COMPARE = QUANTITIES + ('estimated_unit_cost', 'original_unit_price', 'policy_id', 'policy_line_id',
    'minimum_margin_pct', 'suggested_discount_pct', 'policy_threshold_days', 'uom_id', 'category_id',
    'currency_rounding', 'source_exception_code', 'source_basis_hash')


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


class CompanyGate(models.Model):
    _name = 'gt.markdown.company.gate'
    _description = 'Internal Markdown Transaction Gate'
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict')
    counter = fields.Integer(default=0)
    _unique_company = models.Constraint('UNIQUE(company_id)', 'One gate per company.')


class Campaign(models.Model):
    _name = 'gt.markdown.campaign'
    _description = 'Markdown Campaign'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True, tracking=True)
    reference = fields.Char(required=True, readonly=True, copy=False, index=True, default='New')
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    currency_id = fields.Many2one('res.currency', required=True, readonly=True, default=lambda s: s.env.company.currency_id)
    currency_rounding = fields.Float(required=True, readonly=True, digits=(16, 8), default=lambda s: s.env.company.currency_id.rounding)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    pricelist_id = fields.Many2one('product.pricelist', required=True, check_company=True)
    planner_id = fields.Many2one('res.users', required=True, default=lambda s: s.env.user)
    responsible_user_id = fields.Many2one(related='planner_id', string='Responsible Planner', readonly=True)
    creator_id = fields.Many2one('res.users', required=True, readonly=True, ondelete='restrict', default=lambda s: s.env.user)
    campaign_objective = fields.Char()
    description = fields.Html()
    scan_timestamp = fields.Datetime(readonly=True)
    minimum_age_days = fields.Integer(default=30, readonly=True)
    minimum_available_qty = fields.Float(default=1, readonly=True)
    date_start = fields.Datetime(tracking=True, help='Future offer start, displayed in your timezone; stored in UTC. Approval does not activate pricing.')
    date_end = fields.Datetime(tracking=True)
    state = fields.Selection(STATES, default='draft', readonly=True, tracking=True, index=True, copy=False)
    line_ids = fields.One2many('gt.markdown.campaign.line', 'campaign_id', copy=False)
    submission_revision = fields.Integer(default=0, readonly=True, copy=False)
    submission_date = fields.Datetime(readonly=True)
    submitted_by_id = fields.Many2one('res.users', readonly=True)
    approval_date = fields.Datetime(readonly=True)
    approved_by_id = fields.Many2one('res.users', readonly=True)
    rejection_date = fields.Datetime(readonly=True)
    rejected_by_id = fields.Many2one('res.users', readonly=True)
    rejection_reason = fields.Text(readonly=True)
    cancellation_date = fields.Datetime(readonly=True)
    cancelled_by_id = fields.Many2one('res.users', readonly=True)
    cancellation_reason = fields.Text(readonly=True)
    submission_snapshot_id = fields.Many2one('gt.markdown.campaign.revision', readonly=True, copy=False, ondelete='restrict')
    approval_snapshot_id = fields.Many2one('gt.markdown.campaign.revision', readonly=True, copy=False, ondelete='restrict')
    revision_ids = fields.One2many('gt.markdown.campaign.revision', 'campaign_id', readonly=True)
    audit_ids = fields.One2many('gt.markdown.audit', 'campaign_id', readonly=True)
    workflow_activity_ids = fields.Many2many('mail.activity', 'gt_markdown_workflow_activity_rel', readonly=True, copy=False)
    origin_token = fields.Char(readonly=True, copy=False, index=True)
    calculation_basis = fields.Text(default=BASIS, readonly=True)
    total_product_count = fields.Integer(compute='_compute_summary')
    eligible_product_count = fields.Integer(compute='_compute_summary')
    blocked_product_count = fields.Integer(compute='_compute_summary')
    exception_count = fields.Integer(compute='_compute_summary')
    validation_status = fields.Selection([('empty', 'No Products'), ('eligible', 'Eligible Estimates'), ('blocked', 'Blocked')], compute='_compute_summary')
    last_validation_date = fields.Datetime(readonly=True)
    original_weighted_gross_margin_pct = fields.Float(compute='_compute_summary')
    proposed_weighted_gross_margin_pct = fields.Float(compute='_compute_summary')
    for _f in tuple(SUMMARY) + ('estimated_gross_profit_reduction', 'blocked_retail_exposure'):
        # Monetary's cache conversion uses the live currency increment. Keep native
        # historical estimates even if currency configuration changes after approval.
        locals()[_f] = fields.Float(compute='_compute_summary', digits=False)
    del _f
    can_review = fields.Boolean(compute='_compute_can_review', search='_search_can_review')
    can_plan = fields.Boolean(compute='_compute_permissions')
    is_approver = fields.Boolean(compute='_compute_permissions')
    can_assign_planner = fields.Boolean(compute='_compute_permissions')
    _reference_unique = models.Constraint('UNIQUE(company_id, reference)', 'Campaign reference must be unique per company.')
    _origin_unique = models.Constraint('UNIQUE(origin_token)', 'This scan selection already has a campaign.')

    @api.onchange('company_id')
    def _onchange_company_currency(self):
        for c in self:
            c.currency_id = c.company_id.currency_id
            c.currency_rounding = c.company_id.currency_id.rounding

    def init(self):
        # Preserve the captured line increment when upgrading early Phase 3 test
        # records; empty Drafts use their stored currency's current increment.
        self.env.cr.execute("SELECT to_regclass('gt_markdown_campaign_line')")
        if not self.env.cr.fetchone()[0]:
            return  # Fresh install: no campaign lines or historical campaigns exist yet.
        self.env.cr.execute('''UPDATE gt_markdown_campaign c SET currency_rounding = COALESCE(
            (SELECT l.currency_rounding FROM gt_markdown_campaign_line l
             WHERE l.campaign_id = c.id AND l.currency_rounding > 0 ORDER BY l.id LIMIT 1),
            (SELECT r.rounding FROM res_currency r WHERE r.id = c.currency_id))
            WHERE c.currency_rounding IS NULL OR c.currency_rounding <= 0''')

    @api.depends_context('uid')
    @api.depends('state', 'submission_snapshot_id')
    def _compute_can_review(self):
        for c in self:
            c.can_review = c.state == 'submitted' and c._independent(self.env.user)

    @api.depends_context('uid')
    @api.depends('planner_id')
    def _compute_permissions(self):
        user = self.env.user
        for c in self:
            c.can_assign_planner = user.has_group(PREFIX + 'group_markdown_admin')
            c.is_approver = user.has_group(PREFIX + 'group_markdown_approver')
            c.can_plan = user.has_group(PREFIX + 'group_markdown_planner') and (c.planner_id == user or c.can_assign_planner)

    @api.model
    def _search_can_review(self, operator, value):
        if operator != 'in':
            return NotImplemented
        if not self.env.user.has_group(PREFIX + 'group_markdown_approver'):
            return [('id', '=', 0)]
        return [('state', '=', 'submitted'), ('submission_snapshot_id.creator_id', '!=', self.env.uid),
                ('submission_snapshot_id.submitted_by_id', '!=', self.env.uid),
                ('submission_snapshot_id.planner_id', '!=', self.env.uid)]

    @api.depends('currency_rounding', 'line_ids.validation_status', *['line_ids.' + f for f in SUMMARY.values()])
    def _compute_summary(self):
        for c in self:
            eligible = c.line_ids.filtered(lambda l: l.validation_status == 'eligible')
            blocked = c.line_ids - eligible
            c.total_product_count, c.eligible_product_count = len(c.line_ids), len(eligible)
            c.blocked_product_count = c.exception_count = len(blocked)
            c.validation_status = 'empty' if not c.line_ids else ('blocked' if blocked else 'eligible')
            for target, source in SUMMARY.items():
                c[target] = float_round(sum(eligible.mapped(source)), precision_rounding=c.currency_rounding) if c.currency_rounding else 0
            retail, revenue, cost = c.total_original_retail_value, c.total_estimated_clearance_revenue, c.total_inventory_cost
            c.original_weighted_gross_margin_pct = (retail - cost) / retail * 100 if retail else 0
            c.proposed_weighted_gross_margin_pct = c.total_estimated_gross_profit / revenue * 100 if revenue else 0
            c.estimated_gross_profit_reduction = float_round(retail - cost - c.total_estimated_gross_profit, precision_rounding=c.currency_rounding) if c.currency_rounding else 0
            c.blocked_retail_exposure = sum(blocked.mapped('original_stock_retail_value'))

    def _scope(self):
        self.check_access('read')
        for c in self:
            if c.company_id not in self.env.companies or (not self.env.su and c.company_id not in self.env.user.company_ids):
                raise AccessError(_('Campaign company is not authorized.'))

    def _role(self, role):
        self._scope()
        if not self.env.user.has_group(PREFIX + 'group_markdown_' + role):
            raise AccessError(_('This action requires the Markdown %s role.', role))

    def _owner(self):
        self._role('planner')
        if any(c.planner_id != self.env.user for c in self):
            if not self.env.user.has_group(PREFIX + 'group_markdown_admin'):
                raise AccessError(_('Only the responsible planner or Markdown administrator may revise this campaign.'))

    def _lock(self):
        self.ensure_one()
        self._scope()
        # An actual write is essential under PostgreSQL REPEATABLE READ: a waiter with
        # an old transaction snapshot must serialize/retry, not pass a phantom conflict.
        self.env.cr.execute(SQL('INSERT INTO gt_markdown_company_gate (company_id, counter) VALUES (%s, 1) '
            'ON CONFLICT (company_id) DO UPDATE SET counter = gt_markdown_company_gate.counter + 1', self.company_id.id))
        self.flush_recordset()
        self.env.cr.execute(SQL('SELECT id FROM gt_markdown_campaign WHERE id = %s FOR UPDATE', self.id))
        self.invalidate_recordset()

    def _set(self, values):
        return super(Campaign, self.with_context({}, allowed_company_ids=self.company_id.ids)).write(values)

    def _audit(self, event, reason='', before=None, after=None, product=None, previous=None):
        self.ensure_one()
        self._scope()
        values = dict(campaign_id=self.id, company_id=self.company_id.id, event_type=event,
            event_datetime=fields.Datetime.now(), user_id=self.env.uid, actor_name=self.env.user.display_name,
            previous_state=previous or self.state, new_state=self.state,
            revision_id=self.submission_snapshot_id.id, affected_product_id=product.id if product else False,
            reason=reason, event_summary=event.replace('_', ' ').title(),
            structured_before_values=before or {}, structured_after_values=after or {})
        model = self.env['gt.markdown.audit'].sudo().with_context({})
        return super(Immutable, model).create(values)

    def _validate_scope(self):
        for c in self:
            c._scope()
            if not c.name or not c.name.strip():
                raise ValidationError(_('Enter a meaningful campaign name.'))
            for r in (c.warehouse_id, c.pricelist_id):
                r.check_access('read')
                if r.company_id != c.company_id or not r.active:
                    raise ValidationError(_('An active warehouse and company-owned pricelist in the campaign company are required.'))
            if c.pricelist_id.currency_id != c.company_id.currency_id or c.currency_id != c.company_id.currency_id:
                raise ValidationError(_('Foreign-currency campaigns are not supported.'))
            if not c.planner_id.active or c.company_id not in c.planner_id.company_ids or not c.planner_id.has_group(PREFIX + 'group_markdown_planner'):
                raise ValidationError(_('Responsible planner must be an active Markdown Planner authorized for this company.'))

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.user.has_group(PREFIX + 'group_markdown_planner'):
            raise AccessError(_('Only Markdown Planners can create campaigns.'))
        vals_list = [dict(v) for v in vals_list]
        for v in vals_list:
            if v.get('line_ids') == []:
                v.pop('line_ids')  # Native new forms may serialize an empty relation.
        if any(set(v) - (EDITABLE | SCOPE) for v in vals_list):
            raise AccessError(_('Workflow metadata, product lines and calculations are server-controlled.'))
        clean = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        with self.env.cr.savepoint():
            prepared = []
            for v in vals_list:
                v = dict(v)
                company = self.env['res.company'].browse(v.get('company_id', self.env.company.id))
                if company not in self.env.companies or company not in self.env.user.company_ids:
                    raise AccessError(_('Unauthorized campaign company.'))
                v.setdefault('planner_id', self.env.uid)
                if v['planner_id'] != self.env.uid and not self.env.user.has_group(PREFIX + 'group_markdown_admin'):
                    raise AccessError(_('Only a Markdown administrator may assign another planner.'))
                self.env.cr.execute(SQL('INSERT INTO gt_markdown_company_gate (company_id, counter) VALUES (%s, 1) '
                    'ON CONFLICT (company_id) DO UPDATE SET counter = gt_markdown_company_gate.counter + 1', company.id))
                sequences = self.env['ir.sequence'].sudo().with_context({}).search([('code', '=', 'gt.markdown.campaign'), ('company_id', '=', company.id)], limit=1)
                if not sequences:
                    sequences = self.env['ir.sequence'].sudo().with_context({}).create({'name': 'Markdown ' + company.name,
                        'code': 'gt.markdown.campaign', 'company_id': company.id, 'prefix': 'MD/%(year)s/', 'padding': 5})
                v.update(reference=sequences._next(), creator_id=self.env.uid, currency_id=company.currency_id.id,
                    currency_rounding=company.currency_id.rounding, company_id=company.id)
                prepared.append(v)
            records = super(Campaign, clean).create(prepared)
            records._validate_scope()
            for c in records:
                c._audit('campaign_created')
            return records

    def write(self, vals):
        if set(vals) - (EDITABLE | SCOPE | {'active', 'line_ids'}):
            raise AccessError(_('Use campaign actions for protected values and product selection.'))
        with self.env.cr.savepoint():
            for c in self.sorted('company_id'):
                c._lock()
                c._owner()
                if 'active' in vals:
                    if c.state != 'cancelled' or set(vals) != {'active'}:
                        raise UserError(_('Only cancelled, unpublished campaigns may be archived.'))
                elif c.state != 'draft':
                    raise UserError(_('Only Draft campaigns may be edited.'))
                if 'company_id' in vals and vals['company_id'] != c.company_id.id:
                    raise UserError(_('Create a new campaign to change company.'))
                if c.line_ids and set(vals) & SCOPE:
                    raise UserError(_('Remove products and rebuild calculations before changing campaign scope.'))
                if 'planner_id' in vals and vals['planner_id'] != c.planner_id.id and not self.env.user.has_group(PREFIX + 'group_markdown_admin'):
                    raise AccessError(_('Only a Markdown administrator may reassign a planner.'))
                commands = vals.get('line_ids', [])
                if not isinstance(commands, (list, tuple)):
                    raise AccessError(_('Invalid product revision commands.'))
                for command in commands:
                    if (not isinstance(command, (list, tuple)) or len(command) != 3 or command[0] != 1
                            or command[1] not in c.line_ids.ids or not isinstance(command[2], dict)
                            or set(command[2]) - {'proposed_discount_pct', 'planner_notes', 'sequence'}):
                        raise AccessError(_('Only editable values on existing campaign products may be revised here. Use validated product actions for selection.'))
                before = {k: fields.Datetime.to_string(c[k]) for k in ('date_start', 'date_end') if k in vals}
                for command in commands:
                    c.line_ids.browse(command[1]).write(command[2])
                header_values = {k: v for k, v in vals.items() if k != 'line_ids'}
                if header_values:
                    c._set(header_values)
                c._validate_scope()
                if before:
                    c._audit('offer_dates_revised', before=before, after={k: fields.Datetime.to_string(c[k]) for k in before})
        return True

    def unlink(self):
        raise UserError(_('Campaign history is retained. Cancel and archive instead of deleting.'))

    def copy(self, default=None):
        raise UserError(_('Campaign duplication is disabled. Create a Draft and add freshly scanned products.'))

    def _dates(self):
        now = fields.Datetime.now()
        if not self.date_start or not self.date_end or self.date_end <= self.date_start or self.date_start <= now:
            raise ValidationError(_('Set both offer datetimes: start must be in the future and end must be after start. Revise and resubmit if the start has passed.'))

    def _current(self):
        self._validate_scope()
        if not self.line_ids:
            return {}
        # Narrowly elevated read-only stock service: company, products and scanner
        # inputs are taken exclusively from the authorized persistent campaign.
        w = self.env['gt.markdown.scan.wizard'].sudo().with_context({}, allowed_company_ids=self.company_id.ids).new({
            'company_id': self.company_id.id, 'warehouse_id': self.warehouse_id.id, 'pricelist_id': self.pricelist_id.id,
            'minimum_age_days': self.minimum_age_days, 'minimum_available_qty': self.minimum_available_qty,
            'product_ids': [(6, 0, self.line_ids.product_id.ids)]})
        timestamp = fields.Datetime.now()
        return {v['product_id']: dict(v, scan_timestamp=timestamp) for v in w._calculate_results(timestamp)}

    def _revalidate(self):
        self._dates()
        if not self.line_ids:
            raise ValidationError(_('Add eligible aging products before submission.'))
        current = self._current()
        messages = []
        for l in self.line_ids:
            data = current.get(l.product_id.id)
            changes = l._differences(data)
            if changes:
                messages.append('%s: %s. Return to Draft, Refresh Calculations, review and resubmit.' % (l.product_name_snapshot, '; '.join(changes)))
            if l.validation_status != 'eligible':
                messages.append('%s: %s' % (l.product_name_snapshot, l.exception_message or l.validation_status))
            if data:
                amounts, errors = financial(data['original_unit_price'], data['estimated_unit_cost'], l.proposed_discount_pct,
                    data['minimum_margin_pct'], data['eligible_aging_qty'], self.currency_id)
                if errors:
                    messages.append('%s: %s' % (l.product_name_snapshot, '; '.join(errors.values())))
                for key, value in amounts.items():
                    if float_compare(l[key], value, precision_digits=8):
                        messages.append('%s: inconsistent calculation %s' % (l.product_name_snapshot, key))
        if messages:
            raise ValidationError('\n'.join(messages))
        self._conflicts()
        return current

    def _conflicts(self):
        # Inclusive overlap is deliberately conservative until Phase 4 boundary verification.
        domain = [('id', '!=', self.id), ('company_id', '=', self.company_id.id),
            ('pricelist_id', '=', self.pricelist_id.id), ('state', 'in', ['submitted', 'approved', 'scheduled', 'active']),
            ('date_start', '<=', self.date_end), ('date_end', '>=', self.date_start),
            ('line_ids.product_id', 'in', self.line_ids.product_id.ids)]
        conflicts = self.with_context(active_test=False).search(domain)
        if conflicts:
            raise ValidationError(_('Overlapping product/pricelist proposal: %s. Resolve the competing campaigns first.', ', '.join(conflicts.mapped('reference'))))

    def action_refresh_calculations(self, reset_suggestions=False):
        self.ensure_one()
        if not isinstance(reset_suggestions, bool):
            raise ValidationError(_('Invalid reset option.'))
        with self.env.cr.savepoint():
            self._lock()
            self._owner()
            if self.state != 'draft':
                raise UserError(_('Only Draft calculations can be refreshed.'))
            current = self._current()
            for l in self.line_ids:
                data = current.get(l.product_id.id)
                if not data:
                    l._set({'validation_status': 'quantity', 'exception_code': 'quantity',
                        'exception_message': 'Product unavailable, archived or no current stock. Remove explicitly or resolve and refresh.'})
                    self._audit('calculations_refreshed', product=l.product_id, after={'exception': l.exception_message})
                    continue
                changes = l._differences(data)
                before = l._payload()
                data['proposed_discount_pct'] = data['suggested_discount_pct'] if reset_suggestions else l.proposed_discount_pct
                l._set(l._values(data))
                if changes or reset_suggestions:
                    self._audit('calculations_refreshed', product=l.product_id, before=before, after=l._payload())
            self._set({'last_validation_date': fields.Datetime.now(), 'scan_timestamp': fields.Datetime.now(),
                'currency_rounding': self.currency_id.rounding})
        return True

    def action_reset_suggestions(self):
        return self.action_refresh_calculations(reset_suggestions=True)

    def action_validate_current(self):
        self.ensure_one()
        self._scope()
        if not any(self.env.user.has_group(PREFIX + 'group_markdown_' + role) for role in ('planner', 'approver')):
            raise AccessError(_('Current-data review requires a planner or approver.'))
        try:
            self._revalidate()
            message = _('Current stock, cost, policy, pricing and offer dates match the proposal. Native pricing conflicts require Phase 4 verification.')
        except (ValidationError, UserError) as error:
            message = str(error)
        model = self.env['gt.markdown.validation.wizard'].with_context({}, allowed_company_ids=self.company_id.ids)
        w = super(ValidationWizard, model).create({'campaign_id': self.id, 'report': message})
        return {'type': 'ir.actions.act_window', 'res_model': w._name, 'res_id': w.id, 'view_mode': 'form', 'target': 'new'}

    def action_add_aging_products(self):
        self.ensure_one()
        self._owner()
        if self.state != 'draft':
            raise UserError(_('Products can only be added in Draft.'))
        w = self.env['gt.markdown.scan.wizard'].create({'company_id': self.company_id.id,
            'warehouse_id': self.warehouse_id.id, 'pricelist_id': self.pricelist_id.id,
            'minimum_age_days': self.minimum_age_days, 'minimum_available_qty': self.minimum_available_qty})
        # Private setter on the extension; target is never accepted in scanner create/write.
        w._set_target(self)
        return {'type': 'ir.actions.act_window', 'res_model': w._name, 'res_id': w.id, 'view_mode': 'form', 'target': 'current'}

    def _independent(self, user):
        r = self.submission_snapshot_id
        return bool(r and user.active and user.has_group(PREFIX + 'group_markdown_approver')
            and self.company_id in user.company_ids and user.id not in (r.creator_id.id, r.submitted_by_id.id, r.planner_id.id))

    def _reviewer(self):
        # Read user role/company metadata only, never expose the resulting user list.
        users = self.env['res.users'].sudo().search([('active', '=', True), ('share', '=', False),
            ('company_ids', 'in', self.company_id.ids),
            ('all_group_ids', 'in', self.env.ref(PREFIX + 'group_markdown_approver').ids)], order='id')
        return users.filtered(lambda u: u.id not in (self.creator_id.id, self.env.uid, self.planner_id.id))[:1]

    def _payload(self):
        self.ensure_one()
        return dict(campaign_id=self.id, reference=self.reference, name=self.name, company_id=self.company_id.id,
            company_name=self.company_id.name, currency_id=self.currency_id.id, currency_name=self.currency_id.name,
            currency_rounding=self.currency_rounding, warehouse_id=self.warehouse_id.id, warehouse_name=self.warehouse_id.display_name,
            pricelist_id=self.pricelist_id.id, pricelist_name=self.pricelist_id.display_name,
            date_start=fields.Datetime.to_string(self.date_start), date_end=fields.Datetime.to_string(self.date_end),
            creator_id=self.creator_id.id, creator_name=self.creator_id.display_name, planner_id=self.planner_id.id,
            planner_name=self.planner_id.display_name, calculation_basis=BASIS,
            totals={k: self[k] for k in tuple(SUMMARY) + ('original_weighted_gross_margin_pct', 'proposed_weighted_gross_margin_pct', 'estimated_gross_profit_reduction')},
            lines=[l._payload() for l in self.line_ids.sorted('product_id')])

    def _snapshot(self, number):
        payload = self._payload()
        payload.update(revision=number, submitted_by_id=self.env.uid, submitted_by_name=self.env.user.display_name,
            submission_date=fields.Datetime.to_string(fields.Datetime.now()))
        model = self.env['gt.markdown.campaign.revision'].sudo().with_context({})
        r = super(Immutable, model).create(dict(campaign_id=self.id, company_id=self.company_id.id, number=number,
            creator_id=self.creator_id.id, planner_id=self.planner_id.id, submitted_by_id=self.env.uid,
            submission_date=payload['submission_date'], payload=payload,
            digest=hashlib.sha256(canonical(payload).encode()).hexdigest()))
        lm = self.env['gt.markdown.campaign.revision.line'].sudo().with_context({})
        super(Immutable, lm).create([dict(revision_id=r.id, company_id=self.company_id.id,
            product_id=l['product_id'], product_name=l['product_name_snapshot'], payload=l) for l in payload['lines']])
        return r

    def _verify_snapshot(self, approved=False):
        r = self.submission_snapshot_id
        if not r or r.campaign_id != self or r.company_id != self.company_id or r.number != self.submission_revision:
            raise ValidationError(_('Missing or inconsistent submitted revision.'))
        if hashlib.sha256(canonical(r.payload).encode()).hexdigest() != r.digest:
            raise ValidationError(_('Revision integrity check failed.'))
        live = self._payload()
        if any(live[k] != r.payload.get(k) for k in live):
            raise ValidationError(_('Campaign differs from its submitted revision. Return for revision.'))
        if [l.payload for l in r.line_ids.sorted('product_id')] != r.payload['lines']:
            raise ValidationError(_('Revision line integrity check failed.'))
        if approved:
            if self.approval_snapshot_id != r or not self.approved_by_id or not self.approval_date:
                raise ValidationError(_('No valid current approval.'))
            events = self.audit_ids.filtered(lambda a: a.revision_id == r and a.event_type == 'approved')
            if not events or events[-1].user_id != self.approved_by_id:
                raise ValidationError(_('Approval evidence is missing.'))
        return r

    def _close_activities(self):
        # Stored IDs identify workflow ownership, independent of editable summary/type.
        owned = self.workflow_activity_ids.sudo().exists().filtered(lambda a: a.res_model == self._name and a.res_id == self.id)
        owned._action_done(feedback='Markdown workflow review closed.')
        self._set({'workflow_activity_ids': [(5, 0, 0)]})

    def _activity(self, user, summary):
        activities = self.sudo().with_context({}).activity_schedule('mail.mail_activity_data_todo', user_id=user.id,
            summary=summary, date_deadline=fields.Date.today())
        if not activities:
            raise ValidationError(_('Unable to create workflow activity.'))
        self._set({'workflow_activity_ids': [(6, 0, activities.ids)]})

    def action_submit(self):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._lock()
            self._owner()
            if self.state != 'draft':
                raise UserError(_('Only Draft campaigns can be submitted.'))
            self._revalidate()
            reviewer = self._reviewer()
            if not reviewer:
                raise ValidationError(_('Configure an independent active Markdown Approver with access to this company.'))
            number = self.submission_revision + 1
            r = self._snapshot(number)
            self._close_activities()
            self._set(dict(state='submitted', submission_revision=number, submission_snapshot_id=r.id,
                submitted_by_id=self.env.uid, submission_date=r.submission_date,
                approval_snapshot_id=False, approved_by_id=False, approval_date=False,
                last_validation_date=fields.Datetime.now()))
            self._activity(reviewer, 'Review markdown %s revision %s' % (self.reference, number))
            self._audit('submitted', previous='draft')
        return True

    def action_approve(self):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._lock()
            self._role('approver')
            if self.state != 'submitted':
                raise UserError(_('Only Submitted campaigns can be approved.'))
            self._verify_snapshot()
            if not self._independent(self.env.user):
                raise AccessError(_('Independent review required: creator, submitter and responsible planner cannot approve their revision, including administrators.'))
            self._revalidate()
            self._set(dict(state='approved', approval_snapshot_id=self.submission_snapshot_id.id,
                approved_by_id=self.env.uid, approval_date=fields.Datetime.now(), last_validation_date=fields.Datetime.now()))
            self._close_activities()
            self._audit('approved', previous='submitted')
        return True

    def _reason_action(self, operation, reason=None):
        self.ensure_one()
        if reason is None:
            self._scope()
            allowed = {'reject': ('submitted',), 'withdraw_submission': ('submitted',),
                'reset_to_draft': ('submitted', 'rejected'), 'withdraw_approval': ('approved',),
                'cancel': ('draft', 'submitted', 'rejected', 'approved')}
            if self.state not in allowed.get(operation, ()):
                raise UserError(_('This workflow action is not available in the current state.'))
            if operation in ('reject', 'withdraw_approval') or (operation == 'cancel' and self.state in ('submitted', 'approved')):
                self._role('approver')
            elif not self.env.user.has_group(PREFIX + 'group_markdown_approver'):
                self._owner()
            if operation == 'reject':
                self._verify_snapshot()
                if not self._independent(self.env.user):
                    raise AccessError(_('Independent rejection is required.'))
            if operation in ('withdraw_approval', 'cancel'):
                self._assert_unpublished()
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.markdown.reason.wizard', 'view_mode': 'form',
                'target': 'new', 'context': {'default_campaign_id': self.id, 'default_operation': operation}}
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError(_('A meaningful reason is required.'))
        with self.env.cr.savepoint():
            self._lock()
            previous = self.state
            approver = self.env.user.has_group(PREFIX + 'group_markdown_approver')
            if operation == 'reject':
                self._role('approver')
                if self.state != 'submitted':
                    raise UserError(_('Only Submitted campaigns can be rejected.'))
                self._verify_snapshot()
                if not self._independent(self.env.user):
                    raise AccessError(_('Independent rejection is required.'))
                updates = dict(state='rejected', rejection_date=fields.Datetime.now(), rejected_by_id=self.env.uid, rejection_reason=reason)
                event = 'rejected'
            elif operation in ('withdraw_submission', 'reset_to_draft'):
                if self.state not in (('submitted',) if operation == 'withdraw_submission' else ('submitted', 'rejected')):
                    raise UserError(_('Only Submitted or Rejected campaigns may be returned for revision.'))
                if not approver:
                    self._owner()
                updates = dict(state='draft', approval_snapshot_id=False)
                event = 'submission_withdrawn' if operation == 'withdraw_submission' else 'returned_to_draft'
            elif operation == 'withdraw_approval':
                self._role('approver')
                if self.state != 'approved':
                    raise UserError(_('Only unpublished Approved campaigns can have approval withdrawn.'))
                self._assert_unpublished()
                updates = dict(state='draft', approval_snapshot_id=False, approved_by_id=False, approval_date=False)
                event = 'approval_withdrawn'
            elif operation == 'cancel':
                if self.state not in ('draft', 'submitted', 'rejected', 'approved'):
                    raise UserError(_('This campaign cannot be cancelled before publication.'))
                if self.state in ('submitted', 'approved'):
                    self._role('approver')
                elif not approver:
                    self._owner()
                self._assert_unpublished()
                updates = dict(state='cancelled', cancellation_date=fields.Datetime.now(), cancelled_by_id=self.env.uid,
                    cancellation_reason=reason, approval_snapshot_id=False)
                event = 'cancelled'
            else:
                raise ValidationError(_('Unknown workflow action.'))
            self._set(updates)
            self._close_activities()
            self._audit(event, reason=reason.strip(), previous=previous)
            if operation == 'reject':
                self._activity(self.planner_id, 'Revise rejected markdown %s' % self.reference)
        return True

    def action_reject(self, reason=None):
        return self._reason_action('reject', reason)

    def action_withdraw_submission(self, reason=None):
        return self._reason_action('withdraw_submission', reason)

    def action_reset_to_draft(self, reason=None):
        return self._reason_action('reset_to_draft', reason)

    def action_withdraw_approval(self, reason=None):
        return self._reason_action('withdraw_approval', reason)

    def action_cancel(self, reason=None):
        return self._reason_action('cancel', reason)

    def _assert_unpublished(self):
        """Phase 4 MUST override and reject if any publication exists (including inactive)."""
        if self.state in ('scheduled', 'active', 'expired'):
            raise UserError(_('Published campaign operations require the publication workflow.'))

    def _publication_candidate(self):
        self.ensure_one()
        self._lock()
        self._role('approver')
        if self.state != 'approved':
            raise ValidationError(_('A current approved revision is required.'))
        r = self._verify_snapshot(approved=True)
        self._assert_unpublished()
        current = self._revalidate()
        return dict(campaign_id=self.id, revision_id=r.id, company_id=self.company_id.id,
            pricelist_id=self.pricelist_id.id, currency_id=self.currency_id.id,
            date_start=self.date_start, date_end=self.date_end, calculation_basis=BASIS,
            lines=[dict(product_id=l.product_id.id, fixed_price=l.proposed_unit_price, uom_id=l.uom_id.id,
                currency_rounding=l.currency_rounding) for l in self.line_ids],
            current_validation_evidence=current, requires_native_conflict_check=True)


class CampaignLine(models.Model):
    _name = 'gt.markdown.campaign.line'
    _description = 'Markdown Campaign Product'
    _order = 'sequence, product_id, id'
    _check_company_auto = True
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='restrict', check_company=True)
    campaign_state = fields.Selection(related='campaign_id.state')
    can_plan = fields.Boolean(related='campaign_id.can_plan')
    company_id = fields.Many2one('res.company', required=True, readonly=True, index=True)
    currency_id = fields.Many2one('res.currency', required=True, readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, readonly=True, check_company=True)
    sequence = fields.Integer(default=10)
    product_id = fields.Many2one('product.product', required=True, readonly=True, ondelete='restrict', check_company=True)
    product_tmpl_id = fields.Many2one('product.template', readonly=True, ondelete='restrict')
    category_id = fields.Many2one('product.category', readonly=True, ondelete='restrict')
    uom_id = fields.Many2one('uom.uom', required=True, readonly=True, ondelete='restrict')
    product_name_snapshot = fields.Char(readonly=True)
    product_reference_snapshot = fields.Char(readonly=True)
    category_name_snapshot = fields.Char(readonly=True)
    uom_name_snapshot = fields.Char(readonly=True)
    policy_id = fields.Many2one('gt.markdown.policy', readonly=True, ondelete='restrict')
    policy_line_id = fields.Many2one('gt.markdown.policy.line', readonly=True, ondelete='restrict')
    policy_name_snapshot = fields.Char(readonly=True)
    policy_threshold_snapshot = fields.Integer(readonly=True)
    suggested_discount_snapshot = fields.Float(readonly=True)
    minimum_margin_snapshot = fields.Float(readonly=True)
    currency_rounding = fields.Float(readonly=True, digits=(16, 8))
    for _f in MEASURES:
        locals()[_f] = fields.Float(readonly=True, digits=False)
    del _f
    proposed_discount_pct = fields.Float()
    scan_timestamp = fields.Datetime(readonly=True)
    calculation_timestamp = fields.Datetime(readonly=True)
    validation_status = fields.Selection(STATUSES, readonly=True, index=True)
    exception_code = fields.Char(readonly=True)
    exception_message = fields.Text(readonly=True)
    source_exception_code = fields.Char(readonly=True)
    source_exception_message = fields.Text(readonly=True)
    source_basis_hash = fields.Char(readonly=True)
    planner_notes = fields.Text()
    manual_discount = fields.Boolean(compute='_compute_manual')
    _product_unique = models.Constraint('UNIQUE(campaign_id, product_id)', 'One line per product variant per campaign.')

    @api.depends('proposed_discount_pct', 'suggested_discount_pct')
    def _compute_manual(self):
        for l in self:
            l.manual_discount = bool(float_compare(l.proposed_discount_pct, l.suggested_discount_pct, precision_digits=6))

    @api.model
    def _values(self, data):
        values = {k: data[k] for k in MEASURES if k in data}
        values.update({k: data.get(k) for k in ('product_id', 'company_id', 'warehouse_id', 'currency_id', 'uom_id',
            'policy_id', 'policy_line_id', 'scan_timestamp', 'calculation_timestamp', 'source_exception_code', 'source_exception_message', 'source_basis_hash')})
        p = self.env['product.product'].browse(data['product_id'])
        values.update(product_tmpl_id=p.product_tmpl_id.id, category_id=p.categ_id.id,
            product_name_snapshot=p.display_name, product_reference_snapshot=p.default_code,
            category_name_snapshot=p.categ_id.display_name, uom_name_snapshot=p.uom_id.display_name,
            policy_name_snapshot=self.env['gt.markdown.policy'].browse(data['policy_id']).name if data['policy_id'] else False,
            policy_threshold_snapshot=data['policy_threshold_days'], suggested_discount_snapshot=data['suggested_discount_pct'],
            minimum_margin_snapshot=data['minimum_margin_pct'], currency_rounding=self.env['res.currency'].browse(data['currency_id']).rounding)
        currency = self.env['res.currency'].browse(data['currency_id'])
        amounts, errors = financial(data['original_unit_price'], data['estimated_unit_cost'], data['proposed_discount_pct'],
            data['minimum_margin_pct'], data['eligible_aging_qty'], currency)
        errors.update({k: v for k, v in zip((data.get('source_exception_code') or '').split(','),
            (data.get('source_exception_message') or '').split('\n')) if k})
        classification = self.env['gt.markdown.scan.line']._classification(errors)
        values.update(dict.fromkeys(FINANCIAL, 0), **amounts)
        values.update(validation_status=classification['result_status'], exception_code=classification['exception_code'], exception_message=classification['exception_message'])
        return values

    def _set(self, vals):
        return super(CampaignLine, self.with_context({}, allowed_company_ids=self.company_id.ids)).write(vals)

    def _payload(self):
        self.ensure_one()
        names = MEASURES + ('product_id', 'product_tmpl_id', 'category_id', 'uom_id', 'policy_id', 'policy_line_id',
            'product_name_snapshot', 'product_reference_snapshot', 'category_name_snapshot', 'uom_name_snapshot',
            'policy_name_snapshot', 'policy_threshold_snapshot', 'suggested_discount_snapshot', 'minimum_margin_snapshot',
            'scan_timestamp', 'calculation_timestamp', 'validation_status', 'exception_code', 'exception_message',
            'currency_rounding', 'planner_notes', 'source_basis_hash')
        out = {}
        for k in names:
            value = self[k]
            out[k] = value.id if self._fields[k].type == 'many2one' else (fields.Datetime.to_string(value) if self._fields[k].type == 'datetime' else value)
        return out

    def _differences(self, current):
        if not current:
            return ['Product unavailable or no eligible current stock']
        current = dict(current, category_id=self.product_id.categ_id.id, currency_rounding=self.currency_id.rounding)
        changes = []
        for key in COMPARE:
            old = self[key].id if self._fields[key].type == 'many2one' else self[key]
            new = current.get(key) or False
            if isinstance(old, (int, float)) and isinstance(new, (int, float)) and self._fields[key].type != 'many2one':
                different = (self.uom_id.compare(old, new) if key in QUANTITIES else float_compare(old, new, precision_digits=8)) != 0
            else:
                different = (old or False) != new
            if different:
                changes.append('%s: previous %s; current %s' % (key, old, new))
                if key == 'source_basis_hash':
                    for age_key in ('weighted_average_age_days', 'oldest_estimated_age_days'):
                        if self[age_key] != current.get(age_key):
                            changes.append('%s: previous %s; current %s' % (age_key, self[age_key], current.get(age_key)))
        # Normal elapsed aging is allowed; a changed rule/quantity is material, timestamp alone is not.
        return changes

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Campaign products must originate from a validated scan.'))

    def write(self, vals):
        if set(vals) - {'proposed_discount_pct', 'planner_notes', 'sequence'}:
            raise AccessError(_('Stock, identity, policy and financial values are server-controlled.'))
        with self.env.cr.savepoint():
            for c in self.campaign_id.sorted('company_id'):
                c._lock()
                c._owner()
                if c.state != 'draft':
                    raise UserError(_('Only Draft product proposals may be edited.'))
            for l in self:
                if 'proposed_discount_pct' in vals:
                    discount = vals['proposed_discount_pct']
                    if not finite(discount) or not 0 <= discount < 100:
                        raise ValidationError(_('Discount must be finite and between zero and 100 (exclusive).'))
                    before = l._payload()
                    amounts, errors = financial(l.original_unit_price, l.estimated_unit_cost, discount, l.minimum_margin_pct, l.eligible_aging_qty, l.currency_id)
                    errors.update({k: v for k, v in zip((l.source_exception_code or '').split(','), (l.source_exception_message or '').split('\n')) if k})
                    classification = l.env['gt.markdown.scan.line']._classification(errors)
                    updates = dict(vals, **dict.fromkeys(FINANCIAL, 0))
                    updates.update(amounts, validation_status=classification['result_status'], exception_code=classification['exception_code'],
                        exception_message=classification['exception_message'], calculation_timestamp=fields.Datetime.now())
                    l._set(updates)
                    l.campaign_id._audit('discount_revised', product=l.product_id, before=before, after=l._payload())
                else:
                    l._set(vals)
        return True

    def unlink(self):
        with self.env.cr.savepoint():
            for c in self.campaign_id.sorted('company_id'):
                c._lock()
                c._owner()
                if c.state != 'draft':
                    raise UserError(_('Products may only be removed in Draft.'))
            for l in self:
                l.campaign_id._audit('product_removed', product=l.product_id, before=l._payload())
            return super().unlink()

    def action_remove_product(self):
        self.unlink()
        return {'type': 'ir.actions.act_window_close'}


class Immutable(models.AbstractModel):
    _name = 'gt.markdown.immutable'
    _description = 'Application Immutable Evidence'

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Evidence can only be created by the validated workflow.'))

    def write(self, vals):
        raise AccessError(_('Historical evidence cannot be edited.'))

    def unlink(self):
        raise AccessError(_('Historical evidence cannot be deleted.'))


class Revision(models.Model):
    _name = 'gt.markdown.campaign.revision'
    _inherit = 'gt.markdown.immutable'
    _description = 'Immutable Markdown Submission Revision'
    _rec_name = 'number'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    number = fields.Integer(required=True)
    creator_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    planner_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    submitted_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    submission_date = fields.Datetime(required=True)
    payload = fields.Json(required=True)
    digest = fields.Char(required=True)
    line_ids = fields.One2many('gt.markdown.campaign.revision.line', 'revision_id')
    _number_unique = models.Constraint('UNIQUE(campaign_id, number)', 'Revision number is unique per campaign.')


class RevisionLine(models.Model):
    _name = 'gt.markdown.campaign.revision.line'
    _inherit = 'gt.markdown.immutable'
    _description = 'Immutable Markdown Revision Product'
    _rec_name = 'product_name'
    revision_id = fields.Many2one('gt.markdown.campaign.revision', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    product_id = fields.Many2one('product.product', required=True, ondelete='restrict')
    product_name = fields.Char(required=True)
    payload = fields.Json(required=True)
    _product_unique = models.Constraint('UNIQUE(revision_id, product_id)', 'One revision line per variant.')


class Audit(models.Model):
    _name = 'gt.markdown.audit'
    _inherit = 'gt.markdown.immutable'
    _description = 'Append-only Markdown Audit'
    _order = 'id'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    event_type = fields.Char(required=True, index=True)
    event_datetime = fields.Datetime(required=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    actor_name = fields.Char(required=True)
    previous_state = fields.Char()
    new_state = fields.Char()
    revision_id = fields.Many2one('gt.markdown.campaign.revision', ondelete='restrict')
    affected_product_id = fields.Many2one('product.product', ondelete='restrict')
    reason = fields.Text()
    event_summary = fields.Char(required=True)
    structured_before_values = fields.Json()
    structured_after_values = fields.Json()


class ReasonWizard(models.TransientModel):
    _name = 'gt.markdown.reason.wizard'
    _description = 'Markdown Workflow Reason'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='cascade')
    company_id = fields.Many2one(related='campaign_id.company_id', store=True)
    operation = fields.Selection([(s, s.replace('_', ' ').title()) for s in ('reject', 'withdraw_submission', 'reset_to_draft', 'withdraw_approval', 'cancel')], required=True)
    reason = fields.Text(required=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any(set(v) - {'campaign_id', 'operation', 'reason'} for v in vals_list):
            raise AccessError(_('Reason wizard identity and company are server-controlled.'))
        vals_list = [dict(v) for v in vals_list]
        for v in vals_list:
            for name in ('campaign_id', 'operation'):
                if name not in v and self.env.context.get('default_' + name):
                    v[name] = self.env.context['default_' + name]
        with self.env.cr.savepoint():
            clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
            records = super(ReasonWizard, clean).create(vals_list)
            records.campaign_id._scope()
            return records

    def write(self, vals):
        if set(vals) - {'reason'}:
            raise AccessError(_('Reason wizard campaign and operation cannot change.'))
        self.campaign_id._scope()
        return super().write(vals)

    def action_confirm(self):
        self.ensure_one()
        self.check_access('read')
        if self.create_uid != self.env.user:
            raise AccessError(_('This reason wizard belongs to another user.'))
        self.campaign_id._reason_action(self.operation, self.reason)
        return {'type': 'ir.actions.act_window_close'}


class ScanOrigin(models.Model):
    _name = 'gt.markdown.scan.origin'
    _inherit = 'gt.markdown.immutable'
    _description = 'Durable Markdown Scan Request'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='restrict')
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    token = fields.Char(required=True)
    _token_unique = models.Constraint('UNIQUE(token)', 'This validated selection was already applied.')


class ValidationWizard(models.TransientModel):
    _name = 'gt.markdown.validation.wizard'
    _description = 'Current Markdown Validation Report'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='cascade', readonly=True)
    company_id = fields.Many2one(related='campaign_id.company_id', store=True)
    report = fields.Text(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use Validate Current Data to generate a report.'))

    def write(self, vals):
        raise AccessError(_('Validation reports cannot be edited.'))
