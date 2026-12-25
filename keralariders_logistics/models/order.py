from odoo import models, fields, api, _
from odoo.exceptions import UserError

class Order(models.Model):
    _name = 'logistics.order'
    _description = 'Order'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'
    
    name = fields.Char(string='Order Reference', required=True, copy=False, readonly=True, index=True, default=lambda self: _('New'))
    
    seller_id = fields.Many2one('logistics.seller', string='Seller', required=True)
    order_date = fields.Date(string='Order Date', required=True, default=fields.Date.context_today)
    pickup_date = fields.Date(string='Pickup Date', required=True, default=fields.Date.context_today)

    shipment_ids = fields.One2many('logistics.shipment', 'order_id', string='Shipments')
    fulfilment_method = fields.Selection(
        [
            ('own_network', 'KeralaXpress'),
            ('indiapost', 'India Post'),
        ],
        string='Carrier',
        compute='_compute_fulfilment_method',
        store=True,
        index=True,
        help='Taken from the shipments. An order stays with the carrier it was booked on.',
    )

    @api.depends('shipment_ids.fulfilment_method')
    def _compute_fulfilment_method(self):
        for order in self:
            methods = set(order.shipment_ids.mapped('fulfilment_method'))
            methods.discard(False)
            order.fulfilment_method = methods.pop() if len(methods) == 1 else False
    
    shipment_count = fields.Integer(string='Number of Shipments', compute='_compute_shipment_details')
    delivered_shipment_count = fields.Integer(string="Number of Delivered Shipments")
    total_charges = fields.Monetary(string='Total Delivery Charges', currency_field='currency_id', compute='_compute_shipment_details')
    
    currency_id = fields.Many2one('res.currency', string='Currency', default=lambda self: self.env.company.currency_id.id)
    company_id = fields.Many2one('res.company', string='Company', required=True, default=lambda self: self.env.company)
    
    state = fields.Selection([
        ('draft', 'Draft'),
        ('pickup_requested', 'Pickup Requested'),
        ('picked', 'Picked Up'),
        ('partial', 'Partial Delivery'),
        ('delivered', 'Fully Delivered'),
        ('cancelled', 'Cancelled')
    ], string='Status', default='draft', compute='_compute_state', store=True, tracking=True)

    # Shipment states that mean the parcel has already left the seller.
    # Own-network pickup writes ``picked``; India Post often jumps to
    # ``in_transit`` / ``out_for_delivery`` without that intermediate.
    _PAST_PICKUP_STATES = frozenset({
        'picked',
        'in_transit',
        'at_source_hub',
        'at_central_hub',
        'at_destination_hub',
        'out_for_delivery',
        'delivery_failed',
        'delivered',
        'return_requested',
        'return_picked',
        'returned',
    })
    _PARTIAL_DELIVERY_STATES = frozenset({
        'delivered', 'return_requested', 'return_picked', 'returned',
    })

    @api.model
    def _domain_not_draft(self):
        """Booked orders only: draft is unfinished and omitted from seller badges."""
        return [('state', '!=', 'draft')]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].sudo().next_by_code('logistics.order') or _('New')
        return super(Order, self).create(vals_list)

    @api.depends('shipment_ids', 'shipment_ids.delivery_charges_total')
    def _compute_shipment_details(self):
        for order in self:
            order.shipment_count = len(order.shipment_ids)
            order.delivered_shipment_count = len(order.shipment_ids.filtered(lambda rec: rec.state in ('delivered', 'return_requested', 'return_picked', 'returned')))
            order.total_charges = sum(order.shipment_ids.mapped('delivery_charges_total'))

    @api.depends('shipment_ids.state')
    def _compute_state(self):
        """Map shipment lifecycle onto the order status bar.

        Fully Delivered only when every non-cancelled shipment is delivered.
        One out-for-delivery / in-transit shipment must not jump the order
        there — it only proves pickup already happened (Picked Up).
        """
        for order in self:
            if not order.shipment_ids:
                order.state = 'draft'
                continue

            states = order.shipment_ids.mapped('state')
            active = [s for s in states if s != 'cancelled']
            if not active:
                order.state = 'cancelled'
            elif all(s == 'delivered' for s in active):
                order.state = 'delivered'
            elif any(s in order._PARTIAL_DELIVERY_STATES for s in active):
                order.state = 'partial'
            elif any(s in order._PAST_PICKUP_STATES for s in active):
                order.state = 'picked'
            elif all(s == 'pickup_requested' for s in active):
                order.state = 'pickup_requested'
            else:
                order.state = 'draft'

    def _advance_picked_up_from_shipments(self):
        """Recompute these orders from current shipment states.

        ``_compute_state`` already runs when a shipment state is written.
        Tracking polls / webhooks / Sync Now can re-apply out-for-delivery
        without changing the shipment, so the stored compute does not rerun.
        """
        if self:
            self._compute_state()
        return self

    @api.model
    def _advance_stuck_pickup_requested_orders(self):
        """Catch pickup_requested orders whose parcels already left the seller.

        Stored compute is not recomputed on upgrade, so records such as
        ORD26090072 (shipment out for delivery, order still Pickup Requested)
        flip on the next tracking cron / Sync Now. Safe and idempotent.
        """
        stuck = self.search([
            ('state', '=', 'pickup_requested'),
            ('shipment_ids.state', 'in', list(self._PAST_PICKUP_STATES)),
        ])
        if stuck:
            stuck._compute_state()
        return stuck

    def action_request_pickup(self):
        for order in self:
            # The portal catches a pricing error and still returns a page, so
            # Odoo would commit debits already posted. A failed pickup must
            # leave the wallet and the draft exactly as they were.
            with self.env.cr.savepoint():
                order._kx_request_pickup_once()

    def _kx_request_pickup_once(self):
        self.ensure_one()
        self.env.cr.execute(
            'SELECT id FROM logistics_order WHERE id = %s FOR UPDATE',
            (self.id,),
        )
        self.invalidate_recordset(['state'])
        if self.state != 'draft':
            raise UserError("Only draft orders can request pickup.")

        shipments = self.shipment_ids
        # India Post confirm must stop before a re-quote or a wallet debit.
        # A stored quote would otherwise let a draft be charged while India
        # Post cannot book it.
        if shipments.filtered(lambda shipment: (
                shipment.fulfilment_method == 'indiapost'
                and shipment.state != 'cancelled')):
            self.env['logistics.indiapost.client']._ip_require_available()
        # Refresh every price before the first debit. A quote that cannot be
        # fetched stops here, while the wallet is still untouched.
        shipments._kx_prepare_delivery_charge_debit()
        pending = shipments.filtered(lambda shipment: not shipment.wallet_transaction_id)
        if pending:
            seller = self.seller_id
            wallet = seller.wallet_ids[:1] if seller else self.env['logistics.wallet']
            if not seller or not wallet:
                raise UserError("Seller must be set before adding Wallet Transaction!")
            total = sum(shipment._delivery_charge_to_bill() for shipment in pending)
            total = pending[:1]._round_charge(total)
            if wallet.balance < total:
                raise UserError(
                    "Insufficient balance available in your Wallet. Current "
                    "balance is %s. This pickup needs %s. Please recharge "
                    "before proceeding."
                    % (
                        wallet.currency_id.format(wallet.balance),
                        wallet.currency_id.format(total),
                    )
                )
        for shipment in pending:
            # Booking debit, not the manual Deduct from Wallet button.
            shipment._kx_post_delivery_charge_debit()
        # India Post collects from the seller itself, so those get no
        # KeralaXpress pickup executive and no pickup leg assignment.
        shipments._needs_keralaxpress_pickup()._auto_assign_pickup_executive()
        shipments.with_context(allow_shipment_state_write=True).write({
            'state': 'pickup_requested',
            'pickup_requested_on': fields.Datetime.now(),
        })

    def action_mark_picked_up(self):
        for order in self:
            if order.state != 'pickup_requested':
                raise UserError("Only order requested for Pickup can be marked as Picked Up.")
            order.shipment_ids.action_mark_picked()
            order.state = 'picked'

    def action_reset_draft(self):
        for order in self:
            order.shipment_ids.with_context(allow_shipment_state_write=True).write({
                'state': 'order_added',
            })
            order.state = 'draft'

    def action_cancel_order(self):
        for order in self:
            # The button is hidden on drafts. Refuse the RPC anyway: a
            # statusbar click can make Cancel look available while the saved
            # order is still draft, and cancelling then must not refund a
            # charge that was never taken.
            if order.state == 'draft':
                raise UserError(_(
                    "Draft orders cannot be cancelled from this button. "
                    "Cancel the shipment while it is still Order Added. "
                    "The wallet is refunded only when a shipping charge "
                    "was actually taken."
                ))
            for shipment in order.shipment_ids:
                if not shipment.wallet_transaction_id:
                    continue
                shipment.delete_wallet_transaction()
            order.shipment_ids.with_context(allow_shipment_state_write=True).write({
                'state': 'cancelled'
            })
            order.state = 'cancelled'

    def action_print_awb_delivery_slips(self):
        shipments = self.mapped('shipment_ids')
        if not shipments:
            raise UserError(_('No shipments to print.'))
        return self.env['logistics.awb.print.wizard']._action_open(shipments)

    def portal_awb_print_state(self):
        """See ``logistics.shipment.portal_awb_print_state``."""
        if not self:
            return False
        self.ensure_one()
        if self.state in ('draft', 'cancelled'):
            return False
        return self.shipment_ids.portal_awb_print_state()

    def portal_awb_printable(self):
        """Seller portal may print AWBs only after pickup, never for drafts/cancelled."""
        return self.portal_awb_print_state() == 'ready'