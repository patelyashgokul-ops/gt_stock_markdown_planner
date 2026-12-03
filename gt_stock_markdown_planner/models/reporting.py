"""Single-company reporting. Refreshable stock evidence is separate from approvals.

No reporting method elevates access. Private ORM insertion bypasses only the
public immutable-output guard and still checks ACLs and company record rules.
"""
import logging
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tools import SQL
from .campaign import PREFIX, STATES, SUMMARY
from .calculation import BUCKETS, STATUSES, finite, summarize_financial_lines, combine_financial_summaries
from .scan import BASIS

_logger = logging.getLogger(__name__)
TOTALS = tuple(SUMMARY)
BUCKET_LABELS = ('0–30 days', '31–60 days', '61–90 days', '91–180 days',
                 '181–365 days', '366+ days', 'Unknown age')


def aggregate(rows, rounding):
    """Extend the existing financial engine's amounts; never recalculate prices."""
    rows = [r for r in rows if r.get('validation_status') == 'eligible']
    return summarize_financial_lines(rows,rounding)


class InventorySnapshot(models.Model):
    _name = 'gt.markdown.inventory.snapshot'
    _description = 'Latest Inventory Analysis for a Reporting Scope'
    _rec_name = 'warehouse_id'
    _order = 'analysis_at desc, id desc'
    company_id = fields.Many2one('res.company', required=True, index=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, index=True)
    pricelist_id = fields.Many2one('product.pricelist', required=True, index=True)
    category_id = fields.Many2one('product.category')
    minimum_age_days = fields.Integer(required=True)
    scope_key = fields.Char(required=True, index=True)
    analysis_at = fields.Datetime(index=True)
    failed_at = fields.Datetime()
    failure_message = fields.Char()
    calculation_basis = fields.Text(default=BASIS)
    currency_id = fields.Many2one(related='company_id.currency_id')
    line_ids = fields.One2many('gt.markdown.inventory.line', 'snapshot_id')
    _scope_unique = models.Constraint('UNIQUE(scope_key)', 'One latest result per analysis scope.')

    @api.depends('warehouse_id','pricelist_id','category_id','minimum_age_days','analysis_at')
    def _compute_display_name(self):
        for snapshot in self:
            snapshot.display_name=_('%(warehouse)s / %(pricelist)s / %(age)s+ days / %(category)s / %(date)s UTC',
                warehouse=snapshot.warehouse_id.display_name,pricelist=snapshot.pricelist_id.display_name,
                age=snapshot.minimum_age_days,category=snapshot.category_id.display_name or _('All categories'),
                date=fields.Datetime.to_string(snapshot.analysis_at) or _('Not analyzed'))

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Use Refresh Inventory Analysis to generate reporting data.'))

    def write(self, values):
        raise AccessError(_('Inventory analysis can only be changed by a verified refresh.'))

    def unlink(self):
        raise AccessError(_('Inventory analysis cannot be deleted manually.'))

    @api.model
    def _cleanup_reporting_snapshots(self):
        # Refreshable analysis only; no relation from approval/publication evidence.
        old = self.search([('write_date', '<', fields.Datetime.now()-timedelta(days=30))], limit=200)
        super(InventorySnapshot, old).unlink()


class InventoryLine(models.Model):
    _name = 'gt.markdown.inventory.line'
    _description = 'Quant-based Estimated Stock Age / Estimated Current Product Cost Value'
    _rec_name = 'product_id'
    snapshot_id = fields.Many2one('gt.markdown.inventory.snapshot', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='snapshot_id.company_id', store=True, index=True)
    warehouse_id = fields.Many2one(related='snapshot_id.warehouse_id', store=True, index=True)
    currency_id = fields.Many2one(related='snapshot_id.currency_id')
    analysis_at = fields.Datetime(related='snapshot_id.analysis_at', store=True)
    calculation_basis = fields.Text(related='snapshot_id.calculation_basis')
    product_id = fields.Many2one('product.product', required=True, index=True)
    internal_reference = fields.Char(related='product_id.default_code')
    category_id = fields.Many2one('product.category', index=True)
    policy_id = fields.Many2one('gt.markdown.policy', index=True)
    uom_id = fields.Many2one('uom.uom', required=True)
    result_status = fields.Selection(STATUSES, string='Proposal Eligibility', index=True)
    exception_code = fields.Char()
    exception_message = fields.Text(string='Review Reason')
    source_basis_hash = fields.Char(readonly=True)
    valid_cost = fields.Boolean(string='Valid Estimated Cost')
    for name in ('total_warehouse_available_qty', 'reserved_qty', 'eligible_aging_qty', 'unknown_age_qty',
                 'oldest_estimated_age_days', 'weighted_average_age_days', 'estimated_unit_cost',
                 'suggested_discount_pct', 'minimum_margin_pct'):
        locals()[name] = fields.Float(aggregator=False)
    for name in ('available_cost_value', 'aging_cost_value', 'eligible_cost_value'):
        locals()[name] = fields.Monetary(aggregator=False)
    for name in BUCKETS:
        locals()['bucket_' + name + '_qty'] = fields.Float(aggregator=False)
    del name

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Analysis lines are generated by a stock refresh.'))

    def write(self, values):
        raise AccessError(_('Analysis lines cannot be edited.'))

    def unlink(self):
        raise AccessError(_('Analysis lines cannot be deleted manually.'))


