# Stock Markdown Planner

Golok Technology · Odoo 20 Community · Version 20.0.5.0.0 · USD 129 · OPL-1

Plan clearance offers using estimated stock age, gross margin protection,
independent approval and dated native pricelist rules. Revenue, profit and stock
exposure are planning estimates, not achieved business results.

## Installation

Use Odoo 20 Community with its supported Python and PostgreSQL environment.
Required standard modules: `stock`, `sale_management`, `mail`, `web`.
Enterprise modules, hosted Odoo Online, POS customizations and website checkout
integrations are outside this release's verified support scope.

1. Back up the database and matching filestore; verify that they can be restored.
2. Extract the distribution ZIP. Place its single `gt_stock_markdown_planner`
   folder inside an administrator-controlled custom addons directory.
3. Add that directory to the server's `addons_path`, restart Odoo and update the
   Apps list in developer mode. Install **Stock Markdown Planner**.
4. Enable native Sales **Pricelists**. Configure a dedicated clearance pricelist
   explicitly owned by the company, using the company currency.
5. Assign roles and allowed companies. Configure and activate policies before
   scanning. Installation alone does not publish offers.

Deployment administrators may instead install with the usual Odoo CLI:
`odoo-bin -c <server.conf> -d <database> -i gt_stock_markdown_planner --stop-after-init`.
Restart the regular server afterwards. Never expose database credentials in a
shell command or support ticket.

## Roles and companies

| Role | Intended use |
|---|---|
| Viewer | Read authorized campaigns, financial reports and history |
| Planner | Scan stock, refresh dashboard inventory analysis, prepare and submit proposals |
| Approver | Independently approve/reject; validate, publish and cancel offers |
| Admin | Configure policies and use Planner/Approver functions |

Admin access does not waive independent approval. The campaign creator,
responsible planner and submitter cannot approve their own proposal. Assign a
different manager with access to the same company. Native Sales/Inventory
permissions are separate; give them only where the user's work needs them.
Native export permission is also separate. An internal user without a module
role cannot access its protected financial data.

Use each company's own warehouse, policy, cost, currency and pricelist. Switch
the dashboard company deliberately. Monetary totals are scoped to one company;
the module does not consolidate currencies. Company currency changes are blocked
after campaigns or inventory analyses exist to preserve historical meaning.

## Policies and stock analysis

Open **Configuration → Markdown Policies**. Create a company fallback policy
with no category. Add an age-zero rule and ascending age thresholds; each rule
specifies a suggested discount and minimum gross margin. Activate the policy.
Discounts and margins must be at least zero and below 100%. Duplicate thresholds
and duplicate active policies for the same company/category are refused.

Resolution uses an active exact-category policy first, then the nearest active
ancestor, then the company's fallback. Archived policies are excluded. Missing
policies produce an exception rather than an invented discount.

Open **Operations → Scan Aging Stock**. Select company, one warehouse, clearance
pricelist and optional category/product/age/quantity filters. Run the scan.
Company-owned stock in internal warehouse locations is considered; reserved and
third-party stock are excluded from eligible quantities. Product variants remain
distinct. Stock age is estimated from standard quant incoming datetimes, not
exact FIFO receipt layers. Missing/future dates and negative stock need review.
Age buckets use individual available quants; the policy recommendation uses the
product's eligible weighted age. A scan does not reserve, move or adjust stock.

Review exceptions and proposed discounts. A rule can suggest a discount that is
too deep for today's cost. Reduce the **Proposed Discount** until its minimum
margin passes. Select eligible products and create a persistent Draft campaign.
Unknown age, unsupported pricing, invalid costs and below-margin proposals cannot
be made eligible by changing protected quantities or prices.

## Margin and financial review

All comparisons use tax-exclusive selling prices and estimated current product
cost in the company currency. The supported pricing baseline is the normal
catalog fallback, including variant extras and standard product UoM. Applicable
native pricing rules can prevent publication; review the selected pricelist.

`gross margin % = (selling price − estimated cost) / selling price × 100`

