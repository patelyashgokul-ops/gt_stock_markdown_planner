"""Temporary, owner-scoped stock simulation. No inventory or price mutations."""
from collections import defaultdict
import hashlib
import json
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL
from .calculation import STATUSES, BUCKETS, age_days, bucket, financial, finite

INPUTS = {'company_id', 'warehouse_id', 'pricelist_id', 'category_ids', 'product_ids',
          'minimum_age_days', 'minimum_available_qty', 'include_child_categories'}
MONEY = ('estimated_unit_cost', 'original_unit_price', 'minimum_allowed_price', 'proposed_unit_price',
         'inventory_cost_value', 'original_stock_retail_value', 'estimated_clearance_revenue',
         'estimated_gross_profit', 'estimated_markdown_value')
FINANCIAL = MONEY[2:] + ('maximum_allowed_discount_pct', 'original_gross_margin_pct',
                       'proposed_gross_margin_pct', 'estimated_margin_reduction')
BASIS = ('Quant-based estimated stock age; Estimated current product cost; tax-exclusive normal '
         'catalog price including variant extras; standard product UoM. Revenue and profit are '
         'estimates assuming eligible stock sells at the proposed price, not valuation or COGS.')


class ScanWizard(models.TransientModel):
    _name = 'gt.markdown.scan.wizard'
    _description = 'Scan Aging Stock'
    _rec_name = 'warehouse_id'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True,
                                  domain="[('company_id', '=', company_id)]")
    pricelist_id = fields.Many2one('product.pricelist', required=True, check_company=True,
                                 domain="[('company_id', '=', company_id), ('currency_id', '=', currency_id)]")
    currency_id = fields.Many2one(related='company_id.currency_id')
    category_ids = fields.Many2many('product.category', domain="['|', ('company_id', '=', False), ('company_id', '=', company_id)]")
    product_ids = fields.Many2many('product.product', domain="[('is_storable', '=', True), ('sale_ok', '=', True), '|', ('company_id', '=', False), ('company_id', '=', company_id)]")
    minimum_age_days = fields.Integer(default=30, required=True)
    minimum_available_qty = fields.Float(default=1, required=True)
    include_child_categories = fields.Boolean(default=True)
    scan_timestamp = fields.Datetime(readonly=True)
    scan_status = fields.Selection([('draft', 'Not Scanned'), ('done', 'Scanned')], default='draft', readonly=True)
    line_ids = fields.One2many('gt.markdown.scan.line', 'wizard_id', readonly=True)
    summary = fields.Text(compute='_compute_summary')
    calculation_basis = fields.Text(default=BASIS, readonly=True)

    def _authorize(self):
        if not self.env.user.has_group('gt_stock_markdown_planner.group_markdown_planner'):
            raise AccessError(_('Only authorized markdown planners can run scans.'))
        self.check_access('read')
        for wizard in self:
            if wizard.create_uid != self.env.user:
                raise AccessError(_('This scan belongs to another user.'))
            if wizard.company_id not in self.env.companies:
                raise AccessError(_('Scan company must be an allowed company.'))

    def _validate_inputs(self):
        self._authorize()
        for w in self:
            for record in (w.warehouse_id, w.pricelist_id, w.category_ids, w.product_ids):
                record.check_access('read')
            if w.warehouse_id.company_id != w.company_id or w.pricelist_id.company_id != w.company_id:
                raise ValidationError(_('Warehouse and explicitly company-owned pricelist must belong to the scan company.'))
            if w.pricelist_id.currency_id != w.company_id.currency_id:
                raise ValidationError(_('Pricelist must use company currency.'))
            if not w.warehouse_id.active or not w.pricelist_id.active:
                raise ValidationError(_('Warehouse and pricelist must be active.'))
            if w.minimum_age_days < 0 or not finite(w.minimum_available_qty) or w.minimum_available_qty <= 0:
                raise ValidationError(_('Age must be non-negative and minimum quantity finite and positive.'))
            if any(c.company_id and c.company_id != w.company_id for c in w.category_ids | w.product_ids.categ_id):
                raise ValidationError(_('Categories must be shared or belong to the selected company.'))
            if any((p.company_id and p.company_id != w.company_id) or not p.active or not p.is_storable or not p.sale_ok for p in w.product_ids):
                raise ValidationError(_('Selected products must be active, saleable inventory products of the selected company.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(set(vals) - INPUTS for vals in vals_list):
            raise AccessError(_('Scan outputs cannot be supplied by clients.'))
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        records = super(ScanWizard, clean).create(vals_list)
        records._validate_inputs()
        return records

    def _lock(self):
        self._authorize()
        if not self.ids:
            return
        self.env.cr.execute(SQL('SELECT id FROM gt_markdown_scan_wizard WHERE id IN %s ORDER BY id FOR UPDATE', tuple(self.ids)))
        self.invalidate_recordset()

    def write(self, vals):
        self._lock()
        if set(vals) - INPUTS:
            raise AccessError(_('Scan outputs are calculated by the server.'))
        with self.env.cr.savepoint():
            result = super().write(vals)
            self._validate_inputs()
            for w in self:
                w.line_ids.unlink()
            super().write({'scan_status': 'draft', 'scan_timestamp': False})
        return result

    def unlink(self):
        # Native transient autovacuum deletes expired rows as superuser; no read bypass.
        if not self.env.su:
            self._authorize()
        return super().unlink()

    @api.depends('line_ids.result_status', 'line_ids.selected', 'line_ids.proposed_discount_pct')
    def _compute_summary(self):
        for w in self:
            if not w.id:
                w.summary = 'Configure filters and run a scan.'
                continue
            w._authorize()
            lines = w.line_ids
            eligible = lines.filtered(lambda l: l.result_status == 'eligible')
            selected = eligible.filtered('selected')
            parts = ['%d variants; %d eligible; %d blocked; %d no markdown required.' % (
                len(lines), len(eligible), len(lines.filtered(lambda l: l.result_status not in ('eligible', 'no_markdown'))),
                len(lines.filtered(lambda l: l.result_status == 'no_markdown')))]
            for code in ('margin', 'unknown_age', 'missing_policy', 'cost'):
                parts.append('%s: %d' % (dict(STATUSES)[code], len(lines.filtered(lambda l: code in (l.exception_code or '').split(',')))))
            for label, records in [('Eligible estimates', eligible), ('Selected estimates', selected)]:
                parts.append('%s (%s): cost %s; revenue %s; gross profit %s; markdown %s' % (
                    label, w.currency_id.name, *[w.currency_id.format(sum(records.mapped(f))) for f in (
                        'inventory_cost_value', 'estimated_clearance_revenue', 'estimated_gross_profit', 'estimated_markdown_value')]))
            w.summary = '\n'.join(parts)

    def _build_results(self, timestamp):
        self.ensure_one()
        self._validate_inputs()
        return self._calculate_results(timestamp)

    def _calculate_results(self, timestamp):
        """Private shared calculation service; callers must authorize and validate scope first."""
        self.ensure_one()
        # Fix selected company as primary and sole allowed company for every stock/cost/price read.
        w = self.with_context({}, allowed_company_ids=self.company_id.ids).with_company(self.company_id)
        locations = w.env['stock.location'].with_context(active_test=False).search([
            ('id', 'child_of', w.warehouse_id.view_location_id.id), ('usage', '=', 'internal'),
            ('company_id', 'in', [False, w.company_id.id]),
            ('warehouse_id', '=', w.warehouse_id.id)])
        domain = [('company_id', '=', w.company_id.id), ('owner_id', '=', False),
                  ('location_id', 'in', locations.ids), ('product_id.active', '=', True),
                  ('product_id.is_storable', '=', True), ('product_id.sale_ok', '=', True),
                  ('product_id.company_id', 'in', [False, w.company_id.id]),
                  '|', ('product_id.categ_id', '=', False),
                  ('product_id.categ_id.company_id', 'in', [False, w.company_id.id])]
        if w.product_ids:
            domain.append(('product_id', 'in', w.product_ids.ids))
        if w.category_ids:
            domain.append(('product_id.categ_id', 'child_of' if w.include_child_categories else 'in', w.category_ids.ids))
        quants = w.env['stock.quant'].search(domain)
        grouped = defaultdict(list)
        for quant in quants:
            grouped[quant.product_id.id].append(quant)
        products = w.env['product.product'].browse(list(grouped))
        # Catalog fallback is the baseline. Ignore expired history, managed offers,
        # and unrelated products; publication checks the approved offer interval.
        from .pricing import applies
        all_rules = w.env['product.pricelist.item'].search([('pricelist_id', '=', w.pricelist_id.id)])
        normal = products._price_compute('list_price', company=w.company_id, currency=w.currency_id, date=timestamp)
        native = w.pricelist_id._compute_price_rule(products, 1, date=timestamp)
        policy_cache, values = {}, []
        for product in products:
            # Dated managed offers and expired history do not change the catalog
            # baseline. Publication separately checks its exact approved interval.
            pricing_rules = any(applies(r, product) and not r.gt_markdown_managed
                and (not r.date_end or r.date_end >= timestamp) for r in all_rules)
            errors, buckets = {}, dict.fromkeys(BUCKETS, 0.0)
            total = eligible = unknown = weighted = oldest = 0.0
            uom = product.uom_id
            for quant in grouped[product.id]:
                qty, reserved = quant.quantity, quant.reserved_quantity
                if not finite(qty) or not finite(reserved):
                    errors['inventory'] = 'Non-finite quant quantity or reservation.'
                    continue
                available = qty - reserved
                total += available  # Include negative quants; never overstate net warehouse availability.
                if uom.compare(qty, 0) < 0 or uom.compare(reserved, 0) < 0 or uom.compare(reserved, qty) > 0:
                    errors['inventory'] = 'Negative stock or inconsistent reservations require inventory review.'
                if uom.compare(available, 0) <= 0:
                    continue
                age = age_days(quant.in_date, timestamp)
                buckets[bucket(age)] += available
                if age is None:
                    unknown += available
                    errors['unknown_age'] = 'Available stock has missing, invalid or future incoming dates.'
                elif age >= w.minimum_age_days:
                    eligible += available
                    weighted += available * age
                    oldest = max(oldest, age)
            if uom.compare(total, 0) <= 0 and not errors:
                continue  # Fully reserved/empty variants are not candidates.
            if uom.compare(eligible, w.minimum_available_qty) < 0:
                errors['quantity'] = 'Eligible aging stock is below the minimum available quantity.'
            average = weighted / eligible if eligible else 0.0
            if product.categ_id.id not in policy_cache:
                policy_cache[product.categ_id.id] = w.env['gt.markdown.policy']._resolve_policy(w.company_id, product.categ_id)
            policy = policy_cache[product.categ_id.id]
            rule = policy._resolve_rule(average) if policy else w.env['gt.markdown.policy.line']
            if not rule:
                errors['missing_policy'] = 'No active policy and applicable age rule.'
            taxes = product.taxes_id.filtered(lambda t: t.company_id == w.company_id)
            if pricing_rules or any(t.price_include for t in taxes.flatten_taxes_hierarchy()) or w.company_id.account_price_include == 'tax_included':
                errors['pricing'] = 'Requires a company-owned catalog-fallback pricelist without applicable ordinary current/future rules and a tax-exclusive catalog basis.'
            price, cost = normal[product.id], product.standard_price
            if product.cost_currency_id != w.currency_id:
                errors['cost'] = 'Unsupported cost currency basis.'
            native_rule = w.env['product.pricelist.item'].browse(native[product.id][1])
            if not pricing_rules and not native_rule.gt_markdown_managed and (native[product.id][1] or abs(native[product.id][0] - price) > 1e-9):
                errors['pricing'] = 'Native pricelist baseline differs from normal catalog price.'
            vals = dict(wizard_id=w.id, company_id=w.company_id.id, warehouse_id=w.warehouse_id.id,
                        product_id=product.id, currency_id=w.currency_id.id, uom_id=uom.id,
                        available_qty=eligible, total_warehouse_available_qty=total, eligible_aging_qty=eligible,
                        reserved_qty=sum(q.reserved_quantity for q in grouped[product.id] if finite(q.reserved_quantity)),
                        unknown_age_qty=unknown, oldest_estimated_age_days=oldest, weighted_average_age_days=average,
                        policy_id=policy.id, policy_line_id=rule.id, policy_threshold_days=rule.minimum_age_days if rule else 0,
                        suggested_discount_pct=rule.suggested_discount_pct if rule else 0,
                        proposed_discount_pct=rule.suggested_discount_pct if rule else 0,
                        minimum_margin_pct=rule.minimum_margin_pct if rule else 0,
                        estimated_unit_cost=cost if finite(cost) else 0, original_unit_price=price if finite(price) else 0,
                        calculation_timestamp=timestamp, selected=False,
                        source_exception_code=','.join(errors), source_exception_message='\n'.join(errors.values()))
            for name, qty in buckets.items():
                vals['bucket_' + name + '_qty'] = qty
            # Receipt provenance detects changed stock-age evidence without treating
            # a write_date or ordinary passage of time as a material change.
            vals['source_basis_hash'] = hashlib.sha256(json.dumps({
                'category': product.categ_id.id, 'uom': product.uom_id.id,
                'quant_dates': sorted((q.id, q.location_id.id, fields.Datetime.to_string(q.in_date),
                    uom.round(q.quantity) if finite(q.quantity) else str(q.quantity),
                    uom.round(q.reserved_quantity) if finite(q.reserved_quantity) else str(q.reserved_quantity)) for q in grouped[product.id]),
                'tax_basis': sorted((t.id, t.price_include) for t in taxes),
                'rounding': w.currency_id.rounding,
            }, sort_keys=True).encode()).hexdigest()
            calculated, financial_errors = financial(price, cost, vals['proposed_discount_pct'], vals['minimum_margin_pct'], eligible, w.currency_id)
            errors.update(financial_errors)
            vals.update(calculated)
            vals.update(w.env['gt.markdown.scan.line']._classification(errors))
            values.append(vals)
        return values

    def action_scan(self):
        self.ensure_one()
        self._lock()
        with self.env.cr.savepoint():
            timestamp = fields.Datetime.now()
            values = self._build_results(timestamp)
            self.line_ids.unlink()
            # Private ORM path; clients cannot supply calculated data through create or context.
            line_model = self.env['gt.markdown.scan.line'].with_context({}, allowed_company_ids=self.company_id.ids)
            super(ScanLine, line_model).create(values)
            super(ScanWizard, self).write({'scan_status': 'done', 'scan_timestamp': timestamp})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'current'}

    def action_results(self):
        self.ensure_one()
        self._authorize()
        return {'type': 'ir.actions.act_window', 'name': _('Scan Results'), 'res_model': 'gt.markdown.scan.line',
                'view_mode': 'list,form', 'domain': [('wizard_id', '=', self.id)]}

    def action_select_eligible(self):
        self.ensure_one()
        self._lock()
        self.line_ids.filtered(lambda l: l.result_status == 'eligible').write({'selected': True})
        return True

    def action_clear_selection(self):
        self.ensure_one()
        self._lock()
        self.line_ids.write({'selected': False})
        return True

    def _validated_proposals(self):
        """Phase 3 contract: private server method, fresh comparison, never approval evidence."""
        self.ensure_one()
        self._lock()
        self._validate_inputs()
        selected = self.line_ids.filtered('selected')
        if not selected:
            raise ValidationError(_('Select at least one eligible proposal.'))
        fresh = {v['product_id']: v for v in self._build_results(fields.Datetime.now())}
        result = []
        for line in selected:
            line._authorize()
            current = fresh.get(line.product_id.id)
            keys = ('total_warehouse_available_qty', 'eligible_aging_qty', 'estimated_unit_cost',
                    'original_unit_price', 'policy_id', 'policy_line_id', 'minimum_margin_pct',
                    'suggested_discount_pct', 'policy_threshold_days', 'weighted_average_age_days',
                    'oldest_estimated_age_days', 'uom_id', 'source_basis_hash')
            if not current or any(current[k] != (line[k].id if line._fields[k].type == 'many2one' else line[k]) for k in keys):
                raise ValidationError(_('%s: stock, cost or policy changed. Rescan and review selections.', line._proposal_label()))
            if current['source_exception_code']:
                raise ValidationError(_('%s: current stock or pricing validation failed: %s. Rescan.', line._proposal_label(), current['source_exception_message']))
            amounts, errors = financial(current['original_unit_price'], current['estimated_unit_cost'],
                                        line.proposed_discount_pct, current['minimum_margin_pct'],
                                        current['eligible_aging_qty'], self.currency_id)
            if errors or line.result_status != 'eligible':
                raise ValidationError(_('%s: selected proposal is no longer eligible: %s. Rescan or revise its discount.', line._proposal_label(),
                    '; '.join(errors.values()) or line.exception_message))
            current.update(amounts, proposed_discount_pct=line.proposed_discount_pct,
                           pricelist_id=self.pricelist_id.id, scan_timestamp=self.scan_timestamp,
                           calculation_basis=BASIS, policy_name=line.policy_id.name,
                           result_status='eligible', validation_status='eligible', selected=True,
                           exception_code=False, exception_message=False,
                           requires_independent_revalidation=True)
            result.append(current)
        return result


class ScanLine(models.TransientModel):
    _name = 'gt.markdown.scan.line'
    _description = 'Aging Stock Scan Result'
    _rec_name = 'product_id'
    _order = 'product_id, id'
    _check_company_auto = True
    _product_unique = models.Constraint('UNIQUE(wizard_id, product_id)', 'One result per product variant per scan.')

    wizard_id = fields.Many2one('gt.markdown.scan.wizard', required=True, ondelete='cascade', readonly=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, readonly=True)
    product_id = fields.Many2one('product.product', required=True, readonly=True)
    product_tmpl_id = fields.Many2one(related='product_id.product_tmpl_id')
    category_id = fields.Many2one(related='product_id.categ_id')
    currency_id = fields.Many2one('res.currency', required=True, readonly=True)
    uom_id = fields.Many2one('uom.uom', required=True, readonly=True)
    policy_id = fields.Many2one('gt.markdown.policy', readonly=True)
    policy_line_id = fields.Many2one('gt.markdown.policy.line', readonly=True)
    policy_threshold_days = fields.Integer(readonly=True)
    for _field in ('available_qty', 'total_warehouse_available_qty', 'eligible_aging_qty', 'unknown_age_qty'):
        locals()[_field] = fields.Float(readonly=True, digits='Product Unit')
    oldest_estimated_age_days = fields.Integer(readonly=True)
    weighted_average_age_days = fields.Float(readonly=True)
    reserved_qty = fields.Float(readonly=True, digits='Product Unit')
    for _field in ('suggested_discount_pct', 'minimum_margin_pct', 'maximum_allowed_discount_pct',
                   'original_gross_margin_pct', 'proposed_gross_margin_pct', 'estimated_margin_reduction'):
        locals()[_field] = fields.Float(readonly=True)
    proposed_discount_pct = fields.Float()
    # Cost may have sub-currency precision: Monetary would round it on ORM insertion,
    # changing a later manual recalculation's margin floor. Preserve native cost precision.
    estimated_unit_cost = fields.Float(readonly=True)
    original_unit_price = fields.Float(readonly=True)
    for _field in MONEY[2:]:
        locals()[_field] = fields.Monetary(readonly=True)
    for _bucket in BUCKETS:
        locals()['bucket_' + _bucket + '_qty'] = fields.Float(readonly=True, digits='Product Unit')
    del _field, _bucket
    selected = fields.Boolean()
    result_status = fields.Selection(STATUSES, readonly=True, index=True)
    exception_code = fields.Char(readonly=True)
    exception_message = fields.Text(readonly=True)
    source_exception_code = fields.Char(readonly=True)
    source_exception_message = fields.Text(readonly=True)
    source_basis_hash = fields.Char(readonly=True)
    calculation_timestamp = fields.Datetime(readonly=True)

    def _proposal_label(self):
        self.ensure_one()
        return self.product_id.display_name if self.product_id.has_access('read') else _('Variant #%s', self.product_id.id)

    @api.model
    def _classification(self, errors):
        codes = [code for code, label in STATUSES if code in errors]
        return dict(result_status=codes[0] if codes else 'eligible', exception_code=','.join(codes),
                    exception_message='\n'.join(errors[c] for c in codes))

    def _authorize(self):
        self.check_access('read')
        self.wizard_id._authorize()
        if any(l.create_uid != self.env.user or l.company_id != l.wizard_id.company_id for l in self):
            raise AccessError(_('Result ownership or company mismatch.'))

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Results can only be generated by a scan.'))

    def write(self, vals):
        self._authorize()
        self.wizard_id._lock()
        self.invalidate_recordset()
        if set(vals) - {'proposed_discount_pct', 'selected'}:
            raise AccessError(_('Only proposed discount and eligible selection can be edited.'))
        if 'proposed_discount_pct' in vals and (not finite(vals['proposed_discount_pct']) or not 0 <= vals['proposed_discount_pct'] < 100):
            raise ValidationError(_('Proposed discount must be finite, at least zero and below 100%.'))
        with self.env.cr.savepoint():
            for line in self:
                updates = dict(vals)
                if 'proposed_discount_pct' in vals:
                    amounts, errors = financial(line.original_unit_price, line.estimated_unit_cost,
                                                vals['proposed_discount_pct'], line.minimum_margin_pct,
                                                line.eligible_aging_qty, line.currency_id)
                    source = dict(zip((line.source_exception_code or '').split(','), (line.source_exception_message or '').split('\n')))
                    errors.update({k: v for k, v in source.items() if k})
                    updates.update(dict.fromkeys(FINANCIAL, 0), **amounts)
                    updates.update(self._classification(errors), calculation_timestamp=fields.Datetime.now())
                    if updates['result_status'] != 'eligible':
                        updates['selected'] = False
                status = updates.get('result_status', line.result_status)
                if vals.get('selected') and status != 'eligible':
                    raise ValidationError(_('Only eligible results may be selected.'))
                super(ScanLine, line).write(updates)
        return True

    def unlink(self):
        if not self.env.su:
            self._authorize()
        return super().unlink()