class CampaignAnalytics(models.Model):
    _inherit = 'gt.markdown.campaign'
    report_exception_count = fields.Integer(string='Recorded Proposal / Publication Exceptions', compute='_compute_reporting_exceptions')
    report_publication_at = fields.Datetime(compute='_compute_publication_metadata', compute_sudo=False, store=True, index=True)
    report_publisher_id = fields.Many2one('res.users', compute='_compute_publication_metadata', compute_sudo=False, store=True)

    @api.depends('publication_ids.published_at', 'publication_ids.published_by_id')
    def _compute_publication_metadata(self):
        for c in self:
            p = c.publication_ids[:1]
            c.report_publication_at = p.published_at if p else False
            c.report_publisher_id = p.published_by_id if p else False

    @api.depends('line_ids.validation_status', 'publication_ids.exception_ids.resolved_at')
    def _compute_reporting_exceptions(self):
        for c in self:
            c.report_exception_count = len(c.line_ids.filtered(lambda l: l.validation_status != 'eligible')) + len(
                c.publication_ids.exception_ids.filtered(lambda e: not e.resolved_at))

    for name in TOTALS + ('original_profit', 'original_margin', 'proposed_margin', 'profit_reduction', 'margin_reduction'):
        locals()['report_' + name] = fields.Float(
            string='Estimated ' + name.removeprefix('total_').replace('_', ' ').title(),
            compute='_compute_report_financials', compute_sudo=False, store=True,
            aggregator=False)
    del name

    def _report_rows(self):
        self.ensure_one()
        self._scope()
        # Approval evidence remains authoritative even after expiry/cancellation.
        if self.approval_snapshot_id:
            self.approval_snapshot_id.check_access('read')
            return self.approval_snapshot_id.payload['lines']
        return [line._payload() for line in self.line_ids]

    @api.depends('approval_snapshot_id', 'line_ids.validation_status',
                 *['line_ids.' + source for source in SUMMARY.values()])
    def _compute_report_financials(self):
        for campaign in self:
            data = aggregate(campaign._report_rows(),campaign.currency_rounding)
            for name, value in data.items():
                campaign['report_' + name] = value


class InventoryBucket(models.Model):
    _name = 'gt.markdown.inventory.bucket'
    _description = 'Available Quant Age Bucket within an Inventory Analysis'
    line_id = fields.Many2one('gt.markdown.inventory.line', required=True, ondelete='cascade', index=True)
    snapshot_id = fields.Many2one(related='line_id.snapshot_id', store=True, index=True)
    company_id = fields.Many2one(related='line_id.company_id', store=True, index=True)
    warehouse_id = fields.Many2one(related='line_id.warehouse_id', store=True)
    product_id = fields.Many2one(related='line_id.product_id')
    category_id = fields.Many2one(related='line_id.category_id', store=True, index=True)
    uom_id = fields.Many2one(related='line_id.uom_id', store=True)
    currency_id = fields.Many2one(related='line_id.currency_id')
    analysis_at = fields.Datetime(related='line_id.analysis_at')
    calculation_basis = fields.Text(related='line_id.calculation_basis')
    bucket = fields.Selection(list(zip(BUCKETS, BUCKET_LABELS)), required=True, index=True)
    available_qty = fields.Float(aggregator=False)
    estimated_cost_value = fields.Monetary(aggregator=False)
    valid_cost = fields.Boolean(related='line_id.valid_cost')

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Bucket results are generated by Refresh Inventory Analysis.'))

    def write(self, values):
        raise AccessError(_('Bucket results cannot be edited.'))

    def unlink(self):
        raise AccessError(_('Bucket results cannot be deleted manually.'))


class PublicationMarginReport(models.Model):
    _inherit = 'gt.markdown.publication.line'
    report_current_floor = fields.Float(string='Last Observed Applicable Floor', related='current_margin_floor', aggregator=False)
    report_margin_shortfall = fields.Float(compute='_compute_margin_reporting', aggregator=False)
    report_margin_violation = fields.Boolean(compute='_compute_margin_reporting')
    report_last_checked = fields.Datetime(string='Margin Observation Timestamp', related='current_margin_checked_at')

    @api.depends('current_margin_floor', 'current_gross_margin', 'publication_id.exception_ids.resolved_at',
                 'publication_id.publication_status','publication_id.approved_date_end')
    def _compute_margin_reporting(self):
        for line in self:
            line.report_margin_shortfall = max(0, line.current_margin_floor-line.current_gross_margin)
            line.report_margin_violation = bool(line.publication_id.publication_status in ('scheduled','active')
                and line.publication_id.approved_date_end >= fields.Datetime.now()
                and any(not e.resolved_at and e.exception_key == 'margin:%s' % line.id
                        for e in line.publication_id.exception_ids))


