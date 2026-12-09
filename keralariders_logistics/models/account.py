import logging
from datetime import date, datetime, timezone as dt_timezone

from markupsafe import Markup
from odoo import models, fields, api, _
from odoo.exceptions import AccessError, UserError
from odoo.tools import html_escape
from odoo.tools.misc import format_date

_logger = logging.getLogger(__name__)

# Posted transfers that increase the seller's pending COD.
_COD_CREDIT_TYPES = ('cod_payment', 'cod_pickup', 'cod_adjustment')
# Posted transfers that reduce it. A hub-network return is included so a COD
# credited on pickup is taken back when the parcel comes home. Pending may
# go negative after that; the amount available to withdraw stays at zero.
_COD_SETTLEMENT_TYPES = (
    'cod_clearance', 'cod_withdrawal', 'other', 'cod_return',
)

# India Post COD withdrawal charge, stored as a percent: 2.0 means 2%.
COD_SETTLEMENT_CHARGE_PARAM = 'keralariders_logistics.cod_settlement_charge_percent'
DEFAULT_COD_SETTLEMENT_CHARGE_PERCENT = 2.0
# KeralaXpress hub-network COD withdrawal charge. 1.0 means 1%.
HUB_COD_SETTLEMENT_CHARGE_PARAM = (
    'keralariders_logistics.hub_cod_settlement_charge_percent'
)
DEFAULT_HUB_COD_SETTLEMENT_CHARGE_PERCENT = 1.0

_MONTH_ABBR = (
    '', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
)


class BankCashAccount(models.Model):
    _name = "logistics.account"
    _description = 'Bank/Cash Account'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = "name,create_date"

    name = fields.Char(string="Account Name", required=True)
    currency_id = fields.Many2one(
        'res.currency', string='Currency',
        default=lambda self: self.env.company.currency_id.id,
    )
    account_type = fields.Selection(
        selection=[
            ('bank', 'Bank'),
            ('cash', 'Cash'),
            ('cod_customer', 'COD Customer Account'),
            ('seller', 'Seller Account'),
            ('hub', 'Hub Cash Account'),
            ('company', 'Company Account'),
        ],
        required=True,
        string="Account Type",
        default="bank",
    )
    reference = fields.Text(string="Account Reference")
    hub_id = fields.Many2one('logistics.hub', string="Related Hub", index=True, ondelete='set null')
    seller_id = fields.Many2one('logistics.seller', string="Related Seller", index=True, ondelete='set null')
    balance = fields.Monetary(string='Balance', compute="_compute_balance", currency_field='currency_id')

    def _compute_balance(self):
        for account in self:
            account.balance = sum(account.transaction_ids.mapped('amount'))

    total_credit = fields.Float(string='Total Credit', compute='_compute_total_credit')
    total_debit = fields.Float(string='Total Debit', compute='_compute_total_debit')

    def _compute_total_credit(self):
        for account in self:
            total_credit = sum(
                line.amount for line in account.transaction_ids if line.transaction_type == 'credit'
            )
            account.total_credit = total_credit

    def _compute_total_debit(self):
        for account in self:
            total_debit = sum(
                line.amount for line in account.transaction_ids if line.transaction_type == 'debit'
            )
            account.total_debit = total_debit

    def action_view_transfers(self):
        self.ensure_one()
        return {
            'name': 'Account Transfer',
            'type': 'ir.actions.act_window',
            'res_model': 'logistics.account.transfer',
            'view_mode': 'list,form',
            'domain': ['|', ('from_account_id', '=', self.id), ('to_account_id', '=', self.id)],
            'context': {'default_from_account_id': self.id, 'default_to_account_id': self.id},
        }

    def action_view_transactions(self):
        self.ensure_one()
        return {
            'name': 'Account Transactions',
            'type': 'ir.actions.act_window',
            'res_model': 'logistics.account.transaction',
            'view_mode': 'list,form',
            'domain': [('account_id', '=', self.id)],
            'context': {'default_account_id': self.id},
        }

    transaction_ids = fields.One2many('logistics.account.transaction', 'account_id', string="Transactions")

    transfer_count = fields.Integer(compute="_compute_transfer_count")

    def _compute_transfer_count(self):
        for rec in self:
            rec.transfer_count = self.env['logistics.account.transfer'].search_count([
                '|', ('from_account_id', '=', rec.id), ('to_account_id', '=', rec.id),
            ])

    @api.model
    def get_company_cod_account(self):
        """Resolve the company settlement account (settings → typed company account → bank)."""
        ICP = self.env['ir.config_parameter'].sudo()
        account_id = ICP.get_param('keralariders_logistics.company_cod_account_id')
        if account_id:
            account = self.browse(int(account_id)).exists()
            if account:
                return account
        account = self.search([('account_type', '=', 'company')], limit=1)
        if account:
            return account
        account = self.search([('account_type', '=', 'bank'), ('name', 'ilike', 'company')], limit=1)
        if account:
            return account
        return self.browse()

    @api.model
    def get_indiapost_cod_account(self):
        """The customer-side account India Post COD is collected into.

        Own-network COD moves as physical cash (customer → DE → hub → company),
        so its customer account is the cash or UPI one the DE settles through.
        India Post collects on our behalf and remits to the company, so its
        collection account is a single ledger counterparty rather than anyone's
        cash drawer.
        """
        account = self.sudo().env.ref(
            'keralariders_logistics.account_indiapost_cod_collection',
            raise_if_not_found=False,
        )
        if account:
            return account.sudo()
        account = self.sudo().search([
            ('account_type', '=', 'cod_customer'),
            ('name', 'ilike', 'india post'),
        ], limit=1)
        if account:
            return account
        return self.sudo().create({
            'name': 'India Post COD Collection',
            'account_type': 'cod_customer',
            'reference': 'COD collected by India Post on delivery and remitted '
                         'to KeralaXpress',
        })