`minimum price = cost / (1 − minimum margin % / 100)`, rounded **up** to the
currency increment. Proposed prices use normal currency rounding and are then
compared to that safe floor. There is no below-margin manager override.

Illustration: price 100, cost 60, quantity 80, minimum margin 25%. A 30% discount
gives price 70 and margin 14.2857%, so it is blocked. A 20% discount gives price
80 and margin 25%. Estimated cost is 4,800; original retail 8,000; revenue 6,400;
gross profit 1,600; markdown value 1,600. These are demonstration assumptions.
Cost 10 at 30% minimum margin requires 14.29 with a 0.01 increment, or 14.30
with a 0.05 increment. Lower prices 14.28 and 14.25 fail respectively.

Campaign totals sum rounded line estimates. Weighted margin is total estimated
gross profit divided by total estimated revenue, not an average of product
percentages. Estimates assume the planned quantities sell at the proposed prices.
They are not accounting valuation, realized revenue or realized profit.

## Campaign, review and publication

Review quantities, prices, costs, margin and all campaign financial estimates.
Set future offer start and end datetimes in your user timezone; Odoo stores UTC.
Submit. An independent manager opens **Reviews → Pending Approvals**, validates
current assumptions and approves or rejects with an actionable reason.

Rejection allows a controlled return to Draft, revision and resubmission. Approved
proposals require approval withdrawal before editing. Submission revisions retain
their assumptions and identities. Changed stock, policies, costs or prices can
make a proposal stale; validate current data, refresh calculations through the
supported workflow and seek approval again. Never edit historical fields.

Approval alone does not create an offer. **Validate Publication / Publish Offer**
rechecks the approved revision, current margin, dates and applicable native rule
conflicts. Resolve ordinary conflicting rules through authorized native pricing
configuration, then repeat validation. Acknowledge the selected pricelist scope.
Successful publication creates fixed rules for the exact approved variants,
prices and dates. Duplicate publication is blocked. All changes are transactional.

## Using, scheduling and ending offers

The customer must intentionally configure and select the clearance pricelist on
the intended sales quotations. The warehouse restricts analysis only: a published
price applies wherever that pricelist is used. Eligible quantity is a planning
estimate, not a promotional quantity cap. No customer pricelist is auto-assigned.

Native pricing uses the quotation's pricing date, product and UoM. Before the
offer's start, normal pricing applies. Both date boundaries are inclusive. After
the end, native fallback resumes where the baseline configuration is unchanged.
Existing confirmed orders and invoices are not automatically repriced.

**Scheduled Offers**, **Active Offers** and the read-only **Offer Calendar** help
review upcoming and expiring offers. Native date validity determines effective
pricing. Scheduled reconciliation updates stored lifecycle states and warnings;
stored status can lag the actual native date effectiveness.

An Approver can **Cancel Published Offer**, entering a meaningful reason. Only
verified owned rules are removed, and publication identifiers/history remain.
Cancellation does not rewrite existing transactions or unrelated native rules.
Expired rules remain evidence. A missing or changed managed rule requires review;
the module does not silently recreate it or guess its ownership.

## Dashboard, exceptions and history

Choose the company, warehouse and pricelist. A Planner uses **Refresh Inventory
Analysis** to capture current exposure. Review its timestamp. Failed refreshes
retain the previous result with a warning; results older than 24 hours are stale.
Invalid costs make totals partial. Reporting cleanup can remove unused inventory
analysis scopes after 30 days; approval/publication evidence is separate.

Dashboard figures distinguish current stock from saved campaign estimates.
Repeated campaigns can plan the same stock. Category-filtered financial cards
use matching lines; campaign reports show whole campaigns. Compare equal scopes.
Do not sum overlapping stock analyses, unlike UoMs, or different currencies.

Reports include **Aging Stock Analysis**, **Campaign Analytics**, margin exceptions,
publication integrity/history and audit history. Count-based native pivots/graphs
avoid mixed-currency monetary consolidation. Include company, currency, UoM and
analysis timestamp in authorized native CSV/XLSX exports.