class PublicationExceptionReport(models.Model):
    _inherit = 'gt.markdown.publication.exception'
    report_severity = fields.Selection([('critical', 'Critical'), ('warning', 'Warning'), ('information', 'Information')],
                                       compute='_compute_exception_reporting')
    report_campaign_id = fields.Many2one(related='publication_id.campaign_id')
    report_reviewer_id = fields.Many2one(related='publication_id.campaign_id.approved_by_id')
    report_product_id = fields.Many2one('product.product', compute='_compute_exception_reporting')
    report_next_action = fields.Char(compute='_compute_exception_reporting')

    @api.depends('exception_key', 'publication_id.publication_line_ids')
    def _compute_exception_reporting(self):
        for e in self:
            margin = e.exception_key.startswith(('margin:', 'cost:'))
            e.report_severity = 'warning' if margin else 'critical'
            e.report_next_action = (_('Open campaign and review current cost and margin. Approved price remains unchanged.') if margin
                else _('Open campaign and run Check Publication Integrity. Review pricing conflicts or cancel through the protected workflow.'))
            parts = e.exception_key.split(':')
            line_id = int(parts[-1]) if len(parts)==2 and parts[-1].isdigit() else 0
            line = e.publication_id.publication_line_ids.filtered(lambda l: l.id==line_id)
            e.report_product_id = line.product_id


class PublicationIntegrityReport(models.Model):
    _inherit = 'gt.markdown.publication'
    report_observed_rule_count = fields.Integer(compute='_compute_observed_rules')

    @api.depends('publication_line_ids.generated_pricelist_item_id')
    def _compute_observed_rules(self):
        for publication in self:
            publication.report_observed_rule_count = len(publication.publication_line_ids.generated_pricelist_item_id)


class ReportingCompanyCurrency(models.Model):
    _inherit = 'res.company'

    def write(self, values):
        if values.get('currency_id'):
            changed = self.filtered(lambda c: c.currency_id.id != values['currency_id'])
            if changed:
                changed.check_access('write')
                self.env.cr.execute("SELECT to_regclass('gt_markdown_company_gate')")
                if self.env.cr.fetchone()[0]:
                    for company in changed.sorted('id'):
                        self.env.cr.execute(SQL('INSERT INTO gt_markdown_company_gate (company_id, counter) VALUES (%s, 1) '
                            'ON CONFLICT (company_id) DO UPDATE SET counter = gt_markdown_company_gate.counter + 1', company.id))
                # Only existence in our own cache table is inspected, after native
                # company write authorization. No costs or counts are disclosed.
                # The table may not exist yet during a fresh registry setup.
                for model in ('gt.markdown.inventory.snapshot', 'gt.markdown.campaign'):
                    table = self.env[model]._table
                    self.env.cr.execute('SELECT to_regclass(%s)', [table])
                    if self.env.cr.fetchone()[0]:
                        self.env[model].flush_model(['company_id'])
                        self.env.cr.execute(SQL('SELECT 1 FROM %s WHERE company_id IN %s LIMIT 1', SQL.identifier(table), tuple(changed.ids)))
                        if self.env.cr.fetchone():
                            raise UserError(_('Company currency cannot change while markdown campaigns or saved inventory analyses exist. Keep reporting currencies stable; use a separate company for a different currency.'))
        return super().write(values)


