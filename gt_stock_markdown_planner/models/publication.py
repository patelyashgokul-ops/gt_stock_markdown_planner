"""Approved absolute prices are implemented exclusively by native dated rules."""
import logging
from psycopg2.errors import SerializationFailure, DeadlockDetected
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.fields import Domain
from odoo.exceptions import AccessError, ValidationError, UserError
from .campaign import Immutable
from .calculation import finite, financial
from .pricing import PricelistItem, lock_pricelists, applies, overlaps

_logger = logging.getLogger(__name__)
STATUS = [(x, x.title()) for x in ('scheduled', 'active', 'expired', 'cancelled')]


def evidence_create(env, model, vals):
    return super(Immutable, env[model].sudo().with_context({})).create(vals)


def evidence_write(record, vals):
    return super(Immutable, record.sudo().with_context({})).write(vals)


class Publication(models.Model):
    _name = 'gt.markdown.publication'
    _inherit = 'gt.markdown.immutable'
    _description = 'Markdown Publication Evidence'
    _rec_name = 'publication_reference'
    _order = 'id desc'
    campaign_id = fields.Many2one('gt.markdown.campaign', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    currency_id = fields.Many2one(related='campaign_id.currency_id')
    pricelist_id = fields.Many2one('product.pricelist', required=True, ondelete='restrict', index=True)
    approved_revision_id = fields.Many2one('gt.markdown.campaign.revision', required=True, ondelete='restrict')
    publication_reference = fields.Char(required=True)
    published_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    published_at = fields.Datetime(required=True)
    approved_date_start = fields.Datetime(required=True, index=True)
    approved_date_end = fields.Datetime(required=True, index=True)
    publication_status = fields.Selection(STATUS, required=True, index=True)
    integrity_status = fields.Selection([('healthy', 'Healthy'), ('attention', 'Attention Required')], default='healthy', required=True, index=True)
    last_integrity_check_at = fields.Datetime()
    last_exception_summary = fields.Text()
    publication_line_ids = fields.One2many('gt.markdown.publication.line', 'publication_id')
    exception_ids = fields.One2many('gt.markdown.publication.exception', 'publication_id')
    cancelled_by_id = fields.Many2one('res.users', ondelete='restrict')
    cancelled_at = fields.Datetime()
    cancellation_reason = fields.Text()
    active_observed_at = fields.Datetime()
    expired_observed_at = fields.Datetime()
    generated_rule_count = fields.Integer(compute='_compute_counts')
    current_margin_exception_count = fields.Integer(compute='_compute_counts')
    _revision_unique = models.Constraint('UNIQUE(approved_revision_id)', 'This approved revision has already been published.')
    _campaign_unique = models.Constraint('UNIQUE(campaign_id)', 'This campaign has already been published.')
    _reference_unique = models.Constraint('UNIQUE(publication_reference)', 'Publication reference must be unique.')

    @api.depends('publication_line_ids', 'exception_ids.exception_key', 'exception_ids.resolved_at')
    def _compute_counts(self):
        for p in self:
            p.generated_rule_count = len(p.publication_line_ids)
            p.current_margin_exception_count = len(p.exception_ids.filtered(lambda e: not e.resolved_at and e.exception_key.startswith('margin:')))

    def _rule_errors(self, line):
        r = line.generated_pricelist_item_id.sudo().exists()
        if not r:
            return ['Missing Generated Rule']
        p = self
        expected = dict(pricelist_id=p.pricelist_id.id, company_id=p.company_id.id, currency_id=p.currency_id.id, product_id=line.product_id.id,
            product_tmpl_id=line.product_id.product_tmpl_id.id, applied_on='0_product_variant', compute_price='fixed',
            fixed_price=line.approved_fixed_price, min_quantity=0, date_start=p.approved_date_start,
            date_end=p.approved_date_end, uom_id=False, gt_markdown_managed=True,
            gt_markdown_campaign_id=p.campaign_id.id, gt_markdown_publication_id=p.id,
            gt_markdown_publication_line_id=line.id, gt_markdown_reference=line.generated_rule_reference)
        bad = [k for k, v in expected.items() if (r[k].id if r._fields[k].type == 'many2one' else r[k]) != v]
        if r.id != line.generated_rule_database_id:
            bad.append('database identity')
        return ['Modified Generated Rule: ' + ', '.join(bad)] if bad else []

    def _verify_native(self):
        self.ensure_one()
        pl = self.pricelist_id.with_company(self.company_id)
        products = self.publication_line_ids.product_id.with_company(self.company_id)
        for date, during in ((self.approved_date_start - timedelta(seconds=1), False),
                             (self.approved_date_start, True), (self.approved_date_end, True),
                             (self.approved_date_end + timedelta(seconds=1), False)):
            results = pl._compute_price_rule(products, 1, date=date)
            for line in self.publication_line_ids:
                price, rule = results[line.product_id.id]
                expected = line.approved_fixed_price if during else line.approved_original_price
                if abs(price - expected) > 1e-8 or (during and rule != line.generated_rule_database_id):
                    raise ValidationError(_('Native Pricing Mismatch: %s at %s', line.product_id.display_name, date))

    def _monitor(self):
        self.ensure_one()
        c = self.campaign_id
        c._scope()
        now = fields.Datetime.now()
        found = {}
        pl = self.pricelist_id
        if not pl.active or pl.company_id != self.company_id or pl.currency_id != self.company_id.currency_id or self.company_id.account_price_include == 'tax_included':
            found['configuration'] = 'Unsupported Pricing Configuration'
        items = self.env['product.pricelist.item'].sudo().search(Domain.AND([
            pl._get_applicable_rules_domain(self.publication_line_ids.product_id),
            ['|', ('date_start', '=', False), ('date_start', '<=', self.approved_date_end),
             '|', ('date_end', '=', False), ('date_end', '>=', self.approved_date_start)]]))
        policy_cache = {}
        campaign_lines = {line.product_id.id: line for line in c.line_ids}
        for line in self.publication_line_ids:
            rule_issues = self._rule_errors(line)
            issues = list(rule_issues)
            p = line.product_id.with_company(self.company_id)
            if not p.active or not p.sale_ok:
                issues.append('Product Unavailable')
            if p.uom_id != line.uom_id:
                issues.append('Unsupported Pricing Configuration: product UoM changed')
            taxes = p.taxes_id.filtered(lambda t: t.company_id == self.company_id)
            if any(t.price_include for t in taxes.flatten_taxes_hierarchy()):
                issues.append('Unsupported Pricing Configuration: inclusive taxes')
            if any(r.id != line.generated_rule_database_id and applies(r, p) and overlaps(r.date_start, r.date_end, self.approved_date_start, self.approved_date_end) for r in items):
                issues.append('Publication Conflict')
            evidence_write(line, {'integrity_exception': '; '.join(issues) or False,
                                  'current_unit_cost': p.standard_price,
                                  'rule_status': 'missing' if rule_issues == ['Missing Generated Rule'] else ('modified' if rule_issues else 'present')})
            if issues:
                found['rule:%s' % line.id] = '; '.join(issues)
            cost = p.standard_price
            if p.categ_id.id not in policy_cache:
                policy_cache[p.categ_id.id] = self.env['gt.markdown.policy']._resolve_policy(self.company_id, p.categ_id)
            policy = policy_cache[p.categ_id.id]
            planned_age = campaign_lines[p.id].weighted_average_age_days
            elapsed_age = max(0, (now - c.scan_timestamp).total_seconds() / 86400) if c.scan_timestamp else 0
            rule = policy._resolve_rule(planned_age + elapsed_age) if policy else False
            floor = max(line.approved_minimum_margin, rule.minimum_margin_pct if rule else 0)
            margin = (line.approved_fixed_price - cost) / line.approved_fixed_price * 100 if finite(cost) and cost > 0 else 0
            evidence_write(line, {'current_gross_margin': margin, 'current_margin_floor': floor,
                                  'current_margin_checked_at': now})
            if self.publication_status not in ('scheduled', 'active') or now > self.approved_date_end:
                continue  # Historical values stay visible; current pricing exposure ended.
            if not finite(cost) or cost <= 0:
                found['cost:%s' % line.id] = 'Invalid Current Cost'
            elif margin + 1e-9 < floor:
                found['margin:%s' % line.id] = 'Current Margin Below Floor: %.4f%%; floor %.4f%%. Price remains effective until cancellation or expiry.' % (margin, floor)
        try:
            self._verify_native()
        except ValidationError as exc:
            found['native'] = str(exc)
        unresolved = self.exception_ids.filtered(lambda e: not e.resolved_at)
        for key, message in found.items():
            existing = unresolved.filtered(lambda e: e.exception_key == key)
            if existing:
                evidence_write(existing, {'last_checked_at': now, 'summary': message})
            else:
                evidence_create(self.env, 'gt.markdown.publication.exception', dict(publication_id=self.id,
                    company_id=self.company_id.id, exception_key=key, summary=message, first_detected_at=now, last_checked_at=now))
                c._audit('current_margin_violation' if key.startswith('margin:') else 'integrity_exception', reason=message)
        for e in unresolved.filtered(lambda e: e.exception_key not in found):
            evidence_write(e, {'resolved_at': now, 'last_checked_at': now})
            c._audit('exception_resolved', reason=e.summary)
        if found:
            reviewer = c._notification_reviewer()
            if not c.workflow_activity_ids or not unresolved or c.workflow_activity_ids.sudo().user_id != reviewer:
                c._close_activities()
                if reviewer:
                    c._activity(reviewer, 'Review markdown publication exceptions: ' + self.publication_reference)
        elif not found and unresolved:
            c._close_activities()
        evidence_write(self, {'integrity_status': 'attention' if found else 'healthy',
            'last_integrity_check_at': now, 'last_exception_summary': '\n'.join(found.values()) or False})
        return not found


class PublicationLine(models.Model):
    _name = 'gt.markdown.publication.line'
    _inherit = 'gt.markdown.immutable'
    _description = 'Markdown Published Product Evidence'
    publication_id = fields.Many2one('gt.markdown.publication', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    campaign_line_id = fields.Many2one('gt.markdown.campaign.line', required=True, ondelete='restrict')
    approved_revision_line_id = fields.Many2one('gt.markdown.campaign.revision.line', required=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, ondelete='restrict', index=True)
    historical_product_name = fields.Char(related='approved_revision_line_id.product_name')
    historical_internal_reference = fields.Char()
    approved_fixed_price = fields.Float(required=True, digits=False)
    approved_original_price = fields.Float(required=True, digits=False)
    approved_unit_cost = fields.Float(required=True, digits=False)
    approved_minimum_margin = fields.Float(required=True)
    approved_gross_margin = fields.Float(required=True)
    approved_eligible_qty = fields.Float(required=True)
    currency_id = fields.Many2one(related='publication_id.currency_id')
    uom_id = fields.Many2one('uom.uom', required=True, ondelete='restrict')
    original_date_start = fields.Datetime(related='publication_id.approved_date_start')
    original_date_end = fields.Datetime(related='publication_id.approved_date_end')
    generated_pricelist_item_id = fields.Many2one('product.pricelist.item', ondelete='set null')
    generated_rule_database_id = fields.Integer(index=True)
    generated_rule_reference = fields.Char(required=True)
    rule_creation_timestamp = fields.Datetime()
    rule_removal_timestamp = fields.Datetime()
    rule_status = fields.Selection([('present', 'Present'), ('missing', 'Unexpectedly Missing'),
        ('modified', 'Unexpectedly Modified'), ('removed', 'Removed by Cancellation')], default='present')
    integrity_exception = fields.Text()
    current_unit_cost = fields.Float(digits=False)
    current_gross_margin = fields.Float()
    current_margin_floor = fields.Float(help='Applicable margin floor captured by the last monitoring check.')
    current_margin_checked_at = fields.Datetime(help='Refresh current margin review to populate newly added reporting observations.')
    _product_unique = models.Constraint('UNIQUE(publication_id, product_id)', 'One publication product per variant.')


class PublicationException(models.Model):
    _name = 'gt.markdown.publication.exception'
    _inherit = 'gt.markdown.immutable'
    _description = 'Markdown Publication Exception'
    _rec_name = 'summary'
    publication_id = fields.Many2one('gt.markdown.publication', required=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict', index=True)
    exception_key = fields.Char(required=True, index=True)
    summary = fields.Text(required=True)
    first_detected_at = fields.Datetime(required=True)
    last_checked_at = fields.Datetime(required=True)
    resolved_at = fields.Datetime(index=True)


class CampaignPublication(models.Model):
    _inherit = 'gt.markdown.campaign'
    publication_ids = fields.One2many('gt.markdown.publication', 'campaign_id', readonly=True)

    def _notification_reviewer(self):
        """Never assign a new exception to a retired or no-longer-authorized manager."""
        self.ensure_one()
        self._scope()
        approved = self.approved_by_id.sudo()
        if approved.active and self.company_id in approved.company_ids and approved.has_group('gt_stock_markdown_planner.group_markdown_approver'):
            return approved
        return self.env['res.users'].sudo().search([('active', '=', True), ('share', '=', False),
            ('company_ids', 'in', self.company_id.ids), ('all_group_ids', 'in',
             self.env.ref('gt_stock_markdown_planner.group_markdown_approver').ids)], order='id', limit=1)

    def _assert_unpublished(self):
        super()._assert_unpublished()
        if self.publication_ids:
            raise UserError(_('A published campaign cannot be withdrawn or republished.'))

    def _native_conflicts(self, return_rules=False):
        self._validate_scope()
        if not self.date_start or not self.date_end:
            raise ValidationError(_('Invalid dates: both approved offer datetimes are required.'))
        rules = self.env['product.pricelist.item'].sudo().with_context({}, allowed_company_ids=self.company_id.ids).search(Domain.AND([
            self.pricelist_id._get_applicable_rules_domain(self.line_ids.product_id),
            ['|', ('date_start', '=', False), ('date_start', '<=', self.date_end),
             '|', ('date_end', '=', False), ('date_end', '>=', self.date_start)]]))
        conflicts = []
        visible_rule_ids = set()
        for line in self.line_ids:
            for r in rules:
                if applies(r, line.product_id) and overlaps(self.date_start, self.date_end, r.date_start, r.date_end):
                    try:
                        r.with_env(self.env).check_access('read')
                    except AccessError:
                        conflicts.append(_('An applicable native pricing rule conflicts. Its details require an authorized pricing manager.'))
                        continue
                    visible_rule_ids.add(r.id)
                    conflicts.append('%s / %s: rule #%s, scope %s, %s to %s, calculation %s%s' % (
                        line.product_id.display_name, self.pricelist_id.display_name, r.id, r.applied_on,
                        r.date_start or 'unbounded', r.date_end or 'unbounded', r.compute_price,
                        ', markdown ' + r.gt_markdown_reference if r.gt_markdown_managed else ''))
        if return_rules:
            return self.env['product.pricelist.item'].browse(sorted(visible_rule_ids))
        return conflicts

    def _publication_preflight(self):
        self._role('approver')
        if self.env.ref('product.group_product_pricelist') not in self.env.ref('base.group_user').sudo().implied_ids:
            raise ValidationError(_('Enable the native Pricelists setting before publishing offers.'))
        conflicts = self._native_conflicts()
        if conflicts:
            raise ValidationError(_('Native pricelist conflict:\n%s', '\n'.join(conflicts)))
        candidate = self._publication_candidate()
        if not self._independent(self.approved_by_id):
            raise ValidationError(_('Independent approval evidence is no longer valid.'))
        for line in self.line_ids:
            values, errors = financial(line.original_unit_price, line.product_id.with_company(self.company_id).standard_price,
                line.proposed_discount_pct, line.minimum_margin_pct, line.eligible_aging_qty, self.currency_id)
            if errors or values.get('proposed_unit_price') != line.proposed_unit_price:
                raise ValidationError(_('Current margin validation failed for %s.', line.product_id.display_name))
        return candidate

    def action_publish(self):
        self.ensure_one()
        self._role('approver')
        with self.env.cr.savepoint():
            self._lock()
            lock_pricelists(self.env, self.pricelist_id.ids)
            self._publication_preflight()
            now = fields.Datetime.now()
            p = evidence_create(self.env, 'gt.markdown.publication', dict(campaign_id=self.id, company_id=self.company_id.id,
                pricelist_id=self.pricelist_id.id, approved_revision_id=self.approval_snapshot_id.id,
                publication_reference='%s/C%s/R%s' % (self.reference, self.id, self.approval_snapshot_id.number),
                published_by_id=self.env.uid, published_at=now, approved_date_start=self.date_start,
                approved_date_end=self.date_end, publication_status='scheduled'))
            vals = []
            for l in self.line_ids:
                revision_line = self.approval_snapshot_id.line_ids.filtered(lambda r: r.product_id == l.product_id)
                vals.append(dict(publication_id=p.id, company_id=self.company_id.id, campaign_line_id=l.id,
                    approved_revision_line_id=revision_line.id, product_id=l.product_id.id,
                    historical_internal_reference=l.product_reference_snapshot,
                    approved_fixed_price=l.proposed_unit_price, approved_original_price=l.original_unit_price,
                    approved_unit_cost=l.estimated_unit_cost, approved_minimum_margin=l.minimum_margin_pct,
                    approved_gross_margin=l.proposed_gross_margin_pct, approved_eligible_qty=l.eligible_aging_qty,
                    uom_id=l.uom_id.id, generated_rule_reference='%s/P%s' % (p.publication_reference, l.product_id.id)))
            lines = evidence_create(self.env, 'gt.markdown.publication.line', vals)
            rule_values = [dict(pricelist_id=self.pricelist_id.id, product_id=l.product_id.id,
                applied_on='0_product_variant', compute_price='fixed', fixed_price=l.approved_fixed_price,
                min_quantity=0, date_start=self.date_start, date_end=self.date_end,
                gt_markdown_managed=True, gt_markdown_campaign_id=self.id, gt_markdown_publication_id=p.id,
                gt_markdown_publication_line_id=l.id, gt_markdown_reference=l.generated_rule_reference) for l in lines]
            rules = super(PricelistItem, self.env['product.pricelist.item'].sudo().with_context({})).create(rule_values)
            for l, r in zip(lines, rules):
                evidence_write(l, dict(generated_pricelist_item_id=r.id, generated_rule_database_id=r.id, rule_creation_timestamp=now))
                if p._rule_errors(l):
                    raise ValidationError(_('Generated rule integrity failed.'))
            p._verify_native()
            self._dates()  # Never move the approved start if publication took too long.
            self._set({'state': 'scheduled'})
            self._audit('publication_completed', previous='approved', after={'publication': p.publication_reference, 'rule_ids': rules.ids})
            self._audit('scheduled_offer_recorded', previous='approved')
            self._close_activities()
            self._activity(self.approved_by_id, 'Published scheduled markdown: ' + p.publication_reference)
            self._dates()  # Include notification latency in the final future-start check.
        return True

    def action_check_publication_integrity(self):
        self.ensure_one()
        self._role('approver')
        with self.env.cr.savepoint():
            self._lock()
            lock_pricelists(self.env, self.pricelist_id.ids)
            if self.state not in ('scheduled', 'active', 'expired') or not self.publication_ids:
                raise UserError(_('No published offer is available for integrity review.'))
            self.publication_ids.with_company(self.company_id)._monitor()
        return True

    def action_cancel_published(self, reason=None):
        self.ensure_one()
        self._role('approver')
        if reason is None:
            if self.state not in ('scheduled', 'active'):
                raise UserError(_('Only Scheduled and Active offers can be cancelled.'))
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.markdown.cancel.wizard', 'view_mode': 'form', 'target': 'new', 'context': {'default_campaign_id': self.id}}
        if not isinstance(reason, str) or len(reason.strip()) < 10:
            raise ValidationError(_('Enter a meaningful cancellation reason of at least 10 characters.'))
        with self.env.cr.savepoint():
            self._lock()
            lock_pricelists(self.env, self.pricelist_id.ids)
            p = self.publication_ids
            if self.state == 'cancelled' and p.publication_status == 'cancelled':
                return True
            if self.state not in ('scheduled', 'active') or p.publication_status != self.state:
                raise UserError(_('Only consistent Scheduled and Active offers can be cancelled.'))
            issues = [issue for l in p.publication_line_ids for issue in p._rule_errors(l)]
            if issues:
                # Return normally so persistent exceptions survive the RPC transaction.
                p._monitor()
                return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
                    'title': _('Cancellation requires integrity review'), 'message': '; '.join(issues), 'sticky': True, 'type': 'danger'}}
            rules = p.publication_line_ids.generated_pricelist_item_id.sudo()
            ids = rules.ids
            super(PricelistItem, rules.with_context({})).unlink()
            if self.env['product.pricelist.item'].sudo().search_count([('gt_markdown_publication_id', '=', p.id)]):
                raise ValidationError(_('Owned rules remain after cancellation.'))
            now, previous = fields.Datetime.now(), self.state
            evidence_write(p.publication_line_ids, {'rule_status': 'removed', 'rule_removal_timestamp': now})
            evidence_write(p, {'publication_status': 'cancelled', 'cancelled_by_id': self.env.uid, 'cancelled_at': now, 'cancellation_reason': reason.strip()})
            self._set({'state': 'cancelled', 'cancelled_by_id': self.env.uid, 'cancellation_date': now, 'cancellation_reason': reason.strip()})
            self._audit('published_offer_cancelled', reason=reason.strip(), previous=previous, after={'rule_ids': ids})
            closed = p.exception_ids.filtered(lambda e: not e.resolved_at and e.exception_key.startswith(('margin:', 'cost:')))
            for exception in closed:
                evidence_write(exception, {'resolved_at': now, 'last_checked_at': now})
                self._audit('exception_resolved', reason='Offer cancelled; current pricing exposure closed: ' + exception.summary)
            remaining = p.exception_ids.filtered(lambda e: not e.resolved_at)
            evidence_write(p, {'integrity_status': 'attention' if remaining else 'healthy',
                'last_exception_summary': '\n'.join(remaining.mapped('summary')) or False, 'last_integrity_check_at': now})
            self._close_activities()
            if (self.planner_id.active and self.company_id in self.planner_id.company_ids
                    and self.planner_id.has_group('gt_stock_markdown_planner.group_markdown_viewer')):
                self._activity(self.planner_id, 'Published markdown offer cancelled: ' + p.publication_reference)
        return True

    @api.model
    def _cron_reconcile_publications(self, limit=50):
        # Configured service identity is base.user_root; it observes existing offers
        # only. Never approves, publishes, cancels or rewrites native rules.
        limit = min(max(int(limit), 1), 200)
        publications = self.env['gt.markdown.publication'].search([
            ('publication_status', 'in', ['scheduled', 'active'])], order='last_integrity_check_at asc, id', limit=limit)
        for p in publications:
            try:
                with self.env.cr.savepoint():
                    c = p.campaign_id.with_company(p.company_id)
                    c._lock()
                    lock_pricelists(self.env, c.pricelist_id.ids)
                    p.invalidate_recordset()
                    now, previous = fields.Datetime.now(), c.state
                    state = 'expired' if now > p.approved_date_end else ('active' if now >= p.approved_date_start else 'scheduled')
                    if state != previous:
                        c._set({'state': state})
                        evidence_write(p, {'publication_status': state, state + '_observed_at': now})
                        c._audit(state + '_status_observed', previous=previous,
                            after={'publication': p.publication_reference, 'rule_count': len(p.publication_line_ids),
                                   'approved_end': fields.Datetime.to_string(p.approved_date_end)})
                    p.with_company(p.company_id)._monitor()
            except (SerializationFailure, DeadlockDetected):
                raise  # Retry the whole transaction using Odoo's service layer.
            except Exception as exc:
                _logger.exception('Markdown reconciliation failed for publication %s', p.id)
                with self.env.cr.savepoint():
                    c = p.campaign_id.with_company(p.company_id)
                    c._lock()
                    lock_pricelists(self.env, c.pricelist_id.ids)
                    now = fields.Datetime.now()
                    summary = 'Technical integrity check failed; authorized technical review required.'
                    exception = p.exception_ids.filtered(lambda e: e.exception_key == 'technical' and not e.resolved_at)
                    if exception:
                        evidence_write(exception, {'last_checked_at': now})
                    else:
                        evidence_create(self.env, 'gt.markdown.publication.exception', dict(publication_id=p.id,
                            company_id=p.company_id.id, exception_key='technical', summary=summary,
                            first_detected_at=now, last_checked_at=now))
                        c._audit('integrity_check_failed', reason=summary)
                    reviewer = c._notification_reviewer()
                    if not exception or c.workflow_activity_ids.sudo().user_id != reviewer:
                        c._close_activities()
                        if reviewer:
                            c._activity(reviewer, 'Technical publication integrity review: ' + p.publication_reference)
                    evidence_write(p, {'integrity_status': 'attention', 'last_integrity_check_at': fields.Datetime.now(),
                        'last_exception_summary': summary})
            if self.env.context.get('cron_id') and not self.env['ir.cron']._commit_progress(1):
                break

    def action_publication_review(self):
        self.ensure_one()
        self._role('approver')
        if self.state != 'approved':
            raise UserError(_('A current Approved campaign is required.'))
        w = self.env['gt.markdown.publish.wizard'].create({'campaign_id': self.id})
        return {'type': 'ir.actions.act_window', 'res_model': w._name, 'res_id': w.id, 'view_mode': 'form', 'target': 'new'}

    def action_open_publication(self):
        self.ensure_one()
        self._scope()
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.markdown.publication', 'view_mode': 'list,form', 'domain': [('campaign_id', '=', self.id)]}

    def action_open_approval_revision(self):
        self.ensure_one()
        self._scope()
        self.approval_snapshot_id.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.markdown.campaign.revision', 'view_mode': 'form', 'res_id': self.approval_snapshot_id.id}

    def action_open_generated_rules(self):
        self.ensure_one()
        self._scope()
        rules = self.publication_ids.publication_line_ids.generated_pricelist_item_id
        rules.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': rules._name, 'view_mode': 'list,form',
            'views': [(self.env.ref('gt_stock_markdown_planner.generated_rule_list').id, 'list'),
                      (self.env.ref('product.product_pricelist_item_form_view').id, 'form')],
            'domain': [('id', 'in', rules.ids)]}

    def action_open_publication_exceptions(self):
        self.ensure_one()
        self._scope()
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.markdown.publication.exception', 'view_mode': 'list,form', 'domain': [('publication_id', 'in', self.publication_ids.ids)]}

    def _reporting_data(self):
        """Phase 5 contract: private, access-checked estimates, never realized sales."""
        self._scope()
        if len(self.company_id) > 1:
            raise ValidationError(_('Select one company for financial reporting.'))
        if not (self.env.user.has_group('gt_stock_markdown_planner.group_markdown_planner')
                or self.env.user.has_group('gt_stock_markdown_planner.group_markdown_approver')):
            raise AccessError(_('Current inventory reporting requires a Markdown Planner or Approver.'))
        data = {s + '_count': len(self.filtered(lambda c: c.state == s)) for s in
                ('draft', 'submitted', 'approved', 'scheduled', 'active', 'expired', 'cancelled')}
        data.update(estimated_clearance_revenue=sum(self.mapped('total_estimated_clearance_revenue')),
            estimated_gross_profit=sum(self.mapped('total_estimated_gross_profit')),
            estimated_markdown_value=sum(self.mapped('total_estimated_markdown_value')))
        # Expose exposures per company/warehouse/variant. No sum across campaigns:
        # their stock estimates may overlap. These are historical planning maxima.
        exposure = {}
        for c in self.filtered(lambda c: c.state not in ('cancelled', 'expired')):
            for line in c.line_ids:
                key = '%s/%s/%s' % (c.company_id.id, c.warehouse_id.id, line.product_id.id)
                exposure[key] = max(exposure.get(key, 0), line.inventory_cost_value)
        data['estimated_stock_exposure_by_scope'] = exposure
        current = {}
        for c in self.filtered(lambda c: c.state not in ('cancelled', 'expired')):
            for product_id, values in c._current().items():
                key = '%s/%s/%s' % (c.company_id.id, c.warehouse_id.id, product_id)
                cost, qty = values.get('estimated_unit_cost'), values.get('eligible_aging_qty')
                if finite(cost) and cost > 0 and finite(qty) and qty >= 0:
                    current[key] = max(current.get(key, 0), cost * qty)
        data['current_inventory_exposure_by_scope'] = current
        data['eligible_aging_stock_value'] = sum(current.values())
        data['company_id'] = self.company_id.id if self else self.env.company.id
        data['currency_id'] = self.company_id.currency_id.id if self else self.env.company.currency_id.id
        data['pending_approval_count'] = data['submitted_count']
        data['approved_unpublished_campaign_count'] = data['approved_count']
        exceptions = self.publication_ids.exception_ids.filtered(lambda e: not e.resolved_at)
        data['current_margin_violation_count'] = len(exceptions.filtered(lambda e:
            e.exception_key.startswith('margin:') and e.publication_id.publication_status in ('scheduled', 'active')
            and e.publication_id.approved_date_end >= fields.Datetime.now()))
        data['publication_integrity_exception_count'] = len(exceptions)
        data['upcoming_starts'] = [(c.id, fields.Datetime.to_string(c.date_start)) for c in self.filtered(lambda c: c.state == 'scheduled')]
        data['upcoming_expiries'] = [(c.id, fields.Datetime.to_string(c.date_end)) for c in self.filtered(lambda c: c.state in ('scheduled', 'active'))]
        return data