The Exception Center highlights stock/configuration problems, current-input
changes, approval tasks and publication issues. Use **Check Publication Integrity**
on published campaigns. A cost increase from 60 to 70 at approved price 80 changes
current margin from 25% to 12.5%, raising a 12.5 percentage-point shortfall warning.
Approved price 80 and historical cost 60 remain unchanged. Cost changes do not
automatically raise prices or cancel offers. Investigate and cancel deliberately
where appropriate. Monitoring cannot guarantee margin on every future sale.

Revision, approval, publication, cancellation and audit records are immutable
through application workflows. This is not tamper-proof storage against a database
administrator. Back up and retain evidence according to your own obligations.

## Troubleshooting

| Symptom | Supported action |
|---|---|
| No stock found | Check company, warehouse internal locations, filters, reservations and company ownership; rescan |
| Missing policy | Activate a valid exact/ancestor/fallback company policy with an age-zero rule |
| Invalid cost | An authorized inventory user reviews the company's positive current product cost, then rescan/revalidate |
| Margin violation | Reduce the proposed discount to meet the displayed minimum price; no override exists |
| Unknown stock age | Review native incoming dates and stock consistency; do not invent an age or alter protected scan results |
| Unsupported pricelist | Use an active explicitly company-owned clearance pricelist in company currency; review baseline, taxes and UoM |
| No independent approver | Assign another authorized Approver in the same company who did not prepare or submit the campaign |
| Stale campaign | Validate current data; return/withdraw through the workflow, refresh and resubmit |
| Pricing conflict | Review the displayed ordinary applicable rules; resolve intentionally with native pricing permission |
| Offer not effective | Check selected pricelist, product variant, native pricing date, UoM, dates and publication success |
| Status not reconciled | Check scheduled actions or use the authorized integrity check; native dates still control price |
| Missing generated rule | Review integrity evidence and ownership; request authorized support; do not fabricate replacement evidence |
| Current margin warning | Review current cost/policy and consider controlled cancellation; the approved price stays fixed |
| Access denied | Verify module role, native permissions and allowed company; do not bypass security or use another person's account |

## Upgrade and uninstall precautions

Test each upgrade on a restored database and filestore first. Retain the previous
addon version and independently restorable backup. Stop competing workers during
maintenance, deploy one consistent addon copy, update this module, restart and
verify policies, histories, rules, cron configuration, user roles and assets.
A same-version update is not proof of historical migration compatibility.

Before uninstalling, export required reports, back up database/filestore and cancel
Scheduled/Active offers through the supported workflow. Uninstall checks exact
rule ownership and removes verified managed pricing rules. Inconsistent ownership
blocks uninstall for authorized technical review. Unrelated pricing rules must
remain. Uninstall deletes custom module data including audit history; reinstall
does not restore that history. Never uninstall merely to end one offer.

## Business boundaries and support

The MVP excludes AI/forecasting/autonomous pricing; exact FIFO layers/accounting
valuation; realized sales attribution; automatic inventory clearance, reservations,
transfers, adjustments or revaluation; warehouse/lot prices; enforced quantity caps;
multicurrency campaigns/consolidation; automatic cost-driven price rises or offer
cancellation; below-margin overrides; global manual-discount controls; custom POS,
eCommerce or marketplace integration. It does not guarantee that stock will sell.

Support: [patelyash.gokul@gmail.com](mailto:patelyash.gokul@gmail.com).
Provide module/Odoo version, affected company/campaign reference, reproduction
steps and sanitized logs/screenshots. Never send passwords, tokens or customer
data unnecessarily. No support response SLA is promised here.

Request a demonstration: [Schedule Demo - Stock Markdown Planner](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Stock%20Markdown%20Planner&body=Hello%20Golok%20Technology%2C%0A%0AI%20would%20like%20to%20schedule%20a%20demonstration%20of%0AStock%20Markdown%20Planner.%0A%0APlease%20share%20the%20available%20demonstration%20options.%0A%0AThank%20you.).
This is an email request, not a hosted live demo.