class Dashboard(models.AbstractModel):
    _name = 'gt.markdown.dashboard'
    _description = 'Authorized Stock Markdown Reporting Service'

    @api.model
    def _scope(self, filters):
        if not self.env.user.has_group(PREFIX + 'group_markdown_viewer'):
            raise AccessError(_('Markdown reporting requires the Viewer role.'))
        allowed = {'company_id', 'warehouse_id', 'pricelist_id', 'category_id', 'planner_id',
                   'state', 'period_from', 'period_to', 'minimum_age_days'}
        if not isinstance(filters, dict) or set(filters)-allowed:
            raise ValidationError(_('Unsupported reporting filters.'))
        filters = dict(filters)
        for key in ('company_id', 'warehouse_id', 'pricelist_id', 'category_id', 'planner_id'):
            if filters.get(key) is not None and filters.get(key) is not False:
                if type(filters[key]) is not int or filters[key] <= 0:
                    raise ValidationError(_('Record identifiers must be positive integers.'))
        company = self.env['res.company'].browse(filters.get('company_id') or self.env.company.id)
        if company not in self.env.companies or company not in self.env.user.company_ids:
            raise AccessError(_('Select one authorized company.'))
        company.check_access('read')
        scoped = self.with_context({}, allowed_company_ids=company.ids).with_company(company)
        for key, model in (('warehouse_id', 'stock.warehouse'), ('pricelist_id', 'product.pricelist'),
                           ('category_id', 'product.category'), ('planner_id', 'res.users')):
            if filters.get(key):
                record = scoped.env[model].browse(filters[key]).exists()
                if not record:
                    raise ValidationError(_('A reporting filter no longer exists.'))
                record.check_access('read')
                if key != 'planner_id' and record.company_id and record.company_id != company:
                    raise AccessError(_('Filter belongs to another company.'))
                if key in ('warehouse_id', 'pricelist_id') and (not record.active or record.company_id != company):
                    raise ValidationError(_('Select an active company-owned warehouse and pricelist.'))
                if key == 'pricelist_id' and record.currency_id != company.currency_id:
                    raise ValidationError(_('Reporting requires company-currency pricing.'))
                if key == 'planner_id' and company not in record.company_ids:
                    raise AccessError(_('Planner is outside the selected company.'))
        age = filters.get('minimum_age_days', 30)
        if type(age) is not int or not 0 <= age <= 36500:
            raise ValidationError(_('Age threshold must be between 0 and 36500 days.'))
        filters.update(company_id=company.id, minimum_age_days=age)
        state = filters.get('state')
        if state is not None and state is not False and state != '' and (not isinstance(state,str) or state not in dict(STATES)):
            raise ValidationError(_('Unknown campaign state.'))
        for key in ('period_from', 'period_to'):
            if filters.get(key):
                try:
                    value = fields.Datetime.to_datetime(filters[key])
                    if value.tzinfo:
                        raise ValueError()
                    filters[key] = fields.Datetime.to_string(value)
                except (ValueError, TypeError, AttributeError):
                    raise ValidationError(_('Offer period must use UTC server datetimes.')) from None
        if filters.get('period_from') and filters.get('period_to') and filters['period_from'] > filters['period_to']:
            raise ValidationError(_('Offer period end must follow its start.'))
        return scoped, filters

    def _campaign_domain(self, filters):
        domain = [('company_id', '=', filters['company_id'])]
        for key in ('warehouse_id', 'pricelist_id', 'planner_id', 'state'):
            if filters.get(key):
                domain.append((key, '=', filters[key]))
        if filters.get('category_id'):
            domain.append(('line_ids.category_id', 'child_of', filters['category_id']))
        if filters.get('period_from'):
            domain.append(('date_end', '>=', filters['period_from']))
        if filters.get('period_to'):
            domain.append(('date_start', '<=', filters['period_to']))
        return domain

    def _snapshot_domain(self, filters):
        return [(key, '=', filters[key] if key == 'minimum_age_days' else filters.get(key) or False) for key in
                ('company_id', 'warehouse_id', 'pricelist_id', 'category_id', 'minimum_age_days')]

    def _report_exceptions(self, campaigns, filters, now):
        exceptions = self.env['gt.markdown.publication.exception'].search([
            ('publication_id.campaign_id','in',campaigns.ids),('resolved_at','=',False)])
        if filters.get('category_id'):
            categories = self.env['product.category'].search([('id','child_of',filters['category_id'])])
            exceptions = exceptions.filtered(lambda e: not e.report_product_id or e.report_product_id.categ_id in categories)
        # Retain expired observation history, but do not call it current offer exposure.
        return exceptions.filtered(lambda e: not e.exception_key.startswith(('margin:','cost:'))
            or (e.publication_id.publication_status in ('scheduled','active')
                and e.publication_id.approved_date_end >= now))

    def _current_input_reviews(self, campaigns, rows_by_campaign, snapshot, now):
        """Advisory differences, never approval or an implicit stock scan.

        Reuse the protected workflow's comparison and native catalog/policy APIs.
        Only a newer successful matching stock analysis supplies quantity proof.
        Workflow actions still perform their complete independent validation.
        """
        from .pricing import applies
        candidates = campaigns.filtered(lambda c: c.state in ('draft','submitted','approved','rejected'))
        reasons = {c.id: {_('Returned for revision.')} for c in candidates if c.state=='rejected'}
        product_ids = list({r['product_id'] for c in candidates for r in rows_by_campaign[c.id]})
        if not product_ids:
            return dict(ids=sorted(reasons), records=[], unavailable=0)
        product_model = self.env['product.product'].with_context(active_test=False)
        if not product_model.has_access('read'):
            return dict(ids=sorted(reasons), records=[], unavailable=len(candidates))
        products = product_model.search([('id','in',product_ids),('company_id','in',[False,self.env.company.id]),
                                         ('categ_id.company_id','in',[False,self.env.company.id])])
        try:
            products.read(['standard_price','list_price','active','sale_ok','is_storable','categ_id','uom_id'])
            normal = products.filtered(lambda p: finite(p.list_price))._price_compute('list_price',company=self.env.company,
                                            currency=self.env.company.currency_id,date=now)
        except (AccessError, ValueError, OverflowError, UserError):
            return dict(ids=sorted(reasons), records=[], unavailable=len(candidates))
        by_product = {p.id:p for p in products}
        stock = {l.product_id.id:l for l in snapshot.line_ids} if snapshot and snapshot.analysis_at else {}
        fresh = bool(snapshot and snapshot.analysis_at and not snapshot.failed_at
                     and now-snapshot.analysis_at <= timedelta(hours=24))
        items = self.env['product.pricelist.item']
        ordinary = items.search([('pricelist_id','in',candidates.pricelist_id.ids),('gt_markdown_managed','=',False),
            '|',('date_end','=',False),('date_end','>=',now)]) if items.has_access('read') else items
        rules_by_list = {}
        for item in ordinary:
            rules_by_list.setdefault(item.pricelist_id.id,[]).append(item)
        policies, unavailable = {}, set()
        for c in candidates:
            live = {l.product_id.id:l for l in c.line_ids}
            found = reasons.setdefault(c.id,set())
            try:
                c._validate_scope()
            except AccessError:
                unavailable.add(c.id)
            except (ValidationError, UserError):
                found.add(_('Campaign company, warehouse, pricelist or responsible planner configuration needs review.'))
            for row in rows_by_campaign[c.id]:
                if row['validation_status']!='eligible':
                    found.add(_('Saved proposals contain a validation exception.'))
                product = by_product.get(row['product_id'])
                if not product:
                    unavailable.add(c.id)
                    continue
                if not product.active or not product.sale_ok or not product.is_storable:
                    found.add(_('A product is no longer available for this proposal.'))
                current = dict(row,uom_id=product.uom_id.id)
                if finite(product.standard_price) and product.standard_price>0:
                    current['estimated_unit_cost']=product.standard_price
                else:
                    found.add(_('Current estimated product cost is missing or invalid.'))
                if finite(normal.get(product.id)) and normal[product.id]>0:
                    current['original_unit_price']=normal[product.id]
                else:
                    found.add(_('Current catalog price is missing or invalid.'))
                age = row['weighted_average_age_days']+max(0,(now-c.scan_timestamp).total_seconds()/86400) if c.scan_timestamp else row['weighted_average_age_days']
                line = stock.get(product.id)
                matches = fresh and snapshot.warehouse_id==c.warehouse_id and snapshot.pricelist_id==c.pricelist_id and snapshot.minimum_age_days==c.minimum_age_days
                if matches and line and snapshot.analysis_at >= (row.get('calculation_timestamp') and fields.Datetime.to_datetime(row['calculation_timestamp']) or now):
                    current.update({key:line[key] for key in ('eligible_aging_qty','total_warehouse_available_qty','unknown_age_qty')})
                    if line.source_basis_hash:
                        current.update(source_basis_hash=line.source_basis_hash,
                            weighted_average_age_days=line.weighted_average_age_days,
                            oldest_estimated_age_days=line.oldest_estimated_age_days)
                    age=line.weighted_average_age_days+max(0,(now-snapshot.analysis_at).total_seconds()/86400)
                    if 'pricing' in (line.exception_code or '').split(','):
                        found.add(_('The latest stock analysis reports an unsupported pricing configuration.'))
                elif matches and not line and not snapshot.category_id and snapshot.analysis_at >= (row.get('calculation_timestamp') and fields.Datetime.to_datetime(row['calculation_timestamp']) or now):
                    current.update(eligible_aging_qty=0,total_warehouse_available_qty=0,unknown_age_qty=0)
                if product.categ_id.id not in policies:
                    policies[product.categ_id.id]=self.env['gt.markdown.policy']._resolve_policy(self.env.company,product.categ_id)
                policy=policies[product.categ_id.id]
                rule=policy._resolve_rule(age) if policy else self.env['gt.markdown.policy.line']
                current.update(policy_id=policy.id,policy_line_id=rule.id,
                    minimum_margin_pct=rule.minimum_margin_pct if rule else 0,
                    suggested_discount_pct=rule.suggested_discount_pct if rule else 0,
                    policy_threshold_days=rule.minimum_age_days if rule else 0)
                if product.id in live and live[product.id]._differences(current):
                    found.add(_('Current product, cost, policy or reported stock inputs differ from saved calculations. Validate current data and revise through the campaign workflow.'))
                if self.env.company.account_price_include=='tax_included' or any(applies(r,product) for r in rules_by_list.get(c.pricelist_id.id,[])):
                    found.add(_('Current pricing configuration requires review through publication validation.'))
            if not found: reasons.pop(c.id,None)
        records=[dict(id=c.id,name=c.display_name,state=dict(STATES)[c.state],
            reasons=sorted(reasons[c.id])[:3],checked_at=fields.Datetime.to_string(now),
            analysis_at=fields.Datetime.to_string(snapshot.analysis_at) if fresh else False)
            for c in candidates if c.id in reasons][:10]
        return dict(ids=sorted(reasons),records=records,unavailable=len(unavailable))

    @api.model
    def filter_options(self, company_id=None):
        scoped, filters = self._scope({'company_id': company_id})
        company = scoped.env.company
        def options(model, domain):
            return [{'id': r.id, 'name': r.display_name} for r in scoped.env[model].search(domain, limit=500)]
        warehouses=options('stock.warehouse',[('company_id','=',company.id)])
        pricelists=options('product.pricelist',[('company_id','=',company.id),('currency_id','=',company.currency_id.id)])
        warehouse_ids=[r['id'] for r in warehouses]
        pricelist_ids=[r['id'] for r in pricelists]
        preferred=scoped.env['gt.markdown.inventory.snapshot'].search([('company_id','=',company.id),
            ('warehouse_id','in',warehouse_ids),('pricelist_id','in',pricelist_ids),('category_id','=',False),
            ('minimum_age_days','=',30),('analysis_at','!=',False)],limit=1)
        campaign=scoped.env['gt.markdown.campaign'].search([('company_id','=',company.id),
            ('warehouse_id','in',warehouse_ids),('pricelist_id','in',pricelist_ids)],limit=1) if not preferred else scoped.env['gt.markdown.campaign']
        return dict(company_id=company.id,
            companies=[{'id': c.id, 'name': c.name} for c in self.env.companies],
            warehouses=warehouses,pricelists=pricelists,
            default_warehouse_id=preferred.warehouse_id.id or campaign.warehouse_id.id or (warehouse_ids[0] if warehouse_ids else False),
            default_pricelist_id=preferred.pricelist_id.id or campaign.pricelist_id.id or (pricelist_ids[0] if pricelist_ids else False),
            categories=options('product.category', [('company_id', 'in', [False, company.id])]),
            planners=options('res.users', [('company_ids', 'in', company.id), ('share', '=', False)]),
            states=[{'id': s, 'name': label} for s, label in STATES],
            can_refresh=self.env.user.has_group(PREFIX+'group_markdown_planner'))

    @api.model
    def refresh_inventory(self, filters):
        scoped, filters = self._scope(filters)
        if not self.env.user.has_group(PREFIX+'group_markdown_planner'):
            raise AccessError(_('Only Markdown Planners may refresh stock analysis.'))
        if not filters.get('warehouse_id') or not filters.get('pricelist_id'):
            raise ValidationError(_('Select a warehouse and analysis pricelist before refreshing inventory.'))
        # ACL/record rules are retained, including stock.quant and product cost access.
        for model in ('stock.quant', 'product.product', 'gt.markdown.inventory.snapshot', 'gt.markdown.inventory.line'):
            scoped.env[model].check_access('read')
        # Reuse the existing transaction gate. Concurrent refreshes serialize and
        # Odoo retries stale REPEATABLE READ requests instead of losing evidence.
        scoped.env.cr.execute(SQL('INSERT INTO gt_markdown_company_gate (company_id, counter) VALUES (%s, 1) '
            'ON CONFLICT (company_id) DO UPDATE SET counter = gt_markdown_company_gate.counter + 1', filters['company_id']))
        snapshots = scoped.env['gt.markdown.inventory.snapshot']
        snapshot = snapshots.search(scoped._snapshot_domain(filters), limit=1)
        scope_key = '/'.join(str(filters.get(k) or 0) for k in
                             ('company_id', 'warehouse_id', 'pricelist_id', 'category_id', 'minimum_age_days'))
        if not snapshot:
            snapshot = super(InventorySnapshot, snapshots).create(dict(
                company_id=filters['company_id'], warehouse_id=filters['warehouse_id'],
                pricelist_id=filters['pricelist_id'], category_id=filters.get('category_id'),
                minimum_age_days=filters['minimum_age_days'], scope_key=scope_key))
        try:
            with self.env.cr.savepoint():
                wizard = scoped.env['gt.markdown.scan.wizard'].create(dict(
                    company_id=filters['company_id'], warehouse_id=filters['warehouse_id'],
                    pricelist_id=filters['pricelist_id'], minimum_age_days=filters['minimum_age_days'],
                    category_ids=[(6, 0, [filters['category_id']] if filters.get('category_id') else [])]))
                now = fields.Datetime.now()
                values = wizard._build_results(now)
                lines = scoped.env['gt.markdown.inventory.line']
                data = []
                for value in values:
                    clean = {k: v for k, v in value.items() if k in lines._fields and k not in ('company_id', 'warehouse_id', 'currency_id')}
                    cost = value['estimated_unit_cost']
                    valid = finite(cost) and cost > 0 and 'cost' not in (value.get('exception_code') or '').split(',')
                    clean.update(snapshot_id=snapshot.id, valid_cost=valid,
                        category_id=scoped.env['product.product'].browse(value['product_id']).categ_id.id,
                        available_cost_value=cost*value['total_warehouse_available_qty'] if valid else 0,
                        aging_cost_value=cost*value['eligible_aging_qty'] if valid else 0,
                        eligible_cost_value=cost*value['eligible_aging_qty'] if valid and value['result_status']=='eligible' else 0)
                    data.append(clean)
                super(InventoryLine, snapshot.line_ids).unlink()
                if data:
                    created = super(InventoryLine, lines).create(data)
                    bucket_values = [dict(line_id=line.id, bucket=b, available_qty=line['bucket_'+b+'_qty'],
                        estimated_cost_value=line['bucket_'+b+'_qty']*line.estimated_unit_cost if line.valid_cost else 0)
                        for line in created for b in BUCKETS if line['bucket_'+b+'_qty']]
                    if bucket_values:
                        super(InventoryBucket, scoped.env['gt.markdown.inventory.bucket']).create(bucket_values)
                super(InventorySnapshot, snapshot).write(dict(analysis_at=now, failed_at=False, failure_message=False))
                wizard.unlink()
        except (AccessError, ValidationError, UserError):
            super(InventorySnapshot, snapshot).write(dict(failed_at=fields.Datetime.now(),
                failure_message=_('Stock analysis failed. Check stock access, policy, cost and pricing configuration, then retry.')))
        except Exception:
            _logger.exception('Inventory reporting refresh failed for company %s', filters['company_id'])
            super(InventorySnapshot, snapshot).write(dict(failed_at=fields.Datetime.now(),
                failure_message=_('Stock analysis is unavailable. Ask your administrator to review the server log, then retry.')))
        return scoped.get_dashboard(filters)

    @api.model
    def get_dashboard(self, filters):
        scoped, filters = self._scope(filters)
        return scoped._data(filters)

    def _data(self, filters):
        campaigns = self.env['gt.markdown.campaign'].search(self._campaign_domain(filters))
        if any(c.currency_id != self.env.company.currency_id for c in campaigns):
            raise ValidationError(_('Historical campaigns use a different currency. Narrow the report scope; currency conversion is not supported.'))
        rows_by_campaign = {}
        categories = self.env['product.category']
        if filters.get('category_id'):
            categories = categories.search([('id', 'child_of', filters['category_id'])])
        for campaign in campaigns:
            rows_by_campaign[campaign.id] = [r for r in campaign._report_rows() if not categories or r.get('category_id') in categories.ids]
        estimates = combine_financial_summaries(aggregate(rows_by_campaign[c.id],c.currency_rounding) for c in campaigns)
        now = fields.Datetime.now()
        soon = now+timedelta(days=7)
        state_counts = dict.fromkeys(dict(STATES), 0)
        for c in campaigns:
            state_counts[c.state] += 1
        queue_domains = {
            'starting': [('state', '=', 'scheduled'), ('date_start', '>', now), ('date_start', '<=', soon)],
            'expiring': [('state', 'in', ['scheduled', 'active']), ('date_start', '<=', now), ('date_end', '>=', now), ('date_end', '<=', soon)],
            'unpublished': [('state', '=', 'approved'), ('date_start', '>=', now), ('date_start', '<=', soon)],
            'pending': [('can_review', '=', True)],
            'revision': [('state', '=', 'rejected')],
            'my_tasks': [('workflow_activity_ids.user_id','=',self.env.uid)],
        }
        queues = {}
        for key, domain in queue_domains.items():
            records = self.env['gt.markdown.campaign'].search(self._campaign_domain(filters)+domain)
            queues[key] = dict(count=len(records), records=[dict(id=c.id, name=c.display_name,
                start=fields.Datetime.to_string(c.date_start), end=fields.Datetime.to_string(c.date_end),
                submitted=fields.Datetime.to_string(c.submission_date), planner=c.planner_id.display_name,
                product_count=c.total_product_count, revenue=c.report_total_estimated_clearance_revenue,
                profit=c.report_total_estimated_gross_profit, margin=c.report_proposed_margin,
                waiting_hours=(now-c.submission_date).total_seconds()/3600 if c.submission_date else 0)
                for c in records[:10]])
        exceptions = self._report_exceptions(campaigns, filters, now)
        margin = exceptions.filtered(lambda e: e.exception_key.startswith('margin:'))
        integrity = exceptions - margin
        snapshot = self.env['gt.markdown.inventory.snapshot'].search(self._snapshot_domain(filters), limit=1)
        reviews = self._current_input_reviews(campaigns,rows_by_campaign,snapshot,now)
        inventory = None
        if snapshot and snapshot.analysis_at:
            lines = snapshot.line_ids
            inventory = dict(id=snapshot.id, analysis_at=fields.Datetime.to_string(snapshot.analysis_at),
                variant_count=len(lines),
                stale=bool(snapshot.failed_at or now-snapshot.analysis_at > timedelta(hours=24)),
                failure=snapshot.failure_message, minimum_age_days=snapshot.minimum_age_days,
                calculation_basis=snapshot.calculation_basis,
                available_cost=sum(lines.mapped('available_cost_value')),
                aging_cost=sum(lines.mapped('aging_cost_value')), eligible_cost=sum(lines.mapped('eligible_cost_value')),
                eligible_count=len(lines.filtered(lambda l: l.result_status=='eligible')),
                blocked_count=len(lines.filtered(lambda l: l.result_status not in ('eligible', 'no_markdown'))),
                unknown_count=len(lines.filtered(lambda l: l.unknown_age_qty > 0)),
                cost_exceptions=len(lines.filtered(lambda l: not l.valid_cost)),
                stock_exceptions=len(lines.filtered(lambda l: 'inventory' in (l.exception_code or '').split(','))),
                buckets=[dict(key=b, label=label, value=sum(l['bucket_'+b+'_qty']*l.estimated_unit_cost for l in lines if l.valid_cost))
                         for b, label in zip(BUCKETS, BUCKET_LABELS)])
        mismatches = []
        for c in campaigns.filtered(lambda c: c.state in ('scheduled', 'active', 'expired')):
            effective = 'scheduled' if now < c.date_start else ('expired' if now > c.date_end else 'active')
            if effective != c.state:
                mismatches.append(dict(id=c.id, name=c.display_name, stored=c.state, effective=effective))
        return dict(filters=filters, currency_id=self.env.company.currency_id.id, currency=self.env.company.currency_id.name,
            states=[dict(key=s, label=label, count=state_counts[s]) for s, label in STATES],
            estimates=estimates, inventory=inventory, inventory_failure=snapshot.failure_message if snapshot else False,
            queues=queues, margin_count=len(margin), integrity_count=len(integrity),
            requires_revision_count=len(reviews['ids']),requires_revision_ids=reviews['ids'],
            revision_previews=reviews['records'],current_review_unavailable_count=reviews['unavailable'],
            mismatches=mismatches[:10], mismatch_count=len(mismatches), campaign_count=len(campaigns))

    @api.model
    def drilldown(self, filters, target):
        scoped, filters = self._scope(filters)
        if not isinstance(target,str):
            raise ValidationError(_('Unsupported dashboard navigation target.'))
        domain = scoped._campaign_domain(filters)
        model = 'gt.markdown.campaign'
        now = fields.Datetime.now()
        soon = now+timedelta(days=7)
        if target in dict(STATES):
            domain += [('state', '=', target)]
        elif target == 'pending':
            domain += [('can_review', '=', True)]
        elif target == 'my_tasks':
            domain += [('workflow_activity_ids.user_id','=',scoped.env.uid)]
        elif target == 'starting':
            domain += [('state', '=', 'scheduled'), ('date_start', '>', now), ('date_start', '<=', soon)]
        elif target == 'expiring':
            domain += [('state', 'in', ['scheduled', 'active']), ('date_start', '<=', now), ('date_end', '>=', now), ('date_end', '<=', soon)]
        elif target == 'unpublished':
            domain += [('state', '=', 'approved'), ('date_start', '>=', now), ('date_start', '<=', soon)]
        elif target == 'revision':
            domain = [('id','in',scoped._data(filters)['requires_revision_ids'])]
        elif target in ('margin', 'integrity'):
            campaigns = scoped.env[model].search(domain)
            model = 'gt.markdown.publication.exception'
            exceptions = scoped._report_exceptions(campaigns,filters,now)
            exceptions = exceptions.filtered(lambda e: e.exception_key.startswith('margin:') == (target=='margin'))
            domain = [('id','in',exceptions.ids)]
        elif target in ('inventory', 'aging_inventory', 'eligible_inventory', 'stock_exceptions'):
            snapshot = scoped.env['gt.markdown.inventory.snapshot'].search(scoped._snapshot_domain(filters), limit=1)
            model = 'gt.markdown.inventory.line'
            domain = [('snapshot_id', 'in', snapshot.ids)]
            if target == 'eligible_inventory':
                domain += [('result_status', '=', 'eligible')]
            if target == 'aging_inventory':
                domain += [('eligible_aging_qty', '>', 0)]
            if target == 'stock_exceptions':
                domain += [('result_status', 'not in', ['eligible', 'no_markdown'])]
        elif target == 'campaign_exceptions':
            campaigns = scoped.env[model].search(domain)
            model = 'gt.markdown.campaign.line'
            domain = [('campaign_id', 'in', campaigns.ids), ('validation_status', '!=', 'eligible')]
        elif target == 'campaigns' and filters.get('category_id'):
            campaigns = scoped.env[model].search(domain)
            model = 'gt.markdown.campaign.line'
            domain = [('campaign_id','in',campaigns.ids), ('category_id','child_of',filters['category_id']),
                      ('validation_status','=','eligible')]
        elif target != 'campaigns':
            raise ValidationError(_('Unsupported dashboard navigation target.'))
        scoped.env[model].check_access('read')
        return dict(type='ir.actions.act_window', name=_('Markdown reporting records'), res_model=model,
            view_mode='list,form', views=[(False,'list'), (False,'form')], domain=domain,
            context={'allowed_company_ids': [filters['company_id']]})