class BankCashAccountTransfer(models.Model):
    _name = "logistics.account.transfer"
    _description = 'Bank/Cash Account Transfer'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'

    _ACTIVITY_TYPE_TODO = 'mail.mail_activity_data_todo'

    name = fields.Char(string="Reference", copy=False, default=lambda self: _('New'), readonly="1")
    state = fields.Selection(
        selection=[
            ('draft', 'Draft'),
            ('posted', 'Posted'),
            ('cancelled', 'Cancelled'),
        ],
        string='Status',
        default='posted',
        required=True,
        tracking=True,
        copy=False,
        index=True,
        help='Draft transfers (e.g. COD withdrawals) do not post ledger transactions until approved.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('logistics.account.transfer') or _('New')
            if (
                vals.get('transfer_type') == 'cod_withdrawal'
                and 'cod_charge_percent' not in vals
            ):
                seller = self.env['logistics.seller'].browse(
                    vals.get('related_seller_id'))
                vals['cod_charge_percent'] = self._cod_settlement_charge_percent(
                    seller if seller.exists() else None)
        recs = super().create(vals_list)
        for rec in recs:
            if rec.transfer_type == 'cod_clearance' and rec.cod_clearance_payment_transfer_ids:
                for payment in rec.cod_clearance_payment_transfer_ids:
                    payment.cod_clearance_transfer_id = rec.id
            if rec.transfer_type == 'hub_deposit' and rec.hub_deposit_payment_transfer_ids:
                for payment in rec.hub_deposit_payment_transfer_ids:
                    payment.hub_deposit_transfer_id = rec.id
            if rec.transfer_type == 'hub_banking' and rec.hub_banking_deposit_transfer_ids:
                for deposit in rec.hub_banking_deposit_transfer_ids:
                    deposit.hub_banking_transfer_id = rec.id
                    # Propagate banking link onto underlying COD payments for clearance
                    for payment in deposit.hub_deposit_payment_transfer_ids:
                        payment.hub_banking_transfer_id = rec.id
            if rec.transfer_type == 'cod_withdrawal' and rec.state == 'draft':
                rec._schedule_admin_approval_activities()
                rec._notify_admins_cod_withdrawal_request()
        return recs

    transfer_type = fields.Selection(
        selection=[
            ('cod_payment', 'COD Payment'),
            ('cod_pickup', 'Hub COD Pickup Advance'),
            ('cod_return', 'Hub COD Return Reversal'),
            ('cod_adjustment', 'COD Balance Adjustment'),
            ('hub_deposit', 'Hub Deposit (DE → Hub)'),
            ('hub_banking', 'Hub Banking (Hub → Company)'),
            ('cod_clearance', 'COD Clearance (Company → Seller)'),
            ('cod_withdrawal', 'COD Withdrawal (Company → Seller)'),
            ('other', 'Other'),
        ],
        default='other',
        string="Transfer Type",
    )
    from_account_id = fields.Many2one('logistics.account', string="From Account", required=True)
    to_account_id = fields.Many2one('logistics.account', string="To Account", required=True)
    amount = fields.Monetary(string='Amount', required=True, currency_field='currency_id')
    hub_id = fields.Many2one('logistics.hub', string="Related Hub", index=True)

    @api.onchange('cod_clearance_payment_transfer_ids')
    def _onchange_cod_clearance_payment_transfer_ids(self):
        if self.transfer_type == 'cod_clearance':
            self.amount = sum(self.cod_clearance_payment_transfer_ids.mapped('amount'))

    @api.onchange('hub_deposit_payment_transfer_ids')
    def _onchange_hub_deposit_payment_transfer_ids(self):
        if self.transfer_type == 'hub_deposit':
            self.amount = sum(self.hub_deposit_payment_transfer_ids.mapped('amount'))

    @api.onchange('hub_banking_deposit_transfer_ids')
    def _onchange_hub_banking_deposit_transfer_ids(self):
        if self.transfer_type == 'hub_banking':
            self.amount = sum(self.hub_banking_deposit_transfer_ids.mapped('amount'))

    @api.onchange('amount')
    def _onchange_amount(self):
        if self.amount < 0:
            self.amount = -self.amount

    transfer_date = fields.Date(string='Transfer Date', default=fields.Date.context_today, required=True)
    description = fields.Text(string='Description')
    reference = fields.Text(string='Transfer Reference')

    @api.onchange('transfer_type')
    def _onchange_transfer_type(self):
        defaults = {
            'cod_clearance': 'COD Clearance',
            'cod_withdrawal': 'COD Withdrawal',
            'hub_deposit': 'Hub Deposit (DE → Hub)',
            'hub_banking': 'Hub Banking (Hub → Company)',
            'cod_payment': 'COD Payment',
            'cod_pickup': 'Hub COD Pickup Advance',
            'cod_return': 'Hub COD Return Reversal',
            'cod_adjustment': 'COD Balance Adjustment',
        }
        if self.transfer_type in defaults:
            self.reference = defaults[self.transfer_type]

    currency_id = fields.Many2one(
        'res.currency', string='Currency',
        default=lambda self: self.env.company.currency_id.id,
    )
    shipment_id = fields.Many2one('logistics.shipment', string="Related Shipment", ondelete="cascade")
    transaction_ids = fields.One2many(
        'logistics.account.transaction', 'transfer_id', string="Transactions",
        compute="_compute_transaction_ids", store=True,
    )

    @api.depends('from_account_id', 'to_account_id', 'amount', 'state')
    def _compute_transaction_ids(self):
        """Post debit/credit lines only for posted transfers (draft = no ledger impact)."""
        for rec in self:
            commands = [(2, tid) for tid in rec.transaction_ids.ids]
            if (
                rec.state == 'posted'
                and rec.from_account_id
                and rec.to_account_id
                and rec.amount
            ):
                commands.extend([
                    (0, 0, {
                        'account_id': rec.from_account_id.id,
                        'amount': -rec.amount,
                    }),
                    (0, 0, {
                        'account_id': rec.to_account_id.id,
                        'amount': rec.amount,
                    }),
                ])
            rec.transaction_ids = commands

    related_seller_id = fields.Many2one('logistics.seller', string="Related Seller")
    fulfilment_method = fields.Selection(
        [
            ('own_network', 'KeralaXpress'),
            ('indiapost', 'India Post'),
        ],
        string='Carrier',
        compute='_compute_fulfilment_method',
        store=True,
        index=True,
    )

    @api.depends(
        'shipment_id', 'shipment_id.fulfilment_method',
        'related_seller_id', 'related_seller_id.fulfilment_method',
    )
    def _compute_fulfilment_method(self):
        for transfer in self:
            shipment = transfer.shipment_id
            seller = transfer.related_seller_id
            method = shipment.sudo().fulfilment_method if shipment else False
            if not method and seller:
                method = seller.sudo().fulfilment_method
            transfer.fulfilment_method = method or False

    # --- Settlement chain links ---
    # COD Payment → Hub Deposit → Hub Banking → COD Clearance
    hub_deposit_transfer_id = fields.Many2one(
        'logistics.account.transfer', string="Hub Deposit Transfer", copy=False, index=True,
    )
    hub_banking_transfer_id = fields.Many2one(
        'logistics.account.transfer', string="Hub Banking Transfer", copy=False, index=True,
    )
    cod_clearance_transfer_id = fields.Many2one(
        'logistics.account.transfer', string="Clearance Transfer", copy=False, index=True,
    )

    hub_deposit_payment_transfer_ids = fields.Many2many(
        'logistics.account.transfer',
        'logistics_account_transfer_hub_deposit_rel',
        'deposit_id',
        'payment_transfer_id',
        string="Deposited COD Payments",
    )
    hub_banking_deposit_transfer_ids = fields.Many2many(
        'logistics.account.transfer',
        'logistics_account_transfer_hub_banking_rel',
        'banking_id',
        'deposit_transfer_id',
        string="Banked Hub Deposits",
    )
    cod_clearance_payment_transfer_ids = fields.Many2many(
        'logistics.account.transfer',
        'logistics_account_transfer_clearance_rel',
        'clearance_id',
        'payment_transfer_id',
        string="Cleared COD Payments",
    )

    @api.onchange('from_account_id')
    def _onchange_from_account_settlement_lines(self):
        if not self.from_account_id:
            return
        Transfer = self.env['logistics.account.transfer']
        if self.transfer_type == 'cod_clearance':
            # Prefer payments that have completed hub banking into company account
            domain = [
                ('cod_clearance_transfer_id', '=', False),
                ('transfer_type', '=', 'cod_payment'),
            ]
            banked = Transfer.search(domain + [
                ('hub_banking_transfer_id', '!=', False),
                ('hub_banking_transfer_id.to_account_id', '=', self.from_account_id.id),
            ])
            if banked:
                self.cod_clearance_payment_transfer_ids = [(6, 0, banked.ids)]
            else:
                # Fallback: uncleared payments still sitting on from_account (legacy DE→seller path)
                uncleared = Transfer.search(domain + [
                    ('to_account_id', '=', self.from_account_id.id),
                ])
                self.cod_clearance_payment_transfer_ids = [(6, 0, uncleared.ids)]
        elif self.transfer_type == 'hub_deposit':
            undeposited = Transfer.search([
                ('hub_deposit_transfer_id', '=', False),
                ('transfer_type', '=', 'cod_payment'),
                ('to_account_id', '=', self.from_account_id.id),
            ])
            self.hub_deposit_payment_transfer_ids = [(6, 0, undeposited.ids)]
        elif self.transfer_type == 'hub_banking':
            unbanked = Transfer.search([
                ('hub_banking_transfer_id', '=', False),
                ('transfer_type', '=', 'hub_deposit'),
                ('to_account_id', '=', self.from_account_id.id),
            ])
            self.hub_banking_deposit_transfer_ids = [(6, 0, unbanked.ids)]

    def write(self, vals):
        for rec in self:
            if rec.transfer_type == 'cod_clearance' and 'cod_clearance_payment_transfer_ids' in vals:
                old_ids = rec.cod_clearance_payment_transfer_ids
                super(BankCashAccountTransfer, rec).write(vals)
                new_ids = rec.cod_clearance_payment_transfer_ids
                if old_ids.ids != new_ids.ids:
                    for transfer in old_ids:
                        transfer.cod_clearance_transfer_id = False
                    for transfer in new_ids:
                        transfer.cod_clearance_transfer_id = rec.id
            elif rec.transfer_type == 'hub_deposit' and 'hub_deposit_payment_transfer_ids' in vals:
                old_ids = rec.hub_deposit_payment_transfer_ids
                super(BankCashAccountTransfer, rec).write(vals)
                new_ids = rec.hub_deposit_payment_transfer_ids
                if old_ids.ids != new_ids.ids:
                    for transfer in old_ids:
                        transfer.hub_deposit_transfer_id = False
                    for transfer in new_ids:
                        transfer.hub_deposit_transfer_id = rec.id
            elif rec.transfer_type == 'hub_banking' and 'hub_banking_deposit_transfer_ids' in vals:
                old_ids = rec.hub_banking_deposit_transfer_ids
                super(BankCashAccountTransfer, rec).write(vals)
                new_ids = rec.hub_banking_deposit_transfer_ids
                if old_ids.ids != new_ids.ids:
                    for deposit in old_ids:
                        deposit.hub_banking_transfer_id = False
                        for payment in deposit.hub_deposit_payment_transfer_ids:
                            if payment.hub_banking_transfer_id == rec:
                                payment.hub_banking_transfer_id = False
                    for deposit in new_ids:
                        deposit.hub_banking_transfer_id = rec.id
                        for payment in deposit.hub_deposit_payment_transfer_ids:
                            payment.hub_banking_transfer_id = rec.id
            else:
                super(BankCashAccountTransfer, rec).write(vals)
        return True

    @api.model
    def action_create_hub_deposit(self, de, hub, payment_transfers=None, amount=None, note=None):
        """DE deposits COD cash holdings at a hub (DE cash → Hub cash)."""
        if not de or not de.default_cash_account_id:
            raise UserError(_("Delivery executive must have a cash account."))
        if not hub:
            raise UserError(_("Hub is required for COD cash deposit."))
        hub_account = hub.get_or_create_cash_account()
        Transfer = self.env['logistics.account.transfer']
        if payment_transfers is None:
            payment_transfers = Transfer.search([
                ('transfer_type', '=', 'cod_payment'),
                ('to_account_id', '=', de.default_cash_account_id.id),
                ('hub_deposit_transfer_id', '=', False),
            ])
        else:
            payment_transfers = payment_transfers.filtered(
                lambda t: t.transfer_type == 'cod_payment'
                and t.to_account_id == de.default_cash_account_id
                and not t.hub_deposit_transfer_id
            )
        if not payment_transfers and not amount:
            raise UserError(_("No undeposited COD cash payments found for this executive."))
        deposit_amount = amount if amount is not None else sum(payment_transfers.mapped('amount'))
        if deposit_amount <= 0:
            raise UserError(_("Deposit amount must be positive."))
        sellers = payment_transfers.mapped('related_seller_id')
        return Transfer.create({
            'transfer_type': 'hub_deposit',
            'from_account_id': de.default_cash_account_id.id,
            'to_account_id': hub_account.id,
            'hub_id': hub.id,
            'amount': deposit_amount,
            'transfer_date': fields.Date.context_today(self),
            'reference': _('Hub Deposit by %s at %s') % (de.name, hub.name),
            'description': note or _('COD cash deposited at hub.'),
            'related_seller_id': sellers[:1].id if len(sellers) == 1 else False,
            'hub_deposit_payment_transfer_ids': [(6, 0, payment_transfers.ids)],
        })

    @api.model
    def action_create_hub_banking(self, hub, deposit_transfers=None, amount=None, note=None):
        """Hub banks cash to company account (Hub cash → Company)."""
        if not hub:
            raise UserError(_("Hub is required for hub banking."))
        hub_account = hub.get_or_create_cash_account()
        company_account = self.env['logistics.account'].get_company_cod_account()
        if not company_account:
            raise UserError(_(
                "No Company COD account configured. "
                "Set it under Settings → Logistics, or create an account of type Company."
            ))
        Transfer = self.env['logistics.account.transfer']
        if deposit_transfers is None:
            deposit_transfers = Transfer.search([
                ('transfer_type', '=', 'hub_deposit'),
                ('to_account_id', '=', hub_account.id),
                ('hub_banking_transfer_id', '=', False),
            ])
        else:
            deposit_transfers = deposit_transfers.filtered(
                lambda t: t.transfer_type == 'hub_deposit'
                and t.to_account_id == hub_account
                and not t.hub_banking_transfer_id
            )
        if not deposit_transfers and not amount:
            raise UserError(_("No unbanked hub deposits found for this hub."))
        bank_amount = amount if amount is not None else sum(deposit_transfers.mapped('amount'))
        if bank_amount <= 0:
            raise UserError(_("Banking amount must be positive."))
        return Transfer.create({
            'transfer_type': 'hub_banking',
            'from_account_id': hub_account.id,
            'to_account_id': company_account.id,
            'hub_id': hub.id,
            'amount': bank_amount,
            'transfer_date': fields.Date.context_today(self),
            'reference': _('Hub Banking from %s') % hub.name,
            'description': note or _('Hub cash deposited to company bank.'),
            'hub_banking_deposit_transfer_ids': [(6, 0, deposit_transfers.ids)],
        })

    @api.model
    def action_create_cod_clearance(self, seller, payment_transfers=None, amount=None, note=None):
        """Clear COD from company account to seller settlement account."""
        if not seller:
            raise UserError(_("Seller is required for COD clearance."))
        company_account = self.env['logistics.account'].get_company_cod_account()
        if not company_account:
            raise UserError(_("No Company COD account configured."))
        seller_account = seller.seller_account_id
        if not seller_account:
            seller_account = self.env['logistics.account'].create({
                'name': f'{seller.name} Seller',
                'account_type': 'seller',
                'seller_id': seller.id,
            })
            seller.seller_account_id = seller_account.id
        Transfer = self.env['logistics.account.transfer']
        if payment_transfers is None:
            payment_transfers = Transfer.search([
                ('transfer_type', '=', 'cod_payment'),
                ('related_seller_id', '=', seller.id),
                ('cod_clearance_transfer_id', '=', False),
                ('hub_banking_transfer_id', '!=', False),
            ])
        if not payment_transfers and not amount:
            raise UserError(_("No banked, uncleared COD payments found for this seller."))
        clear_amount = amount if amount is not None else sum(payment_transfers.mapped('amount'))
        if clear_amount <= 0:
            raise UserError(_("Clearance amount must be positive."))
        return Transfer.create({
            'transfer_type': 'cod_clearance',
            'from_account_id': company_account.id,
            'to_account_id': seller_account.id,
            'amount': clear_amount,
            'transfer_date': fields.Date.context_today(self),
            'reference': _('COD Clearance to %s') % seller.name,
            'description': note or _('Company → Seller COD clearance.'),
            'related_seller_id': seller.id,
            'state': 'posted',
            'cod_clearance_payment_transfer_ids': [(6, 0, payment_transfers.ids)],
        })

    @api.model
    def _indiapost_cod_payment_for_shipment(self, shipment):
        """The COD payment already recorded for this shipment, if any.

        Looked up rather than trusted from a flag so a backfill (or a second
        upgrade) can never credit the same article twice, even on a shipment
        whose flag was lost.
        """
        if not shipment:
            return self.browse()
        return self.sudo().search([
            ('transfer_type', '=', 'cod_payment'),
            ('shipment_id', '=', shipment.id),
            ('state', '!=', 'cancelled'),
        ], limit=1)

    @api.model
    def action_create_indiapost_cod_payment(self, shipment):
        """Credit the seller's COD ledger for one delivered India Post article.

        India Post hands the money to the company, not to a delivery executive,
        so this books the single leg that actually happened — collection
        account → company account — and leaves the DE and hub cash custody
        steps out. The seller side is ``related_seller_id``, which is what
        ``_seller_cod_balance_parts`` sums for the portal balance, so the
        shipment shows up at /my/cod_settlements as "COD collected from
        customer" exactly like an own-network delivery.

        Returns the existing payment when there already is one.
        """
        if not shipment:
            return self.browse()
        shipment = shipment.sudo()
        existing = self._indiapost_cod_payment_for_shipment(shipment)
        if existing:
            return existing
        if not shipment.seller_id:
            raise UserError(_(
                "Shipment %s has no seller, so its COD cannot be credited."
            ) % shipment.name)
        amount = shipment.cod_amount
        if amount <= 0:
            raise UserError(_(
                "Shipment %s has no COD amount to credit."
            ) % shipment.name)
        from_account = self.env['logistics.account'].get_indiapost_cod_account()
        to_account = self.env['logistics.account'].get_company_cod_account()
        if not to_account:
            raise UserError(_(
                "No Company COD account configured. "
                "Set it under Settings → Logistics, or create an account of "
                "type Company."
            ))
        transfer = self.sudo().create({
            'transfer_type': 'cod_payment',
            'state': 'posted',
            'from_account_id': from_account.id,
            'to_account_id': to_account.id,
            'amount': amount,
            'transfer_date': fields.Date.to_date(
                shipment.delivered_on or shipment.actual_delivery_date
            ) or fields.Date.context_today(self),
            'reference': _('India Post COD — %s') % (
                shipment.indiapost_article_number or shipment.name),
            'description': _(
                'COD collected by India Post on delivery of %s and remitted '
                'to KeralaXpress.'
            ) % shipment.name,
            'related_seller_id': shipment.seller_id.id,
            'shipment_id': shipment.id,
        })
        shipment.cod_payment_transfer_ids = [(4, transfer.id)]
        return transfer

    @api.model
    def _kx_cod_transfer_for_shipment(self, shipment, transfer_type):
        """Posted-or-draft transfer of this type on the shipment, if any."""
        if not shipment:
            return self.browse()
        return self.sudo().search([
            ('transfer_type', '=', transfer_type),
            ('shipment_id', '=', shipment.id),
            ('state', '!=', 'cancelled'),
        ], limit=1)

    @api.model
    def action_create_own_network_cod_pickup(self, shipment):
        """Credit the seller's pending COD for a hub-network pickup.

        The full COD is advanced when the parcel is picked up. The transfer
        is not linked on the shipment's COD payments, so the cash or UPI
        still to collect from the customer stays the full amount. A second
        pickup does not post again.
        """
        if not shipment:
            return self.browse()
        shipment = shipment.sudo()
        existing = self._kx_cod_transfer_for_shipment(shipment, 'cod_pickup')
        if existing:
            return existing
        if shipment.fulfilment_method != 'own_network':
            return self.browse()
        if shipment.order_payment_type != 'cod' or (shipment.cod_amount or 0.0) <= 0:
            return self.browse()
        seller = shipment.seller_id
        if not seller:
            raise UserError(_(
                "Shipment %s has no seller, so its COD cannot be credited."
            ) % shipment.name)
        company = self.env['logistics.account'].sudo().get_company_cod_account()
        if not company:
            raise UserError(_(
                "No Company COD account configured. "
                "Set it under Settings → Logistics, or create an account of "
                "type Company."
            ))
        seller_account = seller.seller_account_id
        if not seller_account:
            raise UserError(_(
                "Seller %s has no COD account, so the pickup advance "
                "cannot be credited."
            ) % seller.name)
        return self.sudo().create({
            'transfer_type': 'cod_pickup',
            'state': 'posted',
            'from_account_id': company.id,
            'to_account_id': seller_account.id,
            'amount': shipment.cod_amount,
            'transfer_date': fields.Date.context_today(self),
            'reference': _('Hub COD advance — %s') % shipment.name,
            'description': _(
                'COD credited on pickup of %s. Customer collection is still due.'
            ) % shipment.name,
            'related_seller_id': seller.id,
            'shipment_id': shipment.id,
        })

    @api.model
    def action_create_own_network_cod_return(self, shipment, reason=None):
        """Take back a hub-network COD advance.

        Used when the parcel is cancelled or comes back to the seller.
        Does nothing when pickup never credited the seller. Repeating the
        reversal does not debit twice. The pending balance may go negative
        when the COD was already withdrawn.
        """
        if not shipment:
            return self.browse()
        shipment = shipment.sudo()
        existing = self._kx_cod_transfer_for_shipment(shipment, 'cod_return')
        if existing:
            return existing
        pickup = self._kx_cod_transfer_for_shipment(shipment, 'cod_pickup')
        if not pickup:
            return self.browse()
        seller = pickup.related_seller_id or shipment.seller_id
        if not seller:
            raise UserError(_(
                "Shipment %s has no seller, so its COD advance cannot be reversed."
            ) % shipment.name)
        from_account = pickup.to_account_id or seller.seller_account_id
        to_account = (
            pickup.from_account_id
            or self.env['logistics.account'].sudo().get_company_cod_account()
        )
        if not from_account or not to_account:
            raise UserError(_(
                "Shipment %s COD advance has no accounts to reverse."
            ) % shipment.name)
        return self.sudo().create({
            'transfer_type': 'cod_return',
            'state': 'posted',
            'from_account_id': from_account.id,
            'to_account_id': to_account.id,
            'amount': pickup.amount,
            'transfer_date': fields.Date.context_today(self),
            'reference': _('Hub COD return — %s') % shipment.name,
            'description': reason or _(
                'COD reversed because %s was returned to the seller.'
            ) % shipment.name,
            'related_seller_id': seller.id,
            'shipment_id': shipment.id,
        })

    WOMYT_COD_BALANCE_REFERENCE = 'KX-COD-BALANCE:Womyt'
    WOMYT_COD_BALANCE_DEBIT_REFERENCE = 'KX-COD-BALANCE:Womyt:debit'
    WOMYT_COD_BALANCE_TARGET = -38958.0

    @api.model
    def _kx_post_womyt_cod_balance_target(self):
        """Bring Womyt's pending COD to the target.

        Cancels the old credit that forced a positive balance, if it is
        still posted. One settlement then holds the pending balance on the
        target. A later run resizes that settlement instead of posting
        another, and it never adds a credit back toward a positive balance.
        Withdrawals and shipment returns stay as they are.
        """
        seller = self.env['logistics.seller'].sudo().search([
            ('name', '=', 'Womyt'),
        ], limit=1)
        if not seller or seller.sudo().fulfilment_method != 'own_network':
            return self.browse()
        credits = self.sudo().search([
            ('reference', '=', self.WOMYT_COD_BALANCE_REFERENCE),
            ('state', '=', 'posted'),
        ])
        if credits:
            credits.write({'state': 'cancelled'})
        debit = self.sudo().search([
            ('reference', '=', self.WOMYT_COD_BALANCE_DEBIT_REFERENCE),
            ('state', '!=', 'cancelled'),
            ('related_seller_id', '=', seller.id),
        ], limit=1)
        pending = self.get_seller_cod_pending_balance(seller)
        current = debit.amount if debit else 0.0
        needed = self._round_cod_amount(
            seller, pending + current - self.WOMYT_COD_BALANCE_TARGET)
        if debit and self._round_cod_amount(seller, debit.amount) == needed:
            return debit
        if needed <= 0:
            if debit:
                debit.write({'state': 'cancelled'})
            return self.browse()
        company = self.env['logistics.account'].sudo().get_company_cod_account()
        seller_account = seller.seller_account_id
        if not company or not seller_account:
            raise UserError(_(
                "Womyt's COD balance cannot be set to %(target)s without a "
                "company COD account and a seller COD account."
            ) % {'target': self.WOMYT_COD_BALANCE_TARGET})
        description = _(
            'COD balance set to %(target)s for %(seller)s. Withdrawals already '
            'paid stay on the ledger.'
        ) % {
            'target': self.WOMYT_COD_BALANCE_TARGET,
            'seller': seller.name,
        }
        if debit:
            debit.write({'amount': needed, 'description': description})
            return debit
        return self.sudo().create({
            'transfer_type': 'other',
            'state': 'posted',
            'from_account_id': seller_account.id,
            'to_account_id': company.id,
            'amount': needed,
            'transfer_date': fields.Date.context_today(self),
            'reference': self.WOMYT_COD_BALANCE_DEBIT_REFERENCE,
            'description': description,
            'related_seller_id': seller.id,
        })

    @api.model
    def _seller_cod_balance_parts(self, seller):
        """Return (gross_payments, posted_settlements, draft_withdrawals) for a seller."""
        Transfer = self.sudo()
        payments = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', 'in', list(_COD_CREDIT_TYPES)),
            ('state', '=', 'posted'),
        ])
        settlements = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', 'in', list(_COD_SETTLEMENT_TYPES)),
            ('state', '=', 'posted'),
        ])
        draft_withdrawals = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', '=', 'cod_withdrawal'),
            ('state', '=', 'draft'),
        ])
        return (
            sum(payments.mapped('amount')),
            sum(settlements.mapped('amount')),
            sum(draft_withdrawals.mapped('amount')),
        )

    @api.model
    def get_seller_cod_pending_balance(self, seller):
        """COD still owed to the seller (credits − posted settlements).

        Negative when a hub-network return reverses a COD that was already
        withdrawn. The debt stays on the ledger until later COD covers it.
        """
        payments, settlements, _draft = self._seller_cod_balance_parts(seller)
        return self._round_cod_amount(seller, payments - settlements)

    @api.model
    def get_seller_cod_withdrawable_balance(self, seller):
        """Amount available for a new withdrawal request (pending − draft withdrawals).

        Floored at zero, including when the pending balance itself is negative.
        """
        payments, settlements, draft = self._seller_cod_balance_parts(seller)
        return max(0.0, self._round_cod_amount(
            seller, payments - settlements - draft))

    @api.model
    def _round_cod_amount(self, seller, amount):
        currency = self.env.company.currency_id
        if seller and seller.currency_id:
            currency = seller.currency_id
        if currency:
            return currency.round(amount)
        return amount

    # ------------------------------------------------------------------
    # COD withdrawal settlement cycle
    #
    # A request is tied to the cycle of its request date (seller tz), which
    # stamps a fixed settlement date on it. Once finance approves, the seller
    # is told the net will be credited within 24 hours.
    # One open (draft or approved-unpaid) withdrawal per seller per cycle.
    # ------------------------------------------------------------------
    @api.model
    def _cod_withdrawal_tz_name(self, seller=None):
        """Timezone for the request-date calendar day (UTC only when none set)."""
        if seller:
            partner = seller.partner_id
            if partner:
                user = self.env['res.users'].sudo().search(
                    [('partner_id', '=', partner.id)], limit=1)
                if user and user.tz:
                    return user.tz
                if partner.tz:
                    return partner.tz
        company_partner = self.env.company.partner_id
        if company_partner and company_partner.tz:
            return company_partner.tz
        if self.env.user.tz:
            return self.env.user.tz
        return False

    @api.model
    def _cod_withdrawal_request_date(self, seller=None):
        """Today's date in the seller/company/user timezone (UTC if none)."""
        tz_name = self._cod_withdrawal_tz_name(seller)
        if tz_name:
            return fields.Date.context_today(self.with_context(tz=tz_name))
        # Explicit UTC calendar day — do not fall through to a later user.tz.
        return fields.Date.to_date(datetime.now(dt_timezone.utc).date())

    @api.model
    def _cod_settlement_date_for_request_date(self, request_date):
        """Map a request calendar date to its fixed COD settlement date.

        | Request dates              | Settlement date                          |
        | 6th–15th                   | 20th of the same month                   |
        | 16th–25th                  | 30th same month (Feb → 28, never 29)     |
        | 26th–end, and 1st–5th      | 10th (next month if 26–31; this if 1–5)  |
        """
        d = fields.Date.to_date(request_date)
        day, year, month = d.day, d.year, d.month
        if 6 <= day <= 15:
            return date(year, month, 20)
        if 16 <= day <= 25:
            if month == 2:
                return date(year, 2, 28)
            return date(year, month, 30)
        if day >= 26:
            if month == 12:
                return date(year + 1, 1, 10)
            return date(year, month + 1, 10)
        # 1st–5th → 10th of this month
        return date(year, month, 10)

    @api.model
    def _format_cod_day_month(self, value):
        """Short calendar label like ``7 Sep`` / ``20 Sep`` (no year)."""
        d = fields.Date.to_date(value)
        return '%s %s' % (d.day, _MONTH_ABBR[d.month])

    @api.model
    def _cod_settlement_cycle_window(self, request_date):
        """Return (window_start, window_end) covering the cycle of ``request_date``."""
        d = fields.Date.to_date(request_date)
        day, year, month = d.day, d.year, d.month
        if 6 <= day <= 15:
            return date(year, month, 6), date(year, month, 15)
        if 16 <= day <= 25:
            return date(year, month, 16), date(year, month, 25)
        # 26–end + 1–5 share the 10th settlement
        if day >= 26:
            if month == 12:
                return date(year, month, 26), date(year + 1, 1, 5)
            return date(year, month, 26), date(year, month + 1, 5)
        # 1–5: window started on the 26th of the previous month
        if month == 1:
            return date(year - 1, 12, 26), date(year, month, 5)
        return date(year, month - 1, 26), date(year, month, 5)

    @api.model
    def get_cod_settlement_cycle_info(self, seller=None, request_date=None):
        """Portal helpers: current cycle window + settlement date if requesting now."""
        if request_date is None:
            request_date = self._cod_withdrawal_request_date(seller)
        else:
            request_date = fields.Date.to_date(request_date)
        settlement = self._cod_settlement_date_for_request_date(request_date)
        window_start, window_end = self._cod_settlement_cycle_window(request_date)
        start_label = self._format_cod_day_month(window_start)
        end_label = self._format_cod_day_month(window_end)
        settle_label = self._format_cod_day_month(settlement)
        summary = _(
            "Requests from %(start)s–%(end)s settle on %(settle)s.",
            start=start_label,
            end=end_label,
            settle=settle_label,
        )
        return {
            'request_date': request_date,
            'settlement_date': settlement,
            'window_start': window_start,
            'window_end': window_end,
            'summary': summary,
            'settlement_label': settle_label,
        }

    @api.model
    def portal_cod_cycle_display(self, seller):
        """Cycle summary for the seller portal.

        Hub-network sellers have no settlement window. India Post sellers
        keep the cycle dates and the one-open-request block.
        """
        if seller and seller.fulfilment_method == 'own_network':
            return False, False
        return (
            self.get_cod_settlement_cycle_info(seller),
            self.seller_has_open_cod_withdrawal_this_cycle(seller),
        )

    @api.model
    def _find_open_cod_withdrawal_for_settlement(self, seller, settlement_date):
        """Draft or approved-unpaid withdrawal for this seller + settlement date."""
        return self.sudo().search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', '=', 'cod_withdrawal'),
            ('cod_settlement_date', '=', settlement_date),
            ('cod_payout_state', 'in', ('requested', 'approved')),
        ], limit=1)

    @api.model
    def seller_has_open_cod_withdrawal_this_cycle(self, seller, request_date=None):
        """Whether the seller already has an open request for this cycle's settlement."""
        if request_date is None:
            request_date = self._cod_withdrawal_request_date(seller)
        settlement = self._cod_settlement_date_for_request_date(request_date)
        return bool(self._find_open_cod_withdrawal_for_settlement(seller, settlement))

    @api.model
    def action_create_cod_withdrawal(self, seller, amount, note=None):
        """Seller portal: create a draft COD withdrawal (no ledger lines until approved)."""
        if not seller:
            raise UserError(_("Seller is required for COD withdrawal."))
        if not (seller.bank_account_name and seller.bank_account_number and seller.bank_ifsc):
            raise UserError(_(
                "Please update your bank details (account name, number, and IFSC) "
                "before requesting a COD withdrawal."
            ))
        company_account = self.env['logistics.account'].get_company_cod_account()
        if not company_account:
            raise UserError(_("No Company COD account configured."))
        seller_account = seller.seller_account_id
        if not seller_account:
            seller_account = self.env['logistics.account'].sudo().create({
                'name': f'{seller.name} Seller',
                'account_type': 'seller',
                'seller_id': seller.id,
                'reference': 'Auto-created seller COD settlement account',
            })
            seller.sudo().seller_account_id = seller_account.id
        available = self.get_seller_cod_withdrawable_balance(seller)
        if amount is None:
            amount = available
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            raise UserError(_("Invalid withdrawal amount."))
        if amount <= 0:
            raise UserError(_("Withdrawal amount must be positive."))
        if amount > available + 1e-6:
            raise UserError(_(
                "Withdrawal amount (%(amount)s) exceeds available COD balance (%(available)s).",
                amount=amount,
                available=available,
            ))
        request_date = self._cod_withdrawal_request_date(seller)
        settlement_date = self._cod_settlement_date_for_request_date(request_date)
        # The settlement window applies to India Post sellers. A hub-network
        # seller withdraws without a cycle cap; the request itself is unchanged.
        open_same_cycle = False
        if seller.fulfilment_method != 'own_network':
            open_same_cycle = self._find_open_cod_withdrawal_for_settlement(
                seller, settlement_date)
        if open_same_cycle:
            settle_label = format_date(
                self.env, settlement_date, date_format='d MMMM y')
            raise UserError(_(
                "You already have a COD withdrawal scheduled for settlement on "
                "%(date)s (request %(ref)s). Only one open request is allowed "
                "per settlement cycle. Wait until it is paid or cancelled before "
                "requesting again for this cycle.",
                date=settle_label,
                ref=open_same_cycle.name or '',
            ))
        breakdown = self.get_cod_withdrawal_breakdown(amount, seller=seller)
        if breakdown['net'] <= 0:
            raise UserError(_(
                "Withdrawal amount is too small: after the settlement charge "
                "nothing would be credited to your account."
            ))
        bank_ref = _(
            "%(name)s / %(number)s / %(ifsc)s / %(bank)s",
            name=seller.bank_account_name or '',
            number=seller.bank_account_number or '',
            ifsc=seller.bank_ifsc or '',
            bank=seller.bank_name or '',
        )
        return self.sudo().create({
            'transfer_type': 'cod_withdrawal',
            'state': 'draft',
            'from_account_id': company_account.id,
            'to_account_id': seller_account.id,
            'amount': amount,
            'cod_charge_percent': breakdown['percent'],
            'transfer_date': request_date,
            'cod_settlement_date': settlement_date,
            'reference': _('COD Withdrawal — %s') % seller.name,
            'description': note or _(
                "Seller COD withdrawal request to bank: %s"
            ) % bank_ref,
            'related_seller_id': seller.id,
        })

    # ------------------------------------------------------------------
    # Withdrawal payout
    #
    # Approving a withdrawal posts the ledger — that is the company committing
    # to the payout — but the money only leaves the bank when finance actually
    # transfers it. Those are two different facts, so the second one is stamped
    # separately instead of being folded into ``state``: a ``paid`` state would
    # have dropped the transfer out of ``_compute_transaction_ids`` and taken
    # the ledger lines (and the seller's settled balance) with it.
    # ------------------------------------------------------------------
    cod_settlement_date = fields.Date(
        string='Settlement Date',
        readonly=True,
        copy=False,
        tracking=True,
        index=True,
        help='Fixed payout date for this COD withdrawal, set from the request '
             'date cycle when the seller submits. Not recomputed later.',
    )
    cod_paid_on = fields.Datetime(
        string='Paid On', readonly=True, copy=False, tracking=True,
        help='When finance confirmed the bank transfer actually left the '
             'company account.',
    )
    cod_paid_by = fields.Many2one(
        'res.users', string='Paid By', readonly=True, copy=False, tracking=True,
    )
    cod_paid_reference = fields.Char(
        string='Bank Payment Reference', copy=False, tracking=True,
        help='UTR / NEFT reference of the transfer to the seller.',
    )
    cod_payout_state = fields.Selection(
        selection=[
            ('requested', 'Requested'),
            ('approved', 'Approved'),
            ('paid', 'Paid'),
            ('cancelled', 'Cancelled'),
        ],
        string='Payout Status',
        compute='_compute_cod_payout_state',
        store=True,
        help='Seller-facing reading of a COD withdrawal: requested → approved '
             '→ paid.',
    )

    @api.depends('state', 'cod_paid_on', 'transfer_type')
    def _compute_cod_payout_state(self):
        for rec in self:
            if rec.transfer_type != 'cod_withdrawal':
                rec.cod_payout_state = False
            elif rec.state == 'cancelled':
                rec.cod_payout_state = 'cancelled'
            elif rec.state == 'draft':
                rec.cod_payout_state = 'requested'
            elif rec.cod_paid_on:
                rec.cod_payout_state = 'paid'
            else:
                rec.cod_payout_state = 'approved'

    # ------------------------------------------------------------------
    # COD settlement charge
    #
    # ``amount`` stays the gross the seller asked to settle. It is the one
    # figure the ledger posts and ``_seller_cod_balance_parts`` subtracts, so
    # the pending balance drops by the full gross and the charge is never
    # deducted a second time. The charge is kept by the company: finance pays
    # only the net to the seller bank. The percent is frozen on the request so
    # a later settings change cannot rewrite what the seller was shown.
    # ------------------------------------------------------------------
    cod_charge_percent = fields.Float(
        string='Settlement Charge (%)',
        digits=(5, 2),
        readonly=True,
        copy=False,
        tracking=True,
        help='Percent of the requested amount kept as the COD settlement '
             'charge (2.0 means 2%). India Post uses the India Post rate; '
             'a hub-network seller uses the hub-network rate. Taken from '
             'Settings when the request is created and not changed afterwards.',
    )
    cod_charge_amount = fields.Monetary(
        string='Settlement Charge',
        compute='_compute_cod_charge',
        store=True,
        currency_field='currency_id',
    )
    cod_net_amount = fields.Monetary(
        string='Amount to Seller Bank',
        compute='_compute_cod_charge',
        store=True,
        currency_field='currency_id',
        help='Requested amount minus the settlement charge: what finance '
             'transfers to the seller bank account.',
    )
    cod_charge_percent_label = fields.Char(
        string='Charge Rate',
        compute='_compute_cod_charge_percent_label',
    )

    @api.depends('transfer_type', 'amount', 'cod_charge_percent', 'currency_id')
    def _compute_cod_charge(self):
        for rec in self:
            if rec.transfer_type != 'cod_withdrawal':
                rec.cod_charge_amount = 0.0
                rec.cod_net_amount = 0.0
                continue
            breakdown = rec._cod_charge_breakdown(
                rec.amount, rec.cod_charge_percent, rec.currency_id)
            rec.cod_charge_amount = breakdown['charge']
            rec.cod_net_amount = breakdown['net']

    @api.depends('cod_charge_percent')
    def _compute_cod_charge_percent_label(self):
        for rec in self:
            rec.cod_charge_percent_label = self._format_cod_charge_percent(
                rec.cod_charge_percent)

    @api.model
    def _cod_percent_from_param(self, key, default):
        """Read a percent setting. A missing or invalid value uses ``default``."""
        raw = self.env['ir.config_parameter'].sudo().get_param(key)
        if raw in (None, False, ''):
            return default
        try:
            percent = float(raw)
        except (TypeError, ValueError):
            percent = -1.0
        if not 0.0 <= percent < 100.0:
            _logger.warning(
                'Invalid COD settlement charge %r for %s; using %s%%.',
                raw, key, default,
            )
            return default
        return percent

    @api.model
    def _hub_cod_settlement_charge_percent(self):
        """Hub-network withdrawal charge from Settings (1.0 means 1%)."""
        return self._cod_percent_from_param(
            HUB_COD_SETTLEMENT_CHARGE_PARAM,
            DEFAULT_HUB_COD_SETTLEMENT_CHARGE_PERCENT,
        )

    @api.model
    def _cod_settlement_charge_percent(self, seller=None):
        """Charge percent for a new COD withdrawal of this seller.

        A KeralaXpress hub-network seller uses the hub-network rate (default
        1%). India Post, and a call with no seller, uses the India Post rate
        (default 2%). The rate is frozen on the request afterwards.
        """
        if (
            seller and seller.exists()
            and seller._ip_fulfilment_method() == 'own_network'
        ):
            return self._hub_cod_settlement_charge_percent()
        return self._cod_percent_from_param(
            COD_SETTLEMENT_CHARGE_PARAM,
            DEFAULT_COD_SETTLEMENT_CHARGE_PERCENT,
        )

    @api.model
    def _format_cod_charge_percent(self, percent):
        """``2.0`` → ``2%``, ``2.5`` → ``2.5%``."""
        text = ('%.2f' % (percent or 0.0)).rstrip('0').rstrip('.')
        return '%s%%' % text

    @api.model
    def _cod_charge_breakdown(self, gross, percent, currency=None):
        currency = currency or self.env.company.currency_id
        gross = currency.round(float(gross or 0.0))
        percent = float(percent or 0.0)
        charge = currency.round(gross * percent / 100.0)
        return {
            'gross': gross,
            'percent': percent,
            'percent_label': self._format_cod_charge_percent(percent),
            'charge': charge,
            'net': currency.round(gross - charge),
        }

    @api.model
    def get_cod_withdrawal_breakdown(self, gross, percent=None, currency=None,
                                     seller=None):
        """Gross / charge / net for a withdrawal of ``gross`` at this seller's rate."""
        if percent is None:
            percent = self._cod_settlement_charge_percent(seller)
        return self._cod_charge_breakdown(gross, percent, currency)

    def _cod_breakdown_display(self):
        """Formatted gross / charge / net of this withdrawal, for mails and notes."""
        self.ensure_one()

        def money(value):
            return self.currency_id.format(value) if self.currency_id else value

        return {
            'gross': str(money(self.amount)),
            'percent': self.cod_charge_percent_label,
            'charge': str(money(self.cod_charge_amount)),
            'net': str(money(self.cod_net_amount)),
        }

    def _kx_may_post_cod(self):
        return self.env.user.has_group(
            'keralariders_logistics.group_logistics_admin'
        )

    def _check_kx_may_post_cod(self):
        if not self._kx_may_post_cod():
            raise AccessError(_(
                "Only a Logistics Administrator can approve, pay, or cancel "
                "a COD transfer."
            ))

    def action_mark_cod_paid(self):
        """Finance confirms the bank transfer promised at approval has gone out."""
        self._check_kx_may_post_cod()
        for rec in self:
            if rec.transfer_type != 'cod_withdrawal':
                raise UserError(_(
                    "Only COD withdrawals can be marked paid."
                ))
            if rec.state != 'posted':
                raise UserError(_(
                    "Withdrawal %s must be approved before it can be marked paid."
                ) % (rec.name or ''))
            if rec.cod_paid_on:
                continue
            rec.write({
                'cod_paid_on': fields.Datetime.now(),
                'cod_paid_by': self.env.user.id,
            })
            rec.message_post(body=_(
                'Marked paid to the seller bank account by %s.'
            ) % self.env.user.name)
        return True

    def _get_logistics_admin_users(self):
        """Internal users in logistics admin group (excludes portal/public/system)."""
        admin_group = self.env.ref('keralariders_logistics.group_logistics_admin', raise_if_not_found=False)
        if not admin_group:
            return self.env['res.users']
        root_user = self.env.ref('base.user_root', raise_if_not_found=False)
        return admin_group.sudo().user_ids.filtered(
            lambda u: u.active and not u.share and (not root_user or u != root_user)
        )

    def _schedule_admin_approval_activities(self):
        """Create one To-Do per logistics admin. Assignment email is suppressed."""
        try:
            admin_users = self._get_logistics_admin_users()
        except AccessError:
            _logger.warning(
                "Could not resolve logistics admin users for COD withdrawal activities "
                "(insufficient rights for %s); skipping activity schedule.",
                self.env.user.login,
                exc_info=True,
            )
            return self.env['mail.activity']
        if not admin_users:
            return self.env['mail.activity']
        activities = self.env['mail.activity']
        for transfer in self:
            breakdown = transfer._cod_breakdown_display()
            note = _(
                "Seller: %(seller)s<br/>"
                "Requested amount: %(gross)s<br/>"
                "Settlement charge (%(percent)s): %(charge)s<br/>"
                "Amount to seller bank: %(net)s<br/>"
                "Reference: %(reference)s<br/>"
                "Settlement date: %(settle)s<br/>"
                "Bank: %(bank)s",
                seller=transfer.related_seller_id.display_name or '',
                gross=breakdown['gross'],
                percent=breakdown['percent'],
                charge=breakdown['charge'],
                net=breakdown['net'],
                reference=transfer.name or '',
                settle=format_date(
                    self.env, transfer.cod_settlement_date, date_format='d MMMM y'
                ) if transfer.cod_settlement_date else _('Not set'),
                bank=' / '.join(filter(None, [
                    transfer.related_seller_id.bank_account_name,
                    transfer.related_seller_id.bank_account_number,
                    transfer.related_seller_id.bank_ifsc,
                    transfer.related_seller_id.bank_name,
                ])) or _('Not set'),
            )
            for user in admin_users:
                activities |= transfer.sudo().activity_schedule(
                    self._ACTIVITY_TYPE_TODO,
                    summary=_('COD withdrawal pending approval'),
                    note=note,
                    user_id=user.id,
                )
        return activities

    def _complete_admin_approval_activities(self, feedback):
        self.sudo().activity_feedback(
            [self._ACTIVITY_TYPE_TODO],
            feedback=feedback,
        )

    def _cod_bank_reference(self):
        """Readable account line for the seller this withdrawal pays."""
        self.ensure_one()
        seller = self.related_seller_id.sudo()
        return ' / '.join(filter(None, [
            seller.bank_account_name,
            seller.bank_account_number,
            seller.bank_ifsc,
            seller.bank_name,
        ])) or _('Not set')

    def _notify_admins_cod_withdrawal_request(self):
        """Queue a team email for a new COD withdrawal (company From, not seller)."""
        Mail = self.env['logistics.mail.notify'].sudo()
        email_to = Mail._kx_team_email_to()
        if not email_to:
            _logger.warning(
                'Skipping COD withdrawal team email: no ops/admin/company recipient.'
            )
            return
        base = Mail._kx_base_url()
        action = self.sudo().env.ref(
            'keralariders_logistics.action_logistics_account_transfer_other',
            raise_if_not_found=False,
        )
        list_url = '%s/odoo/m-logistics.account.transfer' % base
        if action:
            list_url = '%s/odoo/action-%s' % (base, action.id)
        for transfer in self:
            try:
                breakdown = transfer._cod_breakdown_display()
                seller_email = (
                    transfer.related_seller_id.email
                    or transfer.related_seller_id.partner_id.email
                    or ''
                ).strip()
                form_url = '%s/%s' % (list_url, transfer.id) if transfer.id \
                    else list_url
                settle_label = (
                    format_date(
                        self.env, transfer.cod_settlement_date, date_format='d MMMM y')
                    if transfer.cod_settlement_date else _('Not set')
                )
                inner = Markup(
                    '<p>A seller requested a COD withdrawal.</p>'
                    '<ul>'
                    '<li><strong>Seller:</strong> %s</li>'
                    '<li><strong>Requested amount:</strong> %s</li>'
                    '<li><strong>Settlement charge (%s):</strong> %s</li>'
                    '<li><strong>Amount to seller bank:</strong> %s</li>'
                    '<li><strong>Reference:</strong> %s</li>'
                    '<li><strong>Settlement date:</strong> %s</li>'
                    '<li><strong>Bank account:</strong> %s</li>'
                    '</ul>'
                    '<p>Open the request: <a href="%s">%s</a><br/>'
                    'Or review the withdrawal list: <a href="%s">%s</a></p>'
                    '<p>Please review and approve or cancel the draft transfer.</p>'
                ) % (
                    html_escape(transfer.related_seller_id.display_name or ''),
                    html_escape(breakdown['gross']),
                    html_escape(breakdown['percent']),
                    html_escape(breakdown['charge']),
                    html_escape(breakdown['net']),
                    html_escape(transfer.name or ''),
                    html_escape(settle_label),
                    html_escape(transfer._cod_bank_reference()),
                    html_escape(form_url),
                    html_escape(form_url),
                    html_escape(list_url),
                    html_escape(list_url),
                )
                Mail._kx_queue_mail(
                    email_to=email_to,
                    subject=_('COD withdrawal pending approval — %s') % (
                        transfer.name or ''),
                    body_html=Mail._kx_wrap_body(
                        _('COD withdrawal pending approval'), inner),
                    reply_to=seller_email or False,
                    res_model=self._name,
                    res_id=transfer.id,
                )
            except Exception:
                _logger.exception(
                    'Failed to queue COD withdrawal team email for %s',
                    transfer.name,
                )

    def _notify_seller_cod_withdrawal_approved(self):
        """Tell the seller what will reach their bank, and that it is within 24 hours.

        Sent once, from :meth:`action_approve`, which refuses anything that is
        not still draft — so a second approve cannot produce a second mail.
        """
        Mail = self.env['logistics.mail.notify'].sudo()
        for transfer in self:
            seller = transfer.related_seller_id.sudo()
            email = (
                seller.email or seller.partner_id.email or ''
            ).strip()
            if not email or '@' not in email:
                continue
            try:
                breakdown = transfer._cod_breakdown_display()
                requested_on = (
                    format_date(
                        self.env, transfer.transfer_date, date_format='d MMMM y')
                    if transfer.transfer_date else _('Not set')
                )
                inner = Markup(
                    '<p>Hello %s,</p>'
                    '<p>Your COD withdrawal request has been approved. '
                    '<strong>%s will be credited to your account in the next '
                    '24 hours.</strong></p>'
                    '<ul>'
                    '<li><strong>Request ref:</strong> %s</li>'
                    '<li><strong>Requested on:</strong> %s</li>'
                    '<li><strong>Requested amount:</strong> %s</li>'
                    '<li><strong>Settlement charge (%s):</strong> %s</li>'
                    '<li><strong>Amount to be credited to your account:</strong> %s</li>'
                    '<li><strong>Bank account:</strong> %s</li>'
                    '</ul>'
                    '<p>The amount will be credited in the next 24 hours. You '
                    'can follow the payout under COD Settlements in your '
                    'seller portal.</p>'
                ) % (
                    html_escape(seller.display_name or ''),
                    html_escape(breakdown['net']),
                    html_escape(transfer.name or ''),
                    html_escape(requested_on),
                    html_escape(breakdown['gross']),
                    html_escape(breakdown['percent']),
                    html_escape(breakdown['charge']),
                    html_escape(breakdown['net']),
                    html_escape(transfer._cod_bank_reference()),
                )
                Mail._kx_queue_mail(
                    email_to=email,
                    subject=_('COD withdrawal approved — %s') % (
                        transfer.name or ''),
                    body_html=Mail._kx_wrap_body(
                        _('Your COD withdrawal has been approved'), inner),
                    reply_to=Mail._kx_support_email() or False,
                    res_model=self._name,
                    res_id=transfer.id,
                )
            except Exception:
                _logger.exception(
                    'Failed to queue COD withdrawal approval email for %s',
                    transfer.name,
                )

    def action_approve(self):
        """Approve draft transfer: post ledger transactions and complete activities."""
        self._check_kx_may_post_cod()
        for rec in self:
            if rec.state != 'draft':
                raise UserError(_("Only draft transfers can be approved."))
            if rec.amount <= 0:
                raise UserError(_("Transfer amount must be positive."))
            rec.write({'state': 'posted'})
            if rec.transfer_type == 'cod_withdrawal':
                rec._complete_admin_approval_activities(_('Approved'))
                rec._notify_seller_cod_withdrawal_approved()
        return True

    def action_cancel_draft(self):
        """Cancel a draft transfer without posting ledger lines."""
        self._check_kx_may_post_cod()
        for rec in self:
            if rec.state != 'draft':
                raise UserError(_("Only draft transfers can be cancelled."))
            rec.write({'state': 'cancelled'})
            if rec.transfer_type == 'cod_withdrawal':
                rec._complete_admin_approval_activities(_('Cancelled'))
        return True


class BankCashAccountTransaction(models.Model):
    _name = "logistics.account.transaction"
    _description = 'Bank/Cash Account Transaction'

    account_id = fields.Many2one('logistics.account', string="Account", required=True)
    transaction_type = fields.Selection(
        [('credit', 'Credit'), ('debit', 'Debit')],
        string='Transaction Type',
        default='credit',
        compute="_compute_transaction_type",
        store=True,
    )

    @api.depends('amount')
    def _compute_transaction_type(self):
        for transaction in self:
            transaction.transaction_type = 'credit' if transaction.amount >= 0 else 'debit'

    amount = fields.Monetary(string='Amount', required=True, currency_field='currency_id')
    transaction_date = fields.Date(string='Transaction Date', related="transfer_id.transfer_date", store=True)
    description = fields.Text(string='Description', related="transfer_id.description", store=True)
    reference = fields.Text(string='Reference', related="transfer_id.reference", store=True)
    currency_id = fields.Many2one(
        'res.currency', string='Currency',
        default=lambda self: self.env.company.currency_id.id,
    )
    transfer_id = fields.Many2one('logistics.account.transfer', string="Related Transfer", ondelete="cascade")
