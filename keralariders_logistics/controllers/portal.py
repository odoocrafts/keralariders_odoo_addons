import logging
import re
import time
import uuid
from odoo import http, fields, _
from odoo.addons.portal.controllers.portal import CustomerPortal, pager as portal_pager
from odoo.http import request
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.misc import format_date

from odoo.addons.keralariders_logistics.models import indiapost_common as ipc
from odoo.addons.keralariders_logistics.models.indiapost_client import (
    IndiapostApiError,
)
from odoo.addons.keralariders_logistics.models.seller import (
    COD_LEDGER_TRANSFER_TYPES,
)
from odoo.addons.keralariders_logistics.models.seller_survey import (
    MONTHLY_ORDER_SLABS,
)
from odoo.addons.keralariders_logistics.models.whatsapp_order_paste import (
    WHATSAPP_ORDER_LIMIT,
    WHATSAPP_ORDER_TEMPLATE,
    parse_whatsapp_orders,
)

_logger = logging.getLogger(__name__)

# Seller-facing labels for /my/cod_settlements (backend transfer_type keys unchanged).
_COD_SETTLEMENT_SELLER_TYPE_LABELS = {
    'cod_payment': _('COD collected from customer'),
    'cod_pickup': _('COD credited on pickup'),
    'cod_return': _('COD reversed on return'),
    'cod_clearance': _('Settlement to your account'),
    'cod_withdrawal': _('Payout to your bank'),
    'other': _('Transfer to your bank'),
}


class LogisticsPortal(CustomerPortal):

    _BULK_UPLOAD_TOKEN_KEY = 'bulk_upload_token'
    _WHATSAPP_CREATE_TOKEN_KEY = 'whatsapp_create_token'
    _WHATSAPP_ONE_ORDER_TOKEN_KEY = 'whatsapp_one_order_token'
    _WHATSAPP_ADD_SHIPMENTS_TOKEN_KEY = 'whatsapp_add_shipments_token'
    _PICKUP_CONFIRM_TOKEN_PREFIX = 'pickup_confirm_token_'

    @staticmethod
    def _issue_oneshot_token(session_key):
        """Put a fresh one-shot token in the session and return it for the form."""
        token = uuid.uuid4().hex
        request.session[session_key] = token
        return token

    @staticmethod
    def _consume_oneshot_token(session_key, posted_token):
        """Return True once; a replay (double-click, back-button) is False."""
        session_token = request.session.pop(session_key, None)
        return bool(posted_token and session_token and posted_token == session_token)

    @staticmethod
    def _pickup_confirm_token_key(order_id):
        return '%s%s' % (LogisticsPortal._PICKUP_CONFIRM_TOKEN_PREFIX, order_id)

    @staticmethod
    def _cod_settlement_seller_type_label(transfer_type):
        """Map logistics.account.transfer transfer_type to a seller-friendly portal label."""
        return _COD_SETTLEMENT_SELLER_TYPE_LABELS.get(transfer_type) or transfer_type

    @staticmethod
    def _cod_settlement_seller_type_badge(transfer_type, state=None):
        """Soft badge classes: payments vs payouts (draft stays warning)."""
        if state == 'draft':
            return 'bg-warning text-dark'
        if transfer_type in ('cod_payment', 'cod_pickup'):
            return 'bg-info text-dark'
        return 'bg-secondary'

    def _prepare_home_portal_values(self, counters):
        values = super()._prepare_home_portal_values(counters)
        if request.env.user._is_public():
            return values

        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].sudo().search([('partner_id', '=', partner.id)], limit=1)
        values['is_seller'] = bool(seller)
        
        if seller:
            Order = request.env['logistics.order']
            Shipment = request.env['logistics.shipment']
            order_count = Order.search_count(
                [('seller_id', '=', seller.id)] + Order._domain_not_draft()
            )
            values['order_count'] = str(order_count) if order_count > 0 else '0 '

            shipment_count = Shipment.search_count(
                [('seller_id', '=', seller.id)] + Shipment._domain_not_unbooked()
            )
            values['shipment_count'] = str(shipment_count) if shipment_count > 0 else '0 '
            
            wallet = request.env['logistics.wallet'].search([('seller_id', '=', seller.id)], limit=1)
            if wallet:
                symbol = wallet.currency_id.symbol or '₹'
                values['wallet_balance'] = f"{symbol} {wallet.balance:,.2f}"
            else:
                values['wallet_balance'] = "0.00"
                
            Transfer = request.env['logistics.account.transfer'].sudo()
            cod_balance_val = Transfer.get_seller_cod_pending_balance(seller)
            symbol = wallet.currency_id.symbol if wallet else '₹'
            values['cod_balance'] = f"{symbol} {cod_balance_val:,.2f}"
                
            values['charge_calculator'] = ' '
            if seller.delivery_package_id:
                values['delivery_package_name'] = seller.delivery_package_id.name
            else:
                default_package = request.env['logistics.delivery.package'].sudo().search([('is_default', '=', True)], limit=1)
                values['delivery_package_name'] = default_package.name if default_package else "Default"

            acct = (seller.bank_account_number or '').strip()
            values['seller_bank_hint'] = ('•••• %s' % acct[-4:]) if acct else ' '

            survey = request.env['logistics.seller.survey'].sudo().search(
                [('seller_id', '=', seller.id)], limit=1
            )
            values['survey_pending'] = not bool(survey)
            values['survey_card_hint'] = 'Submitted' if survey else 'Pending'

        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        values['is_delivery_executive'] = bool(delivery_executive)
        
        if delivery_executive:
            assigned_shipment_count = delivery_executive._portal_open_task_count()
            values['assigned_shipment_count'] = str(assigned_shipment_count) if assigned_shipment_count > 0 else '0 '
            Transfer = request.env['logistics.account.transfer'].sudo()
            undeposited = 0
            if delivery_executive.default_cash_account_id:
                undeposited = Transfer.search_count([
                    ('transfer_type', '=', 'cod_payment'),
                    ('to_account_id', '=', delivery_executive.default_cash_account_id.id),
                    ('hub_deposit_transfer_id', '=', False),
                ])
            values['cod_undeposited_count'] = str(undeposited) if undeposited else '0 '

        managed_hubs = request.env['logistics.hub'].sudo().search([('manager_ids', 'in', request.env.user.ids)])
        values['is_hub_manager'] = bool(managed_hubs)
        if managed_hubs:
            inventory_count = request.env['logistics.shipment'].sudo().search_count([
                ('custodian_type', '=', 'hub'),
                ('current_hub_id', 'in', managed_hubs.ids),
            ])
            values['hub_inventory_count'] = str(inventory_count) if inventory_count > 0 else '0 '
            values['managed_hub_count'] = str(len(managed_hubs))
            Transfer = request.env['logistics.account.transfer'].sudo()
            hub_accounts = managed_hubs.mapped('cash_account_id')
            unbanked = Transfer.search_count([
                ('transfer_type', '=', 'hub_deposit'),
                ('to_account_id', 'in', hub_accounts.ids),
                ('hub_banking_transfer_id', '=', False),
            ]) if hub_accounts else 0
            values['hub_cod_unbanked_count'] = str(unbanked) if unbanked else '0 '
            pending_pickup_domain = self._hub_pending_pickup_domain(managed_hubs)
            unassigned_pickups = request.env['logistics.shipment'].sudo().search_count(
                pending_pickup_domain + [('pickup_executive_id', '=', False)]
            )
            values['hub_pending_pickup_count'] = str(unassigned_pickups) if unassigned_pickups else '0 '
        
        return values
        
    @http.route(['/my/wallet', '/my/wallet/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_wallet(self, page=1, date_begin=None, date_end=None, sortby=None, **kw):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        wallet = request.env['logistics.wallet'].search([('seller_id', '=', seller.id)], limit=1)
        if not wallet:
            return request.redirect('/my')
            
        Transaction = request.env['logistics.wallet.transaction']
        domain = [('wallet_id', '=', wallet.id)]
        
        searchbar_sortings = {
            'date': {'label': _('Newest'), 'order': 'transaction_date desc, id desc'},
            'amount': {'label': _('Amount'), 'order': 'amount desc'},
        }
        if not sortby:
            sortby = 'date'
        order = searchbar_sortings[sortby]['order']

        transaction_count = Transaction.search_count(domain)
        pager = portal_pager(
            url="/my/wallet",
            url_args={'date_begin': date_begin, 'date_end': date_end, 'sortby': sortby},
            total=transaction_count,
            page=page,
            step=self._items_per_page
        )
        
        transactions = Transaction.search(domain, order=order, limit=self._items_per_page, offset=pager['offset'])
        
        recharge_requests = request.env['logistics.wallet.recharge.request'].search([('wallet_id', '=', wallet.id)], order='create_date desc, id desc')

        values = {
            'wallet': wallet,
            'transactions': transactions,
            'recharge_requests': recharge_requests,
            'page_name': 'wallet',
            'pager': pager,
            'default_url': '/my/wallet',
            'searchbar_sortings': searchbar_sortings,
            'sortby': sortby,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_wallet", values)

    @http.route(['/my/wallet/recharge'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_wallet_recharge(self, **post):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if seller:
            wallet = request.env['logistics.wallet'].search([('seller_id', '=', seller.id)], limit=1)
            amount = float(post.get('amount', 0))
            if amount > 0 and wallet:
                Request = request.env['logistics.wallet.recharge.request']
                if Request._kx_seller_recharge_cooling_down(seller, lock=False):
                    request.session['error'] = Request._kx_recharge_cooldown_message()
                    return request.redirect('/my/wallet')
                upi_id = request.env['ir.config_parameter'].sudo().get_param('keralariders_logistics.logistics_upi_id')
                if not upi_id:
                    request.session['error'] = "UPI recharge is not configured. Please contact the administrator."
                    return request.redirect('/my/wallet')
                
                # Construct UPI URI
                import urllib.parse
                company_name = urllib.parse.quote_plus(request.env.company.name)
                upi_uri = f"upi://pay?pa={upi_id}&pn={company_name}&am={amount:.2f}&cu=INR"
                encoded_uri = urllib.parse.quote_plus(upi_uri)
                # Odoo's internal barcode generator might be restricted or missing python-qrcode, 
                # so we use a reliable external QR generator for the standard UPI URI.
                qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=250x250&data={encoded_uri}"
                recharge_token = uuid.uuid4().hex
                request.session['wallet_recharge_confirm_token'] = recharge_token

                return request.render("keralariders_logistics.portal_my_wallet_recharge_pay", {
                    'amount': amount,
                    'qr_url': qr_url,
                    'upi_uri': upi_uri,
                    'wallet': wallet,
                    'page_name': 'wallet',
                    'recharge_token': recharge_token,
                })
        return request.redirect('/my/wallet')

    @http.route(['/my/wallet/recharge/confirm'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_wallet_recharge_confirm(self, **post):
        posted_token = post.get('recharge_token')
        session_token = request.session.pop('wallet_recharge_confirm_token', None)
        token_ok = bool(posted_token and session_token and posted_token == session_token)

        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if seller and token_ok:
            wallet = request.env['logistics.wallet'].search([('seller_id', '=', seller.id)], limit=1)
            amount = float(post.get('amount', 0))
            if amount > 0 and wallet:
                Request = request.env['logistics.wallet.recharge.request']
                try:
                    Request.create({
                        'seller_id': seller.id,
                        'wallet_id': wallet.id,
                        'requested_amount': amount,
                    })
                    request.session['success'] = "Your transaction will be manually verified from the backend. Please wait for verification."
                except UserError as exc:
                    request.session['error'] = exc.args[0] if exc.args else str(exc)
                except AccessError:
                    request.session['error'] = "Unable to submit your recharge request. Please contact support."
        elif seller:
            # Duplicate or stale confirm — do not create another recharge request.
            request.session['success'] = "Your transaction will be manually verified from the backend. Please wait for verification."
        return request.redirect('/my/wallet')

    def _portal_name_phone_search(self, kw):
        """The seller's search text, limited so a pasted paragraph cannot run."""
        return (kw.get('search') or '').strip()[:80]

    def _portal_name_phone_domain(self, term, on_orders=False):
        """Match a reference, a person's name, or a phone on the seller's rows.

        One box covers both. A phone typed with spaces, dashes or a +91
        prefix still matches the 10 digits stored on the shipment.
        """
        term = (term or '').strip()
        if not term:
            return []
        prefix = 'shipment_ids.' if on_orders else ''
        leaves = [(prefix + 'name', 'ilike', term)]
        if on_orders:
            leaves.append(('name', 'ilike', term))
        else:
            leaves.append(('order_id.name', 'ilike', term))
        for field_name in ('shipping_to_name', 'shipping_from_name'):
            leaves.append((prefix + field_name, 'ilike', term))
        phone_terms = []
        digits = re.sub(r'\D', '', term)
        for candidate in (term, digits, digits[-10:] if len(digits) > 10 else ''):
            if candidate and candidate not in phone_terms:
                phone_terms.append(candidate)
        for field_name in ('shipping_to_mobile', 'shipping_from_phone'):
            for phone_term in phone_terms:
                leaves.append((prefix + field_name, 'ilike', phone_term))
        return ['|'] * (len(leaves) - 1) + leaves

    @http.route(['/my/shipments', '/my/shipments/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_shipments(self, page=1, date_begin=None, date_end=None, sortby=None, **kw):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        Shipment = request.env['logistics.shipment']
        search = self._portal_name_phone_search(kw)
        domain = [('seller_id', '=', seller.id)]
        domain += self._portal_name_phone_domain(search)
        
        searchbar_sortings = {
            'date': {'label': _('Newest'), 'order': 'create_date desc, id desc'},
            'name': {'label': _('Reference'), 'order': 'name'},
        }
        searchbar_inputs = {
            'name_phone': {
                'input': 'name_phone',
                'label': _('Name or phone number'),
            },
        }
        if not sortby or sortby not in searchbar_sortings:
            sortby = 'date'
        order = searchbar_sortings[sortby]['order']

        shipment_count = Shipment.search_count(domain)
        pager = portal_pager(
            url="/my/shipments",
            url_args={
                'date_begin': date_begin, 'date_end': date_end,
                'sortby': sortby, 'search': search, 'search_in': 'name_phone',
            },
            total=shipment_count,
            page=page,
            step=self._items_per_page
        )
        
        shipments = Shipment.search(domain, order=order, limit=self._items_per_page, offset=pager['offset'])
        
        values = {
            'shipments': shipments,
            'page_name': 'shipment',
            'pager': pager,
            'default_url': '/my/shipments',
            'searchbar_sortings': searchbar_sortings,
            'searchbar_inputs': searchbar_inputs,
            'search_in': 'name_phone',
            'search': search,
            'sortby': sortby,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_shipments", values)

    def _portal_seller(self):
        """The logged-in user's seller, or an empty recordset."""
        if request.env.user._is_public():
            return request.env['logistics.seller'].browse()
        return request.env['logistics.seller'].search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1
        )

    def _portal_shipment_form_values(self, seller, **extra):
        """Shared context for the standalone shipment form and the order forms."""
        districts = request.env['logistics.district'].sudo().search([])
        country = request.env.company.country_id or request.env.ref(
            'base.in', raise_if_not_found=False)
        states = request.env['res.country.state'].sudo().search(
            [('country_id', '=', country.id if country else False)]
        )
        values = {
            'seller': seller,
            'districts': districts,
            'states': states,
            'default_state': self._portal_default_state(states),
            'shipment': False,
            'hide_indiapost_pickup_date': False,
            'error': request.session.pop('error', None),
            'whatsapp_order_template': WHATSAPP_ORDER_TEMPLATE,
            'sale_points': self._portal_sale_points(seller),
            **self._shipment_form_indiapost_values(seller),
        }
        values.update(extra)
        return values

    def _portal_sale_points(self, seller):
        if not seller:
            return request.env['logistics.seller.location'].browse()
        return request.env['logistics.seller.location'].sudo().search([
            ('seller_id', '=', seller.id),
        ], order='name, id')

    @staticmethod
    def _portal_default_state(states):
        """Kerala, pre-selected when the shipment has no destination state yet."""
        return (
            states.filtered(lambda s: s.country_id.code == 'IN' and s.code == 'KL')[:1]
            or states.filtered(lambda s: (s.name or '').strip().lower() == 'kerala')[:1]
        )

    @http.route(['/my/shipments/new'], type='http', auth="user", website=True)
    def portal_my_shipments_new(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        values = self._portal_shipment_form_values(seller, page_name='shipment_new')
        return request.render("keralariders_logistics.portal_my_shipment_new", values)

    @staticmethod
    def _shipment_form_indiapost_values(seller):
        """Extra context the creation form needs when the seller uses India Post."""
        Shipment = request.env['logistics.shipment'].sudo()
        uses_indiapost = seller._ip_uses_indiapost() if seller else False
        earliest = fields.Date.add(
            fields.Date.context_today(Shipment),
            days=request.env['logistics.indiapost.client'].sudo()._ip_settings()[
                'indiapost_pickup_lead_days'],
        )
        article_field = Shipment._fields['indiapost_article_type']
        return {
            'uses_indiapost': uses_indiapost,
            'pickup_slots': Shipment._fields['indiapost_pickup_slot'].selection,
            'indiapost_article_types': [
                {'code': code, 'label': label}
                for code, label in article_field.selection
            ],
            'earliest_pickup_date': earliest,
            # Surfaced in the form so sellers know why the box matters, and
            # mirrored server-side by logistics.shipment._check_indiapost_package.
            'parcel_min_length_cm': 14,
            'parcel_min_breadth_cm': 9,
            'max_total_dimension_cm': 300,
        }

    def _portal_destination_from_post(self, post, pincode, require_known_pincode=False,
                                      seller=None):
        """Resolve destination district/state from the form, preferring the pincode.

        Hub sellers stay on the Kerala ``logistics.pincode`` table. India Post
        sellers fall through to the office cache / pincode-search on a miss.
        The web form still offers a Kerala district dropdown as a soft
        fallback when ``require_known_pincode`` is off; unknown pins fail the
        order flow the same way a spreadsheet row does when it is on.
        """
        def _optional_int(key):
            raw = post.get(key)
            if not raw:
                return False
            try:
                return int(raw)
            except (TypeError, ValueError):
                return False

        district_id = _optional_int('shipping_to_district_id')
        state_id = _optional_int('shipping_to_state_id')
        allow_indiapost = bool(seller and seller._ip_uses_indiapost())
        # India Post sellers must resolve the PIN itself; a Kerala district
        # dropdown selection must not mask an invalid destination pincode.
        raise_if_missing = bool(
            require_known_pincode and (allow_indiapost or not district_id)
        )
        resolved = request.env['logistics.district'].sudo().resolve_destination_from_pincode(
            pincode,
            allow_indiapost=allow_indiapost,
            raise_if_missing=raise_if_missing,
        )
        looked_up = resolved.get('district_id') if resolved else False
        if looked_up:
            district_id = district_id or looked_up.id
            state = resolved.get('state_id') or looked_up.state_id
            state_id = state_id or (state.id if state else False)
        elif require_known_pincode and (allow_indiapost or not district_id):
            raise UserError(
                _('%s is not a valid delivery pincode.') % pincode
            )
        return district_id, state_id

    def _portal_draft_shipment_vals(self, seller, post, order=None,
                                   require_known_pincode=False):
        """Whitelist of shipment create values from a portal POST.

        Charge, tax, wallet and fulfilment fields are never copied from the
        request: the seller's record decides the carrier, and the rate card /
        India Post quote decide the price. A crafted form cannot reopen the
        tampering hole closed in 993b0d1.
        """
        shipping_to_name = (post.get('shipping_to_name') or '').strip()
        shipping_to_mobile = (post.get('shipping_to_mobile') or '').strip()
        shipping_to_address = (post.get('shipping_to_address') or '').strip()
        shipping_to_zip = (post.get('shipping_to_zip') or '').strip()
        item_description = (post.get('item_description') or '').strip()
        missing = []
        if not shipping_to_name:
            missing.append('Customer Name')
        if not shipping_to_mobile:
            missing.append('Phone Number')
        if not shipping_to_address:
            missing.append('Address')
        if not shipping_to_zip:
            missing.append('Pincode')
        if not item_description:
            missing.append('Item Description')
        if missing:
            raise UserError(_("Missing required fields: %s") % ', '.join(missing))

        try:
            total_weight = float(post.get('total_weight') or 0)
        except (TypeError, ValueError):
            raise UserError("Weight must be greater than 0.")
        if total_weight <= 0:
            raise UserError("Weight must be greater than 0.")

        Shipment = request.env['logistics.shipment'].sudo()
        sale_point = Shipment._sale_point_from_name(seller, post.get('sale_point'))
        shipping_from_vals = Shipment._shipping_from_vals_for_seller(seller, sale_point)
        if not shipping_from_vals.get('shipping_from_zip'):
            raise UserError(_("Update seller pickup pincode before creating shipments."))

        district_id, state_id = self._portal_destination_from_post(
            post, shipping_to_zip, require_known_pincode=require_known_pincode,
            seller=seller,
        )

        payment_type = (post.get('order_payment_type') or 'prepaid').strip().lower()
        if payment_type not in ('prepaid', 'cod'):
            payment_type = 'prepaid'
        try:
            order_value = float(post.get('total_order_value') or 0)
        except (TypeError, ValueError):
            order_value = 0.0

        package_post = post
        pickup_fallback = post.get('pickup_date') or (
            order.pickup_date if order else None
        )
        if pickup_fallback and not post.get('indiapost_pickup_date'):
            package_post = dict(post, indiapost_pickup_date=pickup_fallback)

        vals = {
            'seller_id': seller.id,
            'shipping_to_name': shipping_to_name,
            'shipping_to_address': shipping_to_address,
            'shipping_to_zip': shipping_to_zip,
            'shipping_to_district_id': district_id,
            'shipping_to_state_id': state_id,
            'shipping_to_mobile': shipping_to_mobile,
            'item_description': item_description,
            'total_weight': total_weight,
            'order_payment_type': payment_type,
            'total_order_value': order_value,
            'billing_same_as_shipping': True,
            'state': 'order_added',
            **shipping_from_vals,
            **self._shipment_package_vals(package_post, seller),
        }
        if order:
            vals['order_id'] = order.id
        return vals

    def _portal_create_draft_shipment(self, seller, post, order=None,
                                      require_known_pincode=False):
        """Create one draft shipment the same way bulk upload does."""
        vals = self._portal_draft_shipment_vals(
            seller, post, order=order,
            require_known_pincode=require_known_pincode,
        )
        shipment = request.env['logistics.shipment'].sudo().create(vals)
        if shipment.order_payment_type == 'cod':
            shipment.cod_amount = shipment.total_order_value
        warning = self._shipment_quote_after_create(shipment)
        return shipment, warning

    @http.route(['/my/shipments/create'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_shipments_create(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        try:
            shipment, warning = self._portal_create_draft_shipment(seller, post)
            message = f"Shipment '{shipment.name}' saved as Draft!"
            request.session['success'] = f"{message} {warning}".strip()
            return request.redirect('/my/shipments')
        except Exception as e:
            request.session['error'] = str(e)
            return request.redirect('/my/shipments/new')

    @staticmethod
    def _shipment_package_vals(post, seller, prefix=''):
        """Dimension and pickup values from a portal form or spreadsheet row.

        Dimensions are mandatory for India Post sellers: the carrier prices on
        volume and refuses parcels below 14 x 9 cm outright, so a shipment
        without them cannot be booked or even quoted.
        """
        uses_indiapost = seller._ip_uses_indiapost() if seller else False

        def number(key):
            raw = post.get(prefix + key)
            if raw in (None, ''):
                return 0.0
            try:
                return float(raw)
            except (TypeError, ValueError):
                raise UserError(
                    _('"%(value)s" is not a valid measurement for %(field)s.')
                    % {'value': raw, 'field': key.replace('_cm', '')}
                )

        length = number('length_cm')
        breadth = number('breadth_cm')
        height = number('height_cm')
        if uses_indiapost and not (length > 0 and breadth > 0 and height > 0):
            raise UserError(_(
                'Length, breadth and height (in cm) are required. India Post '
                'prices on package size as well as weight.'
            ))

        vals = {
            'length_cm': length,
            'breadth_cm': breadth,
            'height_cm': height,
            'is_cylindrical': bool(post.get(prefix + 'is_cylindrical')),
        }
        if uses_indiapost:
            vals['indiapost_article_type'] = LogisticsPortal._ip_article_type_from_post(
                post, prefix=prefix)
            slot = post.get(prefix + 'indiapost_pickup_slot')
            valid_slots = dict(
                request.env['logistics.shipment']
                ._fields['indiapost_pickup_slot'].selection)
            vals['indiapost_pickup_slot'] = slot if slot in valid_slots \
                else next(iter(valid_slots))
            pickup_date = post.get(prefix + 'indiapost_pickup_date')
            if pickup_date:
                vals['indiapost_pickup_date'] = pickup_date
        return vals

    # Above this many shipments, pricing the upload inline would mean one API
    # round trip per row inside a web request. Those orders are priced when the
    # seller requests pickup instead.
    _BULK_INLINE_QUOTE_LIMIT = 25

    def _bulk_quote_indiapost(self, order):
        """Price the India Post shipments of a freshly uploaded order."""
        shipments = order.shipment_ids.filtered(
            lambda s: s.is_indiapost and s.indiapost_needs_quote)
        if not shipments:
            return ''
        if len(shipments) > self._BULK_INLINE_QUOTE_LIMIT:
            return _(
                'Delivery charges will be confirmed from live India Post rates '
                'when you request pickup.'
            )
        failures = 0
        for shipment in shipments:
            try:
                with request.env.cr.savepoint():
                    shipment.sudo()._ip_quote_and_store()
            except Exception:
                failures += 1
                _logger.warning('India Post rate lookup failed for %s',
                                shipment.name, exc_info=True)
        if failures:
            return _(
                '%s shipment(s) could not be priced against India Post just '
                'now; their charges will be confirmed when you request pickup.'
            ) % failures
        return ''

    @staticmethod
    def _shipment_quote_after_create(shipment):
        """Price an India Post shipment right after creation.

        Returns a short message for the seller. Transient rate lookup failures
        must not undo a valid shipment (the wallet debit at pickup re-quotes).
        An unknown destination pincode is not transient: re-raise so create
        rolls back and the portal flashes a pink warning.
        """
        if not shipment.is_indiapost:
            return ''
        try:
            shipment.sudo()._ip_quote_and_store()
        except (UserError, ValidationError) as exc:
            message = exc.args[0] if exc.args else str(exc)
            if ipc.is_pincode_not_found_message(message):
                pin = ipc.extract_pincode_from_message(
                    message, shipment.shipping_to_zip)
                raise UserError(
                    _('%s is not a valid delivery pincode.') % pin
                ) from exc
            _logger.warning(
                'India Post rate lookup failed for new shipment %s: %s',
                shipment.name, message,
            )
            return _(
                'India Post rates could not be fetched just now, so the '
                'delivery charge will be confirmed when you request pickup.'
            )
        except IndiapostApiError as exc:
            if ipc.is_pincode_not_found_message(exc.message):
                pin = ipc.extract_pincode_from_message(
                    exc.message, shipment.shipping_to_zip)
                raise UserError(
                    _('%s is not a valid delivery pincode.') % pin
                ) from exc
            _logger.warning(
                'India Post rate lookup failed for new shipment %s',
                shipment.name, exc_info=True,
            )
            return _(
                'India Post rates could not be fetched just now, so the '
                'delivery charge will be confirmed when you request pickup.'
            )
        except Exception:
            _logger.warning(
                'India Post rate lookup failed for new shipment %s',
                shipment.name, exc_info=True,
            )
            return _(
                'India Post rates could not be fetched just now, so the '
                'delivery charge will be confirmed when you request pickup.'
            )
        return _('India Post charge: %s.') % shipment.currency_id.format(
            shipment.delivery_charges_total)
            
    @staticmethod
    def _bulk_cell_text(value):
        """Cell text for a bulk row.

        Excel stores phones and pincodes as numbers. A whole number must come
        back as ``682001``, not ``682001.0``, or the pincode lookup misses.
        """
        import re

        if value in (None, False) or isinstance(value, bool):
            return ''
        if isinstance(value, float):
            if value.is_integer():
                return str(int(value))
            return ('%s' % value).strip()
        if isinstance(value, int):
            return str(value)
        text = str(value).strip()
        if re.fullmatch(r'\d+\.0+', text):
            return text.split('.', 1)[0]
        return text

    @classmethod
    def _bulk_workbook_rows(cls, raw):
        """Data rows from the first sheet as ``(excel_row_number, header_dict)``."""
        import io

        if not raw:
            raise UserError(_("Upload the Excel template (.xlsx)."))
        try:
            import openpyxl
        except ImportError as exc:
            raise UserError(_(
                "Reading this spreadsheet needs the Python package openpyxl."
            )) from exc
        try:
            workbook = openpyxl.load_workbook(
                io.BytesIO(raw), data_only=True, read_only=True)
        except Exception as exc:
            raise UserError(_(
                "Could not read this file as an Excel workbook (.xlsx). "
                "In Excel choose Save As and pick Excel Workbook (*.xlsx)."
            )) from exc
        try:
            sheet = workbook.worksheets[0] if workbook.worksheets else None
            if sheet is None:
                raise UserError(_("The workbook has no sheet."))
            headers = None
            parsed = []
            for excel_row, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                cells = [cls._bulk_cell_text(value) for value in (values or ())]
                if headers is None:
                    if not any(cells):
                        continue
                    headers = cells
                    continue
                if not any(cells):
                    continue
                row = {}
                for index, header in enumerate(headers):
                    if not header:
                        continue
                    row[header] = cells[index] if index < len(cells) else ''
                parsed.append((excel_row, row))
            if headers is None:
                raise UserError(_(
                    "The spreadsheet has no header row. Download the template "
                    "and keep the first row."
                ))
            return parsed
        finally:
            workbook.close()

    def _bulk_upload_template_xlsx(self, uses_indiapost):
        """Filled-in sample workbook. Phone and pincode columns stay text."""
        import io

        import openpyxl
        from openpyxl.styles import Alignment, Font
        from openpyxl.utils import get_column_letter

        headers = [
            'Customer Name*',
            'Phone Number* (mandatory)',
            'Address* (mandatory)',
            'Pincode* (mandatory)',
            'Weight (kg)*',
            'Item Description*',
            'Payment Type (prepaid/cod)',
            'Total Order Value',
        ]
        # Dimensions are only mandatory for India Post sellers, but they are
        # offered to everyone so a seller moving between carriers does not have
        # to change their spreadsheet.
        headers += [
            'Length (cm)*' if uses_indiapost else 'Length (cm)',
            'Breadth (cm)*' if uses_indiapost else 'Breadth (cm)',
            'Height (cm)*' if uses_indiapost else 'Height (cm)',
            'Sale point',
        ]
        samples = [
            ['John Doe', '9876543210', '123 Main St, Apt 4B', '682001',
             1.5, 'Electronics', 'prepaid', 0, 30, 20, 15, ''],
            ['Jane Smith', '9988776655', '456 Market Road', '695001',
             2.0, 'Clothing', 'cod', 1500, 25, 18, 10, ''],
        ]
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Shipments'
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for sample in samples:
            sheet.append(sample)
        # Pre-format the columns sellers type into, so a phone or pincode is
        # stored as text instead of a number Excel may round or suffix with .0.
        for excel_row in range(2, 501):
            sheet.cell(excel_row, 2).number_format = '@'
            sheet.cell(excel_row, 4).number_format = '@'
        sheet.auto_filter.ref = 'A1:%s1' % get_column_letter(len(headers))
        sheet.freeze_panes = 'A2'
        widths = {
            1: 22, 2: 28, 3: 36, 4: 22, 5: 14, 6: 22, 7: 28, 8: 18,
            9: 14, 10: 16, 11: 14, 12: 16,
        }
        for index, width in widths.items():
            sheet.column_dimensions[get_column_letter(index)].width = width
        notes = workbook.create_sheet('Notes')
        notes['A1'] = 'How to fill this sheet'
        notes['A1'].font = Font(bold=True)
        notes['A1'].alignment = Alignment(wrap_text=True)
        note_lines = [
            'Fill the Shipments sheet. Do not rename the header row.',
            'Phone Number, Address, and Pincode are required on every row.',
            'Payment Type is prepaid or cod. A blank payment is treated as prepaid.',
            'Save this file as Excel Workbook (.xlsx). Do not save it as CSV.',
        ]
        if uses_indiapost:
            note_lines.append(
                'India Post prices on size as well as weight. Parcels must '
                'measure at least 14 cm x 9 cm at every weight, and length + '
                'breadth + height must not exceed 300 cm. Pad small items out '
                'to at least 14 x 9 x 1 cm or they cannot be shipped at all. '
                'Speed Post vs Business Parcel is chosen on the upload form '
                'and printed on the label.'
            )
        for offset, line in enumerate(note_lines, start=3):
            notes.cell(offset, 1, line)
        notes.column_dimensions['A'].width = 110
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()

    @http.route(['/my/shipments/bulk_upload/template'], type='http', auth="user", website=True)
    def portal_my_shipments_bulk_upload_template(self, **kw):
        seller = request.env['logistics.seller'].sudo().search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1)
        uses_indiapost = seller._ip_uses_indiapost() if seller else True
        content = self._bulk_upload_template_xlsx(uses_indiapost)
        headers = [
            ('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
            ('Content-Disposition', 'attachment; filename="Shipments_Bulk_Upload_Template.xlsx"'),
        ]
        return request.make_response(content, headers=headers)

    @http.route(['/my/orders', '/my/orders/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_orders(self, page=1, date_begin=None, date_end=None, sortby=None, **kw):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        Order = request.env['logistics.order']
        # The carrier is chosen on the seller by an administrator. The portal
        # does not offer a switch, and a query parameter cannot change it.
        carrier = seller._ip_fulfilment_method()
        if carrier not in ('own_network', 'indiapost'):
            carrier = 'indiapost'
        search = self._portal_name_phone_search(kw)
        domain = [
            ('seller_id', '=', seller.id),
            ('shipment_ids.fulfilment_method', '=', carrier),
        ]
        domain += self._portal_name_phone_domain(search, on_orders=True)
        
        searchbar_sortings = {
            'date': {'label': _('Newest'), 'order': 'create_date desc, id desc'},
            'name': {'label': _('Reference'), 'order': 'name'},
        }
        searchbar_inputs = {
            'name_phone': {
                'input': 'name_phone',
                'label': _('Name or phone number'),
            },
        }
        if not sortby or sortby not in searchbar_sortings:
            sortby = 'date'
        order = searchbar_sortings[sortby]['order']

        order_count = Order.search_count(domain)
        pager = portal_pager(
            url="/my/orders",
            url_args={
                'date_begin': date_begin, 'date_end': date_end,
                'sortby': sortby, 'search': search, 'search_in': 'name_phone',
            },
            total=order_count,
            page=page,
            step=self._items_per_page
        )
        
        orders = Order.search(domain, order=order, limit=self._items_per_page, offset=pager['offset'])
        
        values = {
            'orders': orders,
            'page_name': 'order',
            'pager': pager,
            'default_url': '/my/orders',
            'searchbar_sortings': searchbar_sortings,
            'searchbar_inputs': searchbar_inputs,
            'search_in': 'name_phone',
            'search': search,
            'sortby': sortby,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
            'warning': request.session.pop('warning', None),
        }
        return request.render("keralariders_logistics.portal_my_orders", values)

    @http.route(['/my/orders/<int:order_id>'], type='http', auth="user", website=True)
    def portal_my_order_detail(self, order_id=None, **kw):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        order = request.env['logistics.order'].search([('id', '=', order_id), ('seller_id', '=', seller.id)], limit=1)
        if not order:
            return request.redirect('/my/orders')
            
        wallet = request.env['logistics.wallet'].search([('seller_id', '=', seller.id)], limit=1)
        
        values = {
            'order': order,
            'wallet': wallet,
            'page_name': 'order',
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        if order.state == 'draft':
            values['pickup_confirm_token'] = self._issue_oneshot_token(
                self._pickup_confirm_token_key(order.id),
            )
        return request.render("keralariders_logistics.portal_my_order_detail", values)

    def _portal_print_awb_denied(self, redirect_url, print_state=False):
        if print_state in ('pending', 'failed'):
            request.session['error'] = _(
                'India Post booking is still in progress. Print will be '
                'available once the India Post article number is allocated.'
            )
        else:
            request.session['error'] = _(
                'AWB labels are available after you request pickup.'
            )
        return request.redirect(redirect_url)

    @staticmethod
    def _portal_print_status_ids(raw):
        ids = []
        for part in (raw or '').split(',')[:200]:
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
        return ids

    @http.route(['/my/print_status'], type='http', auth="user",
                methods=['GET'])
    def portal_my_print_status(self, shipments=None, orders=None, **kw):
        """Print control state for the seller's own shipments / orders.

        Polled by the portal while an India Post booking is still storing
        its article number, so Print flips to ready without a reload.
        """
        seller = self._portal_seller()
        result = {'shipments': {}, 'orders': {}}
        if not seller:
            return request.make_json_response(result, status=403)
        shipment_ids = self._portal_print_status_ids(shipments)
        if shipment_ids:
            for shipment in request.env['logistics.shipment'].search([
                ('id', 'in', shipment_ids),
                ('seller_id', '=', seller.id),
            ]):
                result['shipments'][str(shipment.id)] = \
                    shipment.portal_awb_print_state()
        order_ids = self._portal_print_status_ids(orders)
        if order_ids:
            for order in request.env['logistics.order'].search([
                ('id', 'in', order_ids),
                ('seller_id', '=', seller.id),
            ]):
                result['orders'][str(order.id)] = order.portal_awb_print_state()
        return request.make_json_response(
            result, headers=[('Cache-Control', 'no-store')])

    def _portal_awb_pdf_redirect(self, shipment_ids, paper=None):
        xmlid = request.env['logistics.shipment']._awb_report_xmlid_for_paper(
            paper)
        ids_str = ','.join(str(sid) for sid in shipment_ids)
        return request.redirect(f'/report/pdf/{xmlid}/{ids_str}')

    def _portal_print_indiapost_label_denied(self, redirect_url):
        request.session['error'] = _(
            'India Post address labels are printed by KeralaXpress staff.'
        )
        return request.redirect(redirect_url)

    @http.route(['/my/orders/<int:order_id>/print'], type='http', auth="user", website=True)
    def portal_my_order_print(self, order_id=None, **kw):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        order = request.env['logistics.order'].search([('id', '=', order_id), ('seller_id', '=', seller.id)], limit=1)
        if not order:
            return request.redirect('/my/orders')

        print_state = order.portal_awb_print_state()
        if print_state != 'ready':
            return self._portal_print_awb_denied(
                f'/my/orders/{order.id}', print_state)
            
        shipment_ids = order.shipment_ids.ids
        if not shipment_ids:
            request.session['error'] = "No shipments found for this order."
            return request.redirect(f'/my/orders/{order.id}')
            
        return self._portal_awb_pdf_redirect(shipment_ids, kw.get('paper'))

    @http.route(['/my/orders/print'], type='http', auth="user", website=True)
    def portal_my_orders_print_selected(self, orders=None, paper=None, **kw):
        """Print AWBs for the seller's ticked orders.

        Orders that are draft, cancelled, or still waiting on an India Post
        article number are skipped. Other sellers' ids are ignored.
        """
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        order_ids = self._portal_print_status_ids(orders)
        found = request.env['logistics.order'].search([
            ('id', 'in', order_ids),
            ('seller_id', '=', seller.id),
        ])
        by_id = {order.id: order for order in found}
        selected = [by_id[order_id] for order_id in order_ids if order_id in by_id]
        printable = [order for order in selected if order.portal_awb_printable()]
        skipped = len(selected) - len(printable)
        shipment_ids = []
        for order in printable:
            shipment_ids.extend(order.shipment_ids.ids)

        if not shipment_ids:
            request.session['error'] = _(
                'None of the selected orders can be printed. Draft, cancelled, '
                'and India Post orders still waiting for an article number '
                'were skipped.'
            )
            response = request.redirect('/my/orders')
            # The PDF tab follows this redirect and consumes the session
            # error. Keep a short-lived cookie so the Orders tab the seller
            # printed from can still show the same message after reload.
            response.set_cookie(
                'kx_bulk_print_error', '1', max_age=120, path='/my',
                samesite='Lax',
            )
            return response

        if skipped:
            request.session['warning'] = _(
                'Printed the orders that are ready. Skipped %(count)s order(s) '
                'that are draft, cancelled, or still waiting for an India Post '
                'article number.'
            ) % {'count': skipped}
        return self._portal_awb_pdf_redirect(shipment_ids, paper or kw.get('paper'))

    @http.route(['/my/orders/new'], type='http', auth="user", website=True)
    def portal_my_orders_new(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        values = {
            'page_name': 'order_new',
            'seller': seller,
            'error': request.session.pop('error', None),
            'bulk_upload_token': self._issue_oneshot_token(
                self._BULK_UPLOAD_TOKEN_KEY,
            ),
            'whatsapp_order_template': WHATSAPP_ORDER_TEMPLATE,
            'whatsapp_create_token': self._issue_oneshot_token(
                self._WHATSAPP_CREATE_TOKEN_KEY,
            ),
            'sale_points': self._portal_sale_points(seller),
            **self._shipment_form_indiapost_values(seller),
        }
        return request.render("keralariders_logistics.portal_my_order_new", values)

    def _portal_seller_order(self, seller, order_id):
        """The seller's order, or an empty recordset if it is not theirs."""
        if not seller or not order_id:
            return request.env['logistics.order'].browse()
        return request.env['logistics.order'].search([
            ('id', '=', order_id),
            ('seller_id', '=', seller.id),
        ], limit=1)

    @http.route(['/my/orders/manual'], type='http', auth="user", website=True)
    def portal_my_orders_manual(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        values = self._portal_shipment_form_values(
            seller, page_name='order_manual', hide_indiapost_pickup_date=True,
        )
        values['whatsapp_one_order_token'] = self._issue_oneshot_token(
            self._WHATSAPP_ONE_ORDER_TOKEN_KEY,
        )
        return request.render("keralariders_logistics.portal_my_order_manual", values)

    @http.route(['/my/orders/create'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_orders_create(self, **post):
        """Create one order and its first shipment from the portal form.

        Validates the shipment before inserting the order so a missing
        customer / pincode / weight cannot leave a headless draft behind.
        Charge and fulfilment fields in the POST are ignored; the same
        create path as bulk upload prices the parcel.
        """
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        try:
            pickup_date = (post.get('pickup_date') or '').strip()
            if not pickup_date:
                raise UserError(_("Pickup date is required."))
            vals = self._portal_draft_shipment_vals(
                seller, post, require_known_pincode=True,
            )
            with request.env.cr.savepoint():
                order = request.env['logistics.order'].sudo().create({
                    'seller_id': seller.id,
                    'pickup_date': pickup_date,
                })
                vals['order_id'] = order.id
                shipment = request.env['logistics.shipment'].sudo().create(vals)
                if shipment.order_payment_type == 'cod':
                    shipment.cod_amount = shipment.total_order_value
                warning = self._shipment_quote_after_create(shipment)
            message = _("Order '%s' created with 1 shipment.") % order.name
            request.session['success'] = f"{message} {warning}".strip()
            return request.redirect(f'/my/orders/{order.id}')
        except Exception as e:
            request.session['error'] = str(e)
            return request.redirect('/my/orders/manual')

    @http.route(
        ['/my/orders/<int:order_id>/shipments/new'],
        type='http', auth="user", website=True,
    )
    def portal_my_order_shipment_new(self, order_id=None, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        order = self._portal_seller_order(seller, order_id)
        if not order:
            return request.redirect('/my/orders')
        if order.state != 'draft':
            request.session['error'] = _(
                "Shipments can only be added while the order is still a draft."
            )
            return request.redirect(f'/my/orders/{order.id}')
        values = self._portal_shipment_form_values(
            seller,
            page_name='order_shipment_new',
            order=order,
            hide_indiapost_pickup_date=True,
        )
        values['whatsapp_add_shipments_token'] = self._issue_oneshot_token(
            self._WHATSAPP_ADD_SHIPMENTS_TOKEN_KEY,
        )
        return request.render(
            "keralariders_logistics.portal_my_order_shipment_new", values,
        )

    @http.route(
        ['/my/orders/<int:order_id>/shipments/create'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_order_shipment_create(self, order_id=None, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        order = self._portal_seller_order(seller, order_id)
        if not order:
            return request.redirect('/my/orders')
        if order.state != 'draft':
            request.session['error'] = _(
                "Shipments can only be added while the order is still a draft."
            )
            return request.redirect(f'/my/orders/{order.id}')
        try:
            _shipment, warning = self._portal_create_draft_shipment(
                seller, post, order=order, require_known_pincode=True,
            )
            message = _("Shipment added to order '%s'.") % order.name
            request.session['success'] = f"{message} {warning}".strip()
            return request.redirect(f'/my/orders/{order.id}')
        except Exception as e:
            request.session['error'] = str(e)
            return request.redirect(f'/my/orders/{order.id}/shipments/new')

    @http.route(['/my/orders/bulk_upload'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_orders_bulk_upload(self, **post):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
            
        if not self._consume_oneshot_token(
            self._BULK_UPLOAD_TOKEN_KEY, post.get('bulk_upload_token'),
        ):
            request.session['error'] = (
                "This upload was already submitted. Open your orders list "
                "to continue, or start a new upload."
            )
            return request.redirect('/my/orders')

        excel_file = post.get('excel_file')
        pickup_date = post.get('pickup_date')
        if not excel_file or not pickup_date:
            request.session['error'] = "Missing file or pickup date."
            return request.redirect('/my/orders/new')

        # Seller origin (from) must exist before any shipment INSERT — required column.
        Shipment = request.env['logistics.shipment'].sudo()
        shipping_from_vals = Shipment._shipping_from_vals_for_seller(seller)
        if not shipping_from_vals.get('shipping_from_zip'):
            request.session['error'] = "Update seller pickup pincode before uploading"
            return request.redirect('/my/orders/new')

        order = None
        try:
            import re

            def _sheet_cell(row, *aliases):
                """Read a cell by exact or normalized header (strips * / (mandatory))."""
                for alias in aliases:
                    val = row.get(alias)
                    if val is not None and str(val).strip() != '':
                        return str(val).strip()
                normalized = {
                    re.sub(r'\s*\(mandatory\)\s*', '', re.sub(r'\*+', '', (k or ''))).strip().lower(): v
                    for k, v in row.items()
                }
                for alias in aliases:
                    key = re.sub(r'\s*\(mandatory\)\s*', '', re.sub(r'\*+', '', alias)).strip().lower()
                    val = normalized.get(key)
                    if val is not None and str(val).strip() != '':
                        return str(val).strip()
                return ''

            upload_name = (getattr(excel_file, 'filename', None) or '').lower()
            if upload_name.endswith('.csv'):
                raise UserError(_(
                    "Upload an Excel workbook (.xlsx), not a CSV. In Excel "
                    "choose Save As and pick Excel Workbook (*.xlsx)."
                ))
            sheet_rows = self._bulk_workbook_rows(excel_file.read())

            success_count = 0
            failed_count = 0
            failure_reasons = []

            order = request.env['logistics.order'].sudo().create({
                'seller_id': seller.id,
                'pickup_date': pickup_date,
            })

            for row_num, row in sheet_rows:
                customer_name = _sheet_cell(row, 'Customer Name*', 'Customer Name')
                phone = _sheet_cell(row, 'Phone Number* (mandatory)', 'Phone Number*', 'Phone Number')
                address = _sheet_cell(row, 'Address* (mandatory)', 'Address*', 'Address')
                pincode = _sheet_cell(row, 'Pincode* (mandatory)', 'Pincode*', 'Pincode')
                weight_str = _sheet_cell(row, 'Weight (kg)*', 'Weight (kg)')
                description = _sheet_cell(row, 'Item Description*', 'Item Description')
                payment_type = (_sheet_cell(row, 'Payment Type (prepaid/cod)') or '').strip().lower()
                order_value_str = _sheet_cell(row, 'Total Order Value') or '0'

                missing_fields = []
                if not customer_name:
                    missing_fields.append('Customer Name')
                if not phone:
                    missing_fields.append('Phone Number')
                if not address:
                    missing_fields.append('Address')
                if not pincode:
                    missing_fields.append('Pincode')
                if not weight_str:
                    missing_fields.append('Weight')
                if not description:
                    missing_fields.append('Item Description')
                if missing_fields:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(
                            f"Row {row_num}: missing {', '.join(missing_fields)}"
                        )
                    continue
                    
                try:
                    weight = float(weight_str)
                    order_value = float(order_value_str) if order_value_str else 0.0
                except ValueError:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(f"Row {row_num}: invalid weight or order value")
                    continue
                    
                district_id = False
                state_id = False
                try:
                    resolved = request.env['logistics.district'].sudo().resolve_destination_from_pincode(
                        pincode,
                        allow_indiapost=seller._ip_uses_indiapost(),
                        raise_if_missing=True,
                    )
                except UserError as exc:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(
                            f"Row {row_num}: {exc.args[0] if exc.args else exc}"
                        )
                    continue
                district = resolved.get('district_id')
                if not district:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(f"Row {row_num}: unknown pincode {pincode}")
                    continue
                district_id = district.id
                state = resolved.get('state_id') or district.state_id
                state_id = state.id if state else False
                    
                if payment_type not in ['prepaid', 'cod']:
                    payment_type = 'prepaid'

                try:
                    # India Post product is order-level, like pickup date: the
                    # radios on this form apply to every row. Hub sellers never
                    # receive the field, and _shipment_package_vals ignores it
                    # unless the seller actually uses India Post.
                    package_vals = self._shipment_package_vals({
                        'length_cm': _sheet_cell(row, 'Length (cm)*', 'Length (cm)'),
                        'breadth_cm': _sheet_cell(row, 'Breadth (cm)*', 'Breadth (cm)'),
                        'height_cm': _sheet_cell(row, 'Height (cm)*', 'Height (cm)'),
                        'indiapost_pickup_date': pickup_date,
                        'indiapost_article_type': post.get(
                            'indiapost_article_type'),
                    }, seller)
                except UserError as exc:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(
                            f"Row {row_num}: {exc.args[0] if exc.args else exc}")
                    continue

                try:
                    sale_point = Shipment._sale_point_from_name(
                        seller, _sheet_cell(row, 'Sale point', 'Sale Point', 'Salepoint'),
                    )
                    row_from = Shipment._shipping_from_vals_for_seller(seller, sale_point)
                except UserError as exc:
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(
                            f"Row {row_num}: {exc.args[0] if exc.args else exc}")
                    continue

                shipment_vals = {
                    'order_id': order.id,
                    'seller_id': seller.id,
                    'shipping_to_name': customer_name,
                    'shipping_to_address': address,
                    'shipping_to_zip': pincode,
                    'shipping_to_district_id': district_id,
                    'shipping_to_state_id': state_id,
                    'shipping_to_mobile': phone,
                    'item_description': description,
                    'total_weight': weight,
                    'order_payment_type': payment_type,
                    'total_order_value': order_value,
                    'billing_same_as_shipping': True,
                    'state': 'order_added',
                    # Seller origin, or this row's sale point when the column names one.
                    **row_from,
                    **package_vals,
                }

                try:
                    # A savepoint so one unshippable row cannot poison the
                    # transaction for the rows that follow it.
                    with request.env.cr.savepoint():
                        shipment = Shipment.create(shipment_vals)
                except (UserError, ValidationError) as exc:
                    # Most often a package India Post cannot carry. Report the
                    # row rather than failing the whole upload.
                    failed_count += 1
                    if len(failure_reasons) < 5:
                        failure_reasons.append(
                            f"Row {row_num}: {exc.args[0] if exc.args else exc}")
                    continue
                if shipment.order_payment_type == 'cod':
                    shipment.cod_amount = shipment.total_order_value
                success_count += 1

            quote_note = self._bulk_quote_indiapost(order)

            if success_count == 0:
                order.sudo().unlink()
                detail = ('; '.join(failure_reasons)) if failure_reasons else ''
                request.session['error'] = (
                    "All rows failed validation (phone, address, and pincode are mandatory). "
                    "Order not created."
                    + (f" {detail}" if detail else "")
                )
                return request.redirect('/my/orders/new')
                
            msg = f"Order created with {success_count} shipments."
            if failed_count > 0:
                msg += f" {failed_count} rows failed validation and were skipped."
                if failure_reasons:
                    msg += " " + '; '.join(failure_reasons)
            if quote_note:
                msg += " " + quote_note

            request.session['success'] = msg
            return request.redirect(f'/my/orders/{order.id}')

        except UserError as e:
            if order and not order.shipment_ids:
                order.sudo().unlink()
            request.session['error'] = e.args[0] if e.args else str(e)
            return request.redirect('/my/orders/new')
        except Exception as e:
            if order and not order.shipment_ids:
                order.sudo().unlink()
            err = str(e)
            # Avoid exposing raw Postgres constraint / SQL errors on the portal.
            if 'shipping_from_zip' in err or 'not-null' in err.lower() or 'NotNullViolation' in type(e).__name__:
                request.session['error'] = "Update seller pickup pincode before uploading"
            else:
                request.session['error'] = "Error processing file. Please check your Excel file and try again."
            return request.redirect('/my/orders/new')

    @staticmethod
    def _portal_json(payload, status=200):
        if hasattr(request, 'make_json_response'):
            return request.make_json_response(payload, status=status)
        import json
        return request.make_response(
            json.dumps(payload),
            headers=[('Content-Type', 'application/json')],
            status=status,
        )

    @staticmethod
    def _whatsapp_preview_payload(blocks):
        preview = []
        for block in blocks:
            post = block.get('post') or {}
            payment = post.get('order_payment_type')
            preview.append({
                'index': block['index'],
                'ok': bool(block['ok']),
                'reason': block.get('reason') or '',
                'name': post.get('shipping_to_name') or '',
                'mobile': post.get('shipping_to_mobile') or '',
                'pincode': post.get('shipping_to_zip') or '',
                'payment': 'COD' if payment == 'cod' else ('Prepaid' if block['ok'] else ''),
            })
        ok_count = sum(1 for block in blocks if block['ok'])
        return {
            'ok_count': ok_count,
            'fail_count': len(blocks) - ok_count,
            'blocks': preview,
        }

    def _portal_indian_states(self):
        country = request.env.company.country_id or request.env.ref(
            'base.in', raise_if_not_found=False)
        return request.env['res.country.state'].sudo().search([
            ('country_id', '=', country.id if country else False),
        ])

    @staticmethod
    def _portal_state_from_name(states, name):
        wanted = (name or '').strip().lower()
        if not wanted:
            return states.browse()
        exact = states.filtered(
            lambda state: (state.name or '').strip().lower() == wanted)
        if exact:
            return exact[:1]
        return states.filtered(
            lambda state: (state.code or '').strip().lower() == wanted)[:1]

    def _portal_whatsapp_post(self, block_post, pickup_date, article_type):
        """Form-shaped values for one pasted message.

        Omitted state becomes Kerala, and an omitted India Post service becomes
        the bulk form's choice, which itself defaults to Business Parcel.
        """
        post = dict(block_post)
        post['pickup_date'] = pickup_date
        state_name = (post.pop('shipping_to_state_name', None) or '').strip()
        states = self._portal_indian_states()
        state = self._portal_state_from_name(states, state_name) if state_name else states.browse()
        if not state:
            state = self._portal_default_state(states)
        if state:
            post['shipping_to_state_id'] = str(state.id)
        chosen = (post.get('indiapost_article_type') or article_type or 'BP').strip().upper()
        if chosen not in ('SP', 'BP'):
            chosen = 'BP'
        post['indiapost_article_type'] = chosen
        return post

    @staticmethod
    def _whatsapp_exc_message(exc):
        if isinstance(exc, (UserError, ValidationError)) and exc.args:
            return str(exc.args[0])
        return _('This order could not be created.')

    @http.route(
        ['/my/orders/whatsapp_preview'],
        type='http', auth='user', methods=['POST'], website=True,
    )
    def portal_my_orders_whatsapp_preview(self, **post):
        """Parse a paste for the bulk preview. Does not create orders."""
        seller = self._portal_seller()
        if not seller:
            return self._portal_json({'error': _('Not a seller.')}, status=403)
        blocks = parse_whatsapp_orders(post.get('message') or '')
        if len(blocks) > WHATSAPP_ORDER_LIMIT:
            return self._portal_json({
                'error': _('Paste at most %s orders at a time.') % WHATSAPP_ORDER_LIMIT,
            })
        return self._portal_json(self._whatsapp_preview_payload(blocks))

    @http.route(
        ['/my/orders/whatsapp_create'],
        type='http', auth='user', methods=['POST'], website=True,
    )
    def portal_my_orders_whatsapp_create(self, **post):
        """Create one draft order per pasted message. No pickup, no wallet debit."""
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        if not self._consume_oneshot_token(
            self._WHATSAPP_CREATE_TOKEN_KEY, post.get('whatsapp_create_token'),
        ):
            request.session['error'] = _(
                "This WhatsApp paste was already submitted. Open your orders "
                "list to continue, or start a new one."
            )
            return request.redirect('/my/orders')

        pickup_date = (post.get('pickup_date') or '').strip()
        if not pickup_date:
            request.session['error'] = _("Pickup date is required.")
            return request.redirect('/my/orders/new')

        shipping_from = request.env['logistics.shipment'].sudo()._shipping_from_vals_for_seller(seller)
        if not shipping_from.get('shipping_from_zip'):
            request.session['error'] = _(
                "Update seller pickup pincode before creating shipments."
            )
            return request.redirect('/my/orders/new')

        blocks = parse_whatsapp_orders(post.get('message') or '')
        if not blocks:
            request.session['error'] = _("Paste a WhatsApp message.")
            return request.redirect('/my/orders/new')
        if len(blocks) > WHATSAPP_ORDER_LIMIT:
            request.session['error'] = _(
                "Paste at most %s orders at a time."
            ) % WHATSAPP_ORDER_LIMIT
            return request.redirect('/my/orders/new')

        article_type = post.get('indiapost_article_type')
        created = []
        failures = []
        for block in blocks:
            if not block['ok']:
                failures.append(block)
                continue
            shipment_post = self._portal_whatsapp_post(
                block['post'], pickup_date, article_type,
            )
            if not (shipment_post.get('sale_point') or '').strip():
                chosen = (post.get('sale_point') or '').strip()
                if chosen:
                    shipment_post['sale_point'] = chosen
            try:
                with request.env.cr.savepoint():
                    order = request.env['logistics.order'].sudo().create({
                        'seller_id': seller.id,
                        'pickup_date': pickup_date,
                    })
                    _shipment, warning = self._portal_create_draft_shipment(
                        seller, shipment_post, order=order,
                        require_known_pincode=True,
                    )
                created.append((order, warning))
            except Exception as exc:
                if not isinstance(exc, (UserError, ValidationError)):
                    _logger.exception(
                        'WhatsApp order paste failed for block %s', block['index'],
                    )
                failures.append({
                    'index': block['index'],
                    'reason': self._whatsapp_exc_message(exc),
                })

        if not created:
            detail = '; '.join(
                _('Block %s: %s') % (item['index'], item['reason'])
                for item in failures[:5]
            )
            request.session['error'] = _(
                "No orders were created."
            ) + ((' ' + detail) if detail else '')
            return request.redirect('/my/orders/new')

        names = ', '.join(order.name for order, _warning in created)
        if len(created) == 1:
            msg = _(
                "Created 1 draft order (%s). Pickup was not requested and "
                "your wallet was not charged."
            ) % names
        else:
            msg = _(
                "Created %s draft orders (%s). Pickup was not requested and "
                "your wallet was not charged."
            ) % (len(created), names)
        warnings = [warning for _order, warning in created if warning]
        if warnings:
            msg += ' ' + ' '.join(warnings)
        if failures:
            msg += ' ' + _(
                "%s message(s) were skipped."
            ) % len(failures)
            msg += ' ' + '; '.join(
                _('Block %s: %s') % (item['index'], item['reason'])
                for item in failures[:5]
            )
        request.session['success'] = msg
        return request.redirect('/my/orders')

    def _portal_whatsapp_add_blocks(self, seller, order, blocks, pickup_date,
                                    article_type, sale_point):
        """Create draft shipments on ``order`` from parsed WhatsApp blocks.

        A bad block is reported and does not remove the shipments that saved.
        """
        created = []
        failures = []
        for block in blocks:
            if not block['ok']:
                failures.append(block)
                continue
            shipment_post = self._portal_whatsapp_post(
                block['post'], pickup_date, article_type,
            )
            if not (shipment_post.get('sale_point') or '').strip():
                chosen = (sale_point or '').strip()
                if chosen:
                    shipment_post['sale_point'] = chosen
            try:
                with request.env.cr.savepoint():
                    shipment, warning = self._portal_create_draft_shipment(
                        seller, shipment_post, order=order,
                        require_known_pincode=True,
                    )
                created.append((shipment, warning))
            except Exception as exc:
                if not isinstance(exc, (UserError, ValidationError)):
                    _logger.exception(
                        'WhatsApp shipment paste failed for block %s',
                        block['index'],
                    )
                failures.append({
                    'index': block['index'],
                    'reason': self._whatsapp_exc_message(exc),
                })
        return created, failures

    def _portal_whatsapp_result_message(self, created, failures, created_text):
        warnings = [warning for _shipment, warning in created if warning]
        msg = created_text
        if warnings:
            msg += ' ' + ' '.join(warnings)
        if failures:
            msg += ' ' + _(
                "%s message(s) were skipped."
            ) % len(failures)
            msg += ' ' + '; '.join(
                _('Block %s: %s') % (item['index'], item['reason'])
                for item in failures[:5]
            )
        return msg

    def _portal_whatsapp_blocks_or_error(self, message, redirect_url):
        blocks = parse_whatsapp_orders(message or '')
        if not blocks:
            request.session['error'] = _("Paste a WhatsApp message.")
            return None, request.redirect(redirect_url)
        if len(blocks) > WHATSAPP_ORDER_LIMIT:
            request.session['error'] = _(
                "Paste at most %s orders at a time."
            ) % WHATSAPP_ORDER_LIMIT
            return None, request.redirect(redirect_url)
        return blocks, None

    @http.route(
        ['/my/orders/whatsapp_create_one'],
        type='http', auth='user', methods=['POST'], website=True,
    )
    def portal_my_orders_whatsapp_create_one(self, **post):
        """Create one draft order whose shipments are the pasted messages.

        Pickup is not requested and the wallet is not charged.
        """
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        if not self._consume_oneshot_token(
            self._WHATSAPP_ONE_ORDER_TOKEN_KEY,
            post.get('whatsapp_one_order_token'),
        ):
            request.session['error'] = _(
                "This WhatsApp paste was already submitted. Open your orders "
                "list to continue, or start a new one."
            )
            return request.redirect('/my/orders')

        pickup_date = (post.get('pickup_date') or '').strip()
        if not pickup_date:
            request.session['error'] = _("Pickup date is required.")
            return request.redirect('/my/orders/manual')

        shipping_from = request.env['logistics.shipment'].sudo()._shipping_from_vals_for_seller(seller)
        if not shipping_from.get('shipping_from_zip'):
            request.session['error'] = _(
                "Update seller pickup pincode before creating shipments."
            )
            return request.redirect('/my/orders/manual')

        blocks, error_response = self._portal_whatsapp_blocks_or_error(
            post.get('message'), '/my/orders/manual',
        )
        if error_response:
            return error_response

        order = request.env['logistics.order'].browse()
        created = []
        failures = []
        try:
            with request.env.cr.savepoint():
                order = request.env['logistics.order'].sudo().create({
                    'seller_id': seller.id,
                    'pickup_date': pickup_date,
                })
                created, failures = self._portal_whatsapp_add_blocks(
                    seller, order, blocks, pickup_date,
                    post.get('indiapost_article_type'),
                    post.get('sale_point'),
                )
                if not created:
                    raise UserError(_("No shipments were created."))
        except Exception as exc:
            if not isinstance(exc, (UserError, ValidationError)):
                _logger.exception('WhatsApp one-order paste failed')
            detail = '; '.join(
                _('Block %s: %s') % (item['index'], item['reason'])
                for item in failures[:5]
            )
            request.session['error'] = _(
                "No shipments were created."
            ) + ((' ' + detail) if detail else '')
            return request.redirect('/my/orders/manual')

        if len(created) == 1:
            created_text = _(
                "Created draft order %s with 1 shipment. Pickup was not "
                "requested and your wallet was not charged."
            ) % order.name
        else:
            created_text = _(
                "Created draft order %s with %s shipments. Pickup was not "
                "requested and your wallet was not charged."
            ) % (order.name, len(created))
        request.session['success'] = self._portal_whatsapp_result_message(
            created, failures, created_text,
        )
        return request.redirect('/my/orders/%s' % order.id)

    @http.route(
        ['/my/orders/<int:order_id>/shipments/whatsapp'],
        type='http', auth='user', methods=['POST'], website=True,
    )
    def portal_my_order_shipments_whatsapp(self, order_id=None, **post):
        """Add pasted WhatsApp messages as shipments on a draft order."""
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        order = self._portal_seller_order(seller, order_id)
        if not order:
            return request.redirect('/my/orders')
        if order.state != 'draft':
            request.session['error'] = _(
                "Shipments can only be added while the order is still a draft."
            )
            return request.redirect('/my/orders/%s' % order.id)
        if not self._consume_oneshot_token(
            self._WHATSAPP_ADD_SHIPMENTS_TOKEN_KEY,
            post.get('whatsapp_add_shipments_token'),
        ):
            request.session['error'] = _(
                "This WhatsApp paste was already submitted. Open the order "
                "to continue, or start a new paste."
            )
            return request.redirect('/my/orders/%s' % order.id)

        blocks, error_response = self._portal_whatsapp_blocks_or_error(
            post.get('message'),
            '/my/orders/%s/shipments/new' % order.id,
        )
        if error_response:
            return error_response

        pickup_date = order.pickup_date and str(order.pickup_date) or ''
        created, failures = self._portal_whatsapp_add_blocks(
            seller, order, blocks, pickup_date,
            post.get('indiapost_article_type'),
            post.get('sale_point'),
        )
        if not created:
            detail = '; '.join(
                _('Block %s: %s') % (item['index'], item['reason'])
                for item in failures[:5]
            )
            request.session['error'] = _(
                "No shipments were added."
            ) + ((' ' + detail) if detail else '')
            return request.redirect('/my/orders/%s/shipments/new' % order.id)

        if len(created) == 1:
            created_text = _(
                "Added 1 shipment to order %s. Pickup was not requested and "
                "your wallet was not charged."
            ) % order.name
        else:
            created_text = _(
                "Added %s shipments to order %s. Pickup was not requested "
                "and your wallet was not charged."
            ) % (len(created), order.name)
        request.session['success'] = self._portal_whatsapp_result_message(
            created, failures, created_text,
        )
        return request.redirect('/my/orders/%s' % order.id)

    def _portal_apply_pickup_request(self, order, redirect_url):
        """Debit the order wallet and request pickup.

        India Post autobook is scheduled after commit by action_request_pickup;
        this HTTP handler must return without waiting on CEPT.
        """
        try:
            # action_request_pickup also rolls its own savepoint back. This
            # one covers that method raising after the portal has already
            # decided to answer with a redirect instead of an error page.
            with request.env.cr.savepoint():
                order.sudo().action_request_pickup()
            request.session['success'] = (
                f"Pickup requested successfully for Order {order.name}. "
                f"{order.total_charges} deducted from wallet."
            )
            ip_shipments = order.shipment_ids.filtered(
                lambda s: s.fulfilment_method == 'indiapost')
            ip_failed = ip_shipments.filtered(
                lambda s: s.indiapost_booking_state == 'error')
            ip_pending = ip_shipments.filtered(
                lambda s: s.indiapost_booking_state != 'booked'
                and s.indiapost_booking_state != 'error')
            if ip_failed:
                details = '\n'.join(
                    '%s: %s' % (
                        shipment.name,
                        shipment.indiapost_booking_error
                        or _('India Post booking failed.'),
                    )
                    for shipment in ip_failed
                )
                request.session['error'] = _(
                    'Pickup was requested and your wallet was charged, but '
                    'India Post could not book the shipment:\n%s'
                ) % details
            elif ip_pending:
                request.session['success'] += (
                    ' India Post booking will finish in the background.'
                )
        except Exception as e:
            request.session['error'] = str(e)
        return request.redirect(redirect_url)

    @http.route(['/my/orders/request_pickup'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_orders_request_pickup(self, **post):
        order_id = int(post.get('order_id', 0))
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        
        order = request.env['logistics.order'].search([
            ('id', '=', order_id),
            ('seller_id', '=', seller.id),
        ], limit=1)

        if not order:
            request.session['error'] = "Order not found."
            return request.redirect('/my/orders')
        if order.state != 'draft':
            request.session['success'] = (
                "Pickup was already requested for Order %s." % order.name
            )
            return request.redirect(f'/my/orders/{order.id}')

        if not self._consume_oneshot_token(
            self._pickup_confirm_token_key(order.id),
            post.get('pickup_confirm_token'),
        ):
            request.session['error'] = (
                "This pickup request was already submitted."
            )
            return request.redirect(f'/my/orders/{order.id}')

        return self._portal_apply_pickup_request(order, f'/my/orders/{order.id}')

    @http.route(['/my/shipments/<int:shipment_id>'], type='http',
                auth="user", website=True)
    def portal_my_shipment_detail(self, shipment_id=None, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].search([
            ('id', '=', shipment_id),
            ('seller_id', '=', seller.id),
        ], limit=1)
        if not shipment:
            return request.redirect('/my/shipments')
        values = {
            'shipment': shipment,
            'page_name': 'shipment',
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render(
            'keralariders_logistics.portal_my_shipment_detail', values)

    @http.route(
        ['/my/shipments/request_pickup',
         '/my/shipments/<int:shipment_id>/pickup'],
        type='http', auth="user", website=True, methods=['GET', 'POST'],
    )
    def portal_my_shipments_request_pickup(self, shipment_id=None, **post):
        """One-shipment Request Pickup from /my/shipments.

        The list posts here. GET is accepted only so an old ``<a href>`` or a
        refresh does not 404: it never books, it sends the seller to confirm
        on the order (draft) or back to the list.
        """
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        sid = shipment_id
        if not sid:
            try:
                sid = int(post.get('shipment_id', 0) or 0)
            except (TypeError, ValueError):
                sid = 0

        shipment = request.env['logistics.shipment'].browse()
        if sid:
            shipment = request.env['logistics.shipment'].search([
                ('id', '=', sid),
                ('seller_id', '=', seller.id),
            ], limit=1)

        if request.httprequest.method != 'POST':
            if shipment and shipment.order_id.state == 'draft':
                return request.redirect('/my/orders/%s' % shipment.order_id.id)
            return request.redirect('/my/shipments')

        if not shipment:
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/shipments')

        order = shipment.order_id
        if shipment.state != 'order_added' or order.state != 'draft':
            request.session['success'] = (
                "Pickup was already requested for %s." % shipment.name
            )
            return request.redirect('/my/shipments')

        return self._portal_apply_pickup_request(order, '/my/shipments')

    def _portal_shipment_cancel_redirect(self, shipment, fallback):
        if shipment.order_id:
            return request.redirect('/my/orders/%s' % shipment.order_id.id)
        return request.redirect(fallback or '/my/shipments')

    @http.route(
        ['/my/shipments/<int:shipment_id>/cancel'],
        type='http', auth='user', website=True, methods=['POST'],
    )
    def portal_my_shipment_cancel(self, shipment_id=None, **post):
        """Seller cancel: draft (Order Added) or India Post pre-scan booking."""
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        redirect = post.get('redirect') or '/my/shipments/%s' % (shipment_id or '')
        shipment = request.env['logistics.shipment'].search([
            ('id', '=', shipment_id),
            ('seller_id', '=', seller.id),
        ], limit=1)
        if not shipment:
            request.session['error'] = _("Shipment not found.")
            return request.redirect('/my/shipments')

        if shipment.state == 'cancelled':
            request.session['success'] = _(
                "Shipment %s is already cancelled."
            ) % shipment.name
            return self._portal_shipment_cancel_redirect(shipment, redirect)

        if shipment.portal_draft_cancel_allowed():
            try:
                had_debit = bool(shipment.wallet_transaction_id)
                shipment.sudo().action_cancel_order_added()
            except (UserError, AccessError) as exc:
                request.session['error'] = (
                    exc.args[0] if exc.args else str(exc)
                )
                return self._portal_shipment_cancel_redirect(
                    shipment, redirect)
            if had_debit:
                request.session['success'] = _(
                    "Shipment %s cancelled. An unexpected shipping charge "
                    "was returned to your wallet."
                ) % shipment.name
            else:
                request.session['success'] = _(
                    "Shipment %s cancelled. Nothing was charged to your "
                    "wallet."
                ) % shipment.name
            return self._portal_shipment_cancel_redirect(
                shipment, '/my/shipments')

        if not shipment.portal_indiapost_cancel_allowed():
            request.session['error'] = _(
                "This booking can no longer be cancelled. India Post may "
                "already have scanned the article, or pickup is past the "
                "cancellable stage."
            )
            return self._portal_shipment_cancel_redirect(shipment, redirect)

        try:
            # Ownership checked above as the portal user; wallet credit, ARN
            # release and custody events need elevated rights.
            shipment._ip_check_cancel_caller()
            shipment.sudo().with_context(
                ip_pre_scan_cancel_trusted=True,
            ).action_indiapost_cancel_pre_scan()
        except (UserError, AccessError) as exc:
            request.session['error'] = exc.args[0] if exc.args else str(exc)
            return self._portal_shipment_cancel_redirect(shipment, redirect)

        request.session['success'] = _(
            "Booking for %s cancelled. The shipping charge has been "
            "returned to your wallet."
        ) % shipment.name
        return self._portal_shipment_cancel_redirect(
            shipment, '/my/shipments')

    @http.route(
        ['/my/shipments/<int:shipment_id>/edit'],
        type='http', auth='user', website=True, methods=['GET', 'POST'],
    )
    def portal_my_shipment_edit(self, shipment_id=None, **post):
        """Edit a draft (Order Added) shipment before Request Pickup."""
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')

        shipment = request.env['logistics.shipment'].search([
            ('id', '=', shipment_id),
            ('seller_id', '=', seller.id),
        ], limit=1)
        if not shipment:
            request.session['error'] = _("Shipment not found.")
            return request.redirect('/my/shipments')

        back = (
            '/my/orders/%s' % shipment.order_id.id
            if shipment.order_id else '/my/shipments'
        )

        if not shipment.portal_draft_edit_allowed():
            request.session['error'] = _(
                "Shipment %s can only be edited while status is Order Added."
            ) % shipment.name
            return request.redirect(back)

        if request.httprequest.method == 'POST':
            try:
                warning = self._portal_update_draft_shipment(
                    shipment, seller, post,
                )
                message = _("Shipment '%s' updated.") % shipment.name
                request.session['success'] = (
                    f"{message} {warning}".strip()
                )
                return request.redirect(back)
            except (UserError, ValidationError) as exc:
                request.session['error'] = (
                    exc.args[0] if exc.args else str(exc)
                )
                return request.redirect(
                    '/my/shipments/%s/edit' % shipment.id
                )
            except Exception as exc:
                request.session['error'] = str(exc)
                return request.redirect(
                    '/my/shipments/%s/edit' % shipment.id
                )

        values = self._portal_shipment_form_values(
            seller,
            page_name='shipment_edit',
            shipment=shipment,
            hide_indiapost_pickup_date=bool(
                shipment.order_id and shipment.is_indiapost
            ),
        )
        return request.render(
            'keralariders_logistics.portal_my_shipment_edit', values,
        )

    def _portal_update_draft_shipment(self, shipment, seller, post):
        """Rewrite draft shipment fields and re-quote delivery charge."""
        if shipment.state != 'order_added':
            raise UserError(_(
                "Shipment %s can only be edited while status is Order Added."
            ) % shipment.name)
        vals = self._portal_draft_shipment_vals(
            seller, post, order=shipment.order_id or None,
            require_known_pincode=True,
        )
        # Keep identity / lifecycle; never let the form retarget seller or state.
        for key in ('seller_id', 'state', 'order_id', 'billing_same_as_shipping'):
            vals.pop(key, None)
        # Savepoint so an invalid India Post PIN (raised from re-quote) does
        # not leave a bad destination on the draft.
        with request.env.cr.savepoint():
            shipment.sudo().write(vals)
            if shipment.order_payment_type == 'cod':
                shipment.sudo().cod_amount = shipment.total_order_value
            else:
                shipment.sudo().cod_amount = 0.0
            warning = self._shipment_quote_after_create(shipment)
        return warning

    @http.route(['/my/shipments/<int:shipment_id>/print'], type='http',
                auth="user", website=True)
    def portal_my_shipment_print(self, shipment_id=None, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].search([
            ('id', '=', shipment_id),
            ('seller_id', '=', seller.id),
        ], limit=1)
        if not shipment:
            return request.redirect('/my/shipments')
        print_state = shipment.portal_awb_print_state()
        if print_state != 'ready':
            return self._portal_print_awb_denied('/my/shipments', print_state)
        return self._portal_awb_pdf_redirect([shipment.id], kw.get('paper'))

    @http.route(['/my/shipments/<int:shipment_id>/indiapost_label'], type='http',
                auth="user", website=True)
    def portal_my_shipment_indiapost_label(self, shipment_id=None, **kw):
        """Sellers cannot download India Post address labels from the portal.

        Staff print the CEPT sticker from the backend shipment form. The
        route is kept so an old bookmark cannot become a secret download.
        """
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        return self._portal_print_indiapost_label_denied('/my/shipments')

    @http.route(['/my/shipments/request_return'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_shipments_request_return(self, **post):
        shipment_id = int(post.get('shipment_id', 0))
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].search([('partner_id', '=', partner.id)], limit=1)
        
        shipment = request.env['logistics.shipment'].search([
            ('id', '=', shipment_id),
            ('seller_id', '=', seller.id),
        ], limit=1)

        if not shipment:
            request.session['error'] = "Shipment not found or not eligible for return."
            return request.redirect('/my/shipments')
        if shipment.is_indiapost:
            request.session['error'] = _(
                "Returns are not available for India Post shipments."
            )
            return request.redirect('/my/shipments')
        if shipment.state == 'delivery_failed':
            request.session['error'] = _(
                "A delivery failure is not a return. The hub marks Return to "
                "seller when the parcel will not be delivered."
            )
            return request.redirect('/my/shipments')
        if shipment.state != 'delivered' or shipment.is_return_journey:
            request.session['error'] = "Shipment not found or not eligible for return."
            return request.redirect('/my/shipments')

        try:
            # Free reverse journey: customer pickup → hubs → seller.
            # Money for a KeralaXpress COD return moves when that return
            # reaches the seller, not when it is requested.
            shipment.sudo().action_request_return()
            request.session['success'] = (
                f"Free return requested for {shipment.name}."
            )
        except UserError as e:
            request.session['error'] = str(e)
        except Exception as e:
            request.session['error'] = str(e)
            
        return request.redirect('/my/shipments')

    # -------------------------------------------------------------------------
    # Rate calculator
    #
    # This route is auth="public", so an anonymous visitor reaches it with no
    # seller context. Anonymous visitors get India Post rates, which is what
    # KeralaXpress sells today; a logged-in seller gets whatever their own
    # fulfilment method is, so sellers still on the hub network keep seeing the
    # weight slab price.
    # -------------------------------------------------------------------------
    _CALCULATOR_MAX_QUOTES = 25
    _CALCULATOR_WINDOW_SECONDS = 300

    @staticmethod
    def _format_calculator_weight(weight):
        """Human-readable weight for the result card, e.g. '1.5 kg'."""
        try:
            value = float(weight)
        except (TypeError, ValueError):
            return False
        formatted = f"{value:.3f}".rstrip('0').rstrip('.')
        return f"{formatted} kg"

    @staticmethod
    def _calculator_seller():
        """The logged-in visitor's seller record, if any."""
        if request.env.user._is_public():
            return request.env['logistics.seller'].sudo().browse()
        # user_id on logistics.seller is computed and not stored, so search by
        # partner_id.
        return request.env['logistics.seller'].sudo().search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1
        )

    def _calculator_method(self, seller):
        """Which pricing model applies to this visitor.

        Falls back to the slab table whenever the India Post integration is
        switched off, so the calculator is never dead.
        """
        Client = request.env['logistics.indiapost.client'].sudo()
        if not Client._ip_is_configured():
            return 'own_network'
        if seller:
            return seller._ip_fulfilment_method()
        return 'indiapost'

    def _calculator_throttled(self):
        """Crude per-session cap so the public page cannot be used as a proxy.

        The quote cache absorbs repeated identical requests; this covers the
        case of someone walking a range of weights and pincodes.
        """
        now = time.time()
        stamps = [
            stamp for stamp in (request.session.get('ip_calc_stamps') or [])
            if now - stamp < self._CALCULATOR_WINDOW_SECONDS
        ]
        throttled = len(stamps) >= self._CALCULATOR_MAX_QUOTES
        if not throttled:
            stamps.append(now)
        request.session['ip_calc_stamps'] = stamps
        return throttled

    @staticmethod
    def _ip_article_type_from_post(post, prefix=''):
        """Only Speed Post (SP) and Business Parcel (BP) are bookable products."""
        selection = dict(
            request.env['logistics.shipment']
            ._fields['indiapost_article_type'].selection
        )
        raw = (post.get(prefix + 'indiapost_article_type') or 'SP').strip().upper()
        return raw if raw in selection else 'SP'

    def _calculator_values(self, form=None, quote=None, error=None):
        seller = self._calculator_seller()
        method = self._calculator_method(seller)
        form = dict(form or {})
        if method == 'indiapost' and seller and not form.get('origin_pincode'):
            form['origin_pincode'] = (seller.zip or '').strip()
        if method == 'indiapost' and not form.get('indiapost_article_type'):
            form['indiapost_article_type'] = 'BP'
        article_field = request.env['logistics.shipment']._fields[
            'indiapost_article_type']
        return {
            'page_name': 'calculator',
            'districts': request.env['logistics.district'].sudo().search([]),
            'method': method,
            'is_indiapost': method == 'indiapost',
            'seller': seller,
            'form': form,
            'quote': quote,
            'error': error,
            'indiapost_article_types': [
                {'code': code, 'label': label}
                for code, label in article_field.selection
            ],
            'pickup_slots': [
                {'code': code, 'label': label}
                for code, label in request.env['logistics.shipment']
                ._fields['indiapost_pickup_slot'].selection
            ],
        }

    @http.route(['/my/calculator'], type='http', auth="public", website=True)
    def portal_my_calculator(self, **kw):
        return request.render(
            "keralariders_logistics.portal_my_calculator",
            self._calculator_values(form=kw),
        )

    @http.route(['/my/calculator/calculate'], type='http', auth="public",
                website=True, methods=['POST'])
    def portal_my_calculator_calculate(self, **post):
        seller = self._calculator_seller()
        method = self._calculator_method(seller)
        if method == 'indiapost':
            quote, error = self._calculator_quote_indiapost(post, seller)
        else:
            quote, error = self._calculator_quote_slabs(post, seller)
        return request.render(
            "keralariders_logistics.portal_my_calculator",
            self._calculator_values(form=post, quote=quote, error=error),
        )

    def _calculator_quote_indiapost(self, post, seller):
        """Live India Post rate for the submitted package and product."""
        if self._calculator_throttled():
            return None, _(
                'Too many rate lookups from this session. Please wait a few '
                'minutes and try again.'
            )
        try:
            weight = float(post.get('weight') or 0)
            length = float(post.get('length_cm') or 0)
            breadth = float(post.get('breadth_cm') or 0)
            height = float(post.get('height_cm') or 0)
            insurance = float(post.get('insurance_value') or 0)
        except (TypeError, ValueError):
            return None, _(
                'Please enter the weight and all three dimensions as numbers.'
            )
        if weight <= 0:
            return None, _('Enter a weight greater than zero.')
        if not (length > 0 and breadth > 0 and height > 0):
            return None, _(
                'India Post prices on size as well as weight, so length, '
                'breadth and height are all required.'
            )

        quote = request.env['logistics.indiapost.tariff'].sudo().quote_safe(
            post.get('origin_pincode') or (seller.zip if seller else ''),
            post.get('dest_pincode'),
            article_type=self._ip_article_type_from_post(post),
            weight_kg=weight,
            length_cm=length,
            breadth_cm=breadth,
            height_cm=height,
            insurance_value=insurance,
            pod=bool(post.get('vas_pod')),
            reg=bool(post.get('vas_reg')),
            ack=bool(post.get('vas_ack')),
            otp=bool(post.get('vas_otp')),
        )
        if not quote.get('ok'):
            return None, quote.get('error')
        # The tariff is the product that will be booked. The badge keeps the
        # service the seller selected, which is also what the label prints.
        selected = self._ip_article_type_from_post(post)
        labels = dict(
            request.env['logistics.shipment']
            ._fields['indiapost_article_type'].selection
        )
        shown = labels.get(selected) or quote.get('article_type_label')
        quote = dict(quote)
        quote['article_type_label'] = shown
        quote['product_code'] = shown
        return quote, None

    def _calculator_quote_slabs(self, post, seller):
        """The original KeralaXpress weight slab price, by district pair."""
        try:
            weight = float(post.get('weight') or 0)
            origin_district_id = int(post.get('origin_district_id'))
            dest_district_id = int(post.get('dest_district_id'))
        except (TypeError, ValueError):
            return None, _(
                'Please enter a valid weight and select both districts.'
            )
        if weight <= 0:
            return None, _('Enter a weight greater than zero.')

        District = request.env['logistics.district'].sudo()
        origin = District.browse(origin_district_id)
        dest = District.browse(dest_district_id)
        if not (origin.exists() and dest.exists()):
            return None, _('Please select both districts.')

        same_district = origin_district_id == dest_district_id
        package_id = seller.delivery_package_id.id \
            if seller and seller.delivery_package_id else None
        try:
            charge = request.env['logistics.delivery.charges'].sudo() \
                .calculate_delivery_charge(weight, same_district,
                                           package_id=package_id)
        except UserError as error:
            return None, str(error)
        except Exception:  # pragma: no cover - defensive for a public route
            return None, _(
                'Unable to calculate the delivery charge. Please try again.'
            )
        return {
            'ok': True,
            'method': 'own_network',
            'origin_name': origin.name,
            'dest_name': dest.name,
            'same_district': same_district,
            'weight_display': self._format_calculator_weight(weight),
            'total_payable': charge,
        }, None

    @http.route(['/my/deliveries', '/my/deliveries/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_deliveries(self, page=1, date_begin=None, date_end=None, sortby=None, **kw):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        if not delivery_executive:
            return request.redirect('/my')
            
        Shipment = request.env['logistics.shipment'].sudo()
        task = kw.get('task') or 'pickup'
        if task not in ('pickup', 'delivery'):
            task = 'pickup'
        if task == 'delivery':
            domain = delivery_executive._delivery_tasks_domain()
        else:
            domain = delivery_executive._pickup_tasks_domain()
            
        searchbar_sortings = {
            'date': {'label': _('Newest'), 'order': 'create_date desc, id desc'},
            'name': {'label': _('Reference'), 'order': 'name'},
        }
        if not sortby:
            sortby = 'date'
        order = searchbar_sortings[sortby]['order']

        shipment_count = Shipment.search_count(domain)
        pager = portal_pager(
            url="/my/deliveries",
            url_args={
                'date_begin': date_begin, 'date_end': date_end,
                'sortby': sortby, 'task': task,
            },
            total=shipment_count,
            page=page,
            step=self._items_per_page
        )
        
        shipments = Shipment.search(domain, order=order, limit=self._items_per_page, offset=pager['offset'])
        
        values = {
            'shipments': shipments,
            'page_name': 'deliveries',
            'pager': pager,
            'default_url': '/my/deliveries',
            'searchbar_sortings': searchbar_sortings,
            'sortby': sortby,
            'task': task,
            'delivery_executive': delivery_executive,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_deliveries", values)

    def _pickup_scan_batch(self):
        raw = request.session.get('kx_pickup_batch') or []
        ids = []
        for item in raw:
            try:
                ids.append(int(item))
            except (TypeError, ValueError):
                continue
        return ids

    def _set_pickup_scan_batch(self, ids):
        request.session['kx_pickup_batch'] = [int(item) for item in ids]

    @http.route(
        ['/my/delivery/pickup-scan'],
        type='http', auth="user", website=True, methods=['GET', 'POST'],
    )
    def portal_my_pickup_scan(self, **post):
        """List scanned own-network AWBs, and pick them up only after a count confirm.

        Adding an AWB checks it and shows it. ``action_mark_picked`` runs
        only from the confirm step, because that is what moves COD and the
        delivery-charge refund.
        """
        executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)
        if not executive:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        batch_ids = self._pickup_scan_batch()
        action = (post.get('action') or '').strip()
        if request.httprequest.method == 'POST' and action == 'clear':
            self._set_pickup_scan_batch([])
            return request.redirect('/my/delivery/pickup-scan')
        if request.httprequest.method == 'POST' and action == 'remove':
            try:
                drop_id = int(post.get('shipment_id') or 0)
            except (TypeError, ValueError):
                drop_id = 0
            self._set_pickup_scan_batch([
                sid for sid in batch_ids if sid != drop_id
            ])
            return request.redirect('/my/delivery/pickup-scan')
        if request.httprequest.method == 'POST' and action == 'add':
            code = (post.get('awb') or '').strip()
            shipment = Shipment.search([('name', '=', code)], limit=1) if code else Shipment.browse()
            if not shipment:
                request.session['error'] = _("No shipment found for '%s'.") % (code or '')
            else:
                reason = shipment._kx_validate_pickup_scan(executive)
                if reason:
                    request.session['error'] = reason
                elif shipment.id in batch_ids:
                    request.session['success'] = _("%s is already on this sheet.") % shipment.name
                else:
                    batch_ids.append(shipment.id)
                    self._set_pickup_scan_batch(batch_ids)
                    request.session['success'] = _("%s added. Nothing is picked up yet.") % shipment.name
            return request.redirect('/my/delivery/pickup-scan')
        if request.httprequest.method == 'POST' and action == 'confirm':
            posted = self._posted_scan_codes(post)
            if posted:
                problems = []
                ready = Shipment.browse()
                seen = set()
                for code in posted:
                    shipment = self._shipment_for_scan(code)
                    if not shipment:
                        problems.append(_("No shipment found for '%s'.") % code)
                        continue
                    if shipment.id in seen:
                        continue
                    seen.add(shipment.id)
                    reason = shipment._kx_validate_pickup_scan(executive)
                    if reason:
                        problems.append(reason)
                    else:
                        ready |= shipment
                request.session['kx_pickup_codes'] = posted
            else:
                shipments = Shipment.browse(batch_ids).exists()
                problems = []
                ready = Shipment.browse()
                for shipment in shipments:
                    reason = shipment._kx_validate_pickup_scan(executive)
                    if reason:
                        problems.append(reason)
                    else:
                        ready |= shipment
                posted = ready.mapped('name')
            try:
                expected = int(post.get('expected_count') or 0)
            except (TypeError, ValueError):
                expected = -1
            if problems:
                request.session['error'] = " ".join(problems)
            elif not ready:
                request.session['error'] = _("Scan at least one AWB before confirming.")
            elif expected != len(posted):
                request.session['error'] = _(
                    "The sheet has %(count)s scans, not %(expected)s. Check the list and confirm again."
                ) % {'count': len(posted), 'expected': expected}
            else:
                note = (post.get('remark') or '').strip() or False
                try:
                    with request.env.cr.savepoint():
                        ready.action_mark_picked(
                            actor_de=executive, note=note,
                        )
                except UserError as error:
                    request.session['error'] = str(error)
                else:
                    self._set_pickup_scan_batch([])
                    request.session['kx_pickup_codes'] = []
                    request.session['success'] = _(
                        "Picked up %s shipments."
                    ) % len(ready)
            return request.redirect('/my/delivery/pickup-scan')
        shipments = Shipment.browse(batch_ids).exists()
        # Keep the sheet in the order they were scanned.
        ordered = Shipment.browse([sid for sid in batch_ids if sid in shipments.ids])
        scan_codes = list(request.session.get('kx_pickup_codes') or [])
        if not scan_codes:
            scan_codes = [shipment.name for shipment in ordered]
        values = {
            'page_name': 'deliveries',
            'delivery_executive': executive,
            'shipments': ordered,
            'scan_codes': scan_codes,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_pickup_scan", values)

    def _de_take_custody(self, shipment, executive, code):
        """Move one scanned parcel into this rider's custody.

        Pending hub assignments are accepted. An assigned pickup is marked
        picked. An unassigned hub parcel the rider is allowed to claim is
        claimed. A parcel already in their hands is left as it is.
        """
        if (
            shipment.custodian_type == 'de'
            and shipment.custodian_de_id == executive
        ):
            return 'already'
        shipment._sync_active_leg()
        if shipment.is_pending_de_acceptance(executive):
            shipment.action_de_accept_assignment(
                executive, scanned_code=code or shipment.name)
            return 'accepted'
        if shipment._kx_validate_pickup_scan(executive) is False:
            shipment.action_mark_picked(
                actor_de=executive, scanned_code=code or shipment.name)
            return 'picked'
        if shipment.can_de_self_assign(executive):
            shipment.action_de_self_assign(
                executive, scanned_code=code or shipment.name)
            return 'claimed'
        if shipment.custodian_type == 'hub' and shipment.state in (
            'at_source_hub', 'at_destination_hub', 'picked', 'in_transit',
            'delivery_failed',
        ):
            raise UserError(_(
                "You cannot take custody of %(awb)s while it is waiting at "
                "the hub (status: %(state)s)."
            ) % {'awb': shipment.name or code, 'state': shipment.state or ''})
        reason = shipment._kx_validate_pickup_scan(executive)
        raise UserError(reason or _(
            "You cannot take custody of %s."
        ) % (shipment.name or code))

    @http.route(
        ['/my/delivery/custody-scan'],
        type='http', auth="user", website=True, methods=['GET', 'POST'],
    )
    def portal_my_custody_scan(self, **post):
        """Scan several AWBs, then take custody of all of them in one confirm."""
        executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1)
        if not executive:
            return request.redirect('/my')
        if request.httprequest.method == 'POST':
            codes = self._posted_scan_codes(post)
            done = []
            failed = []
            retry = []
            for code in codes:
                shipment = self._shipment_for_scan(code)
                if not shipment:
                    failed.append(_("No shipment found for '%s'.") % code)
                    retry.append(code)
                    continue
                try:
                    with request.env.cr.savepoint():
                        outcome = self._de_take_custody(shipment, executive, code)
                except UserError as error:
                    failed.append("%s: %s" % (code, error))
                    retry.append(code)
                else:
                    if outcome == 'already':
                        done.append(_("%s was already in your custody.") % shipment.name)
                    else:
                        done.append(shipment.name)
            request.session['kx_custody_codes'] = retry
            if done:
                request.session['success'] = _(
                    "Custody updated for %s."
                ) % ', '.join(done)
            if failed:
                request.session['error'] = ' '.join(failed)
            elif not done:
                request.session['error'] = _("Scan at least one AWB.")
            return request.redirect('/my/delivery/custody-scan')
        values = {
            'page_name': 'deliveries',
            'delivery_executive': executive,
            'scan_codes': request.session.get('kx_custody_codes') or [],
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_custody_scan", values)

    @http.route(['/my/delivery/<int:shipment_id>'], type='http', auth="user", website=True)
    def portal_my_delivery_detail(self, shipment_id=None, **kw):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        if not delivery_executive:
            return request.redirect('/my')
            
        shipment = request.env['logistics.shipment'].sudo().search([('id', '=', shipment_id)], limit=1)
        if not shipment:
            return request.redirect('/my/deliveries')

        shipment._sync_active_leg()

        # Prefer claim page when DE can self-assign an *unassigned* hub package.
        # Soft-assigned pending accept stays on detail with Accept / Reject.
        if (
            shipment.can_de_self_assign(delivery_executive)
            and not kw.get('view')
            and not shipment.is_pending_de_acceptance(delivery_executive)
        ):
            return request.redirect(f'/my/delivery/{shipment.id}/claim')

        shipment._sync_active_leg()
        active_leg = shipment.active_leg_id
        hubs = shipment.get_portal_drop_hub_ids()
        preferred_drop_hub = shipment.get_preferred_portal_drop_hub()
        pending_accept = shipment.is_pending_de_acceptance(delivery_executive)
        pickup_drop_blocked = shipment.is_pickup_drop_blocked()

        tracking_events = shipment.get_tracking_timeline(newest_first=False)

        values = {
            'shipment': shipment,
            'page_name': 'deliveries',
            'hubs': hubs,
            'delivery_executive': delivery_executive,
            'can_self_assign': shipment.can_de_self_assign(delivery_executive),
            'pending_accept': pending_accept,
            'pickup_drop_blocked': pickup_drop_blocked,
            'active_leg': active_leg,
            'active_leg_label': shipment.get_active_leg_label(),
            'preferred_drop_hub': preferred_drop_hub,
            'can_skip_hub': shipment.can_skip_hub_local_delivery(delivery_executive),
            'is_hub_transfer': bool(active_leg and active_leg.operation_type == 'hub_transfer'),
            'show_pickup_address': shipment.is_pickup_address_context(delivery_executive),
            'tracking_events': tracking_events,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_delivery_detail", values)

    @http.route(['/my/delivery/<int:shipment_id>/claim'], type='http', auth="user", website=True, methods=['GET', 'POST'])
    def portal_my_delivery_claim(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')

        if request.httprequest.method == 'POST':
            try:
                shipment.action_de_self_assign(
                    de=delivery_executive,
                    scanned_code=post.get('scanned_code') or shipment.name,
                    note=post.get('note'),
                )
                request.session['success'] = f"Claimed {shipment.name}. Package is now in your custody."
                return request.redirect(f'/my/delivery/{shipment.id}')
            except UserError as e:
                request.session['error'] = str(e)
                return request.redirect(f'/my/delivery/{shipment.id}/claim')

        if not shipment.can_de_self_assign(delivery_executive):
            request.session['error'] = "You are not eligible to claim this shipment."
            return request.redirect(f'/my/delivery/{shipment.id}?view=1')

        shipment._sync_active_leg()
        leg = shipment._get_claimable_leg(delivery_executive)
        values = {
            'shipment': shipment,
            'leg': leg,
            'page_name': 'deliveries',
            'delivery_executive': delivery_executive,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_delivery_claim", values)

    @http.route(
        ['/my/delivery/<int:shipment_id>/accept_assignment'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_delivery_accept_assignment(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        try:
            shipment.action_de_accept_assignment(
                de=delivery_executive,
                scanned_code=post.get('scanned_code') or shipment.name,
                note=post.get('note'),
            )
            request.session['success'] = (
                f"Accepted {shipment.name}. Package is now in your custody."
            )
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(
        ['/my/delivery/<int:shipment_id>/reject_assignment'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_delivery_reject_assignment(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        try:
            shipment.action_de_reject_assignment(
                de=delivery_executive,
                note=post.get('note'),
            )
            request.session['success'] = (
                f"Rejected assignment for {shipment.name}. Hub keeps custody."
            )
            return request.redirect('/my/deliveries')
        except UserError as e:
            request.session['error'] = str(e)
            return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(['/my/delivery/<int:shipment_id>/mark_picked'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_delivery_mark_picked(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        try:
            shipment.action_mark_picked(
                actor_de=delivery_executive,
                scanned_code=post.get('scanned_code') or shipment.name,
            )
            request.session['success'] = f"Shipment {shipment.name} marked as picked."
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(['/my/delivery/<int:shipment_id>/drop_at_hub'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_delivery_drop_at_hub(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        shipment._sync_active_leg()
        hub_id = int(post.get('hub_id') or 0)
        allowed = shipment.get_portal_drop_hub_ids()
        if hub_id:
            hub = allowed.filtered(lambda h: h.id == hub_id)[:1]
            if not hub:
                request.session['error'] = (
                    "Selected hub is not valid for this shipment. "
                    "Choose pickup hub, destination hub"
                    + (", or Thrissur main hub" if shipment._is_north_south_cross_zone() else "")
                    + "."
                )
                return request.redirect(f'/my/delivery/{shipment.id}')
        else:
            hub = shipment.get_preferred_portal_drop_hub()
        try:
            shipment.action_drop_at_hub(
                hub=hub,
                actor_de=delivery_executive,
                scanned_code=post.get('scanned_code') or shipment.name,
                note=post.get('note'),
            )
            request.session['success'] = f"Shipment {shipment.name} marked dropped at {hub.name}. Awaiting hub receive."
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(['/my/delivery/<int:shipment_id>/skip_hub'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_delivery_skip_hub(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        try:
            shipment.action_skip_hub_local_delivery(
                actor_de=delivery_executive,
                scanned_code=post.get('scanned_code') or shipment.name,
                note=post.get('note'),
            )
            request.session['success'] = (
                f"Shipment {shipment.name} is now out for local delivery (hub skipped)."
            )
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(['/my/cod_deposit'], type='http', auth="user", website=True, methods=['GET', 'POST'])
    def portal_my_cod_deposit(self, **post):
        """DE deposits COD cash holdings at a hub (DE cash → Hub cash)."""
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        Transfer = request.env['logistics.account.transfer'].sudo()
        cash_account = delivery_executive.default_cash_account_id
        undeposited = Transfer.browse()
        if cash_account:
            undeposited = Transfer.search([
                ('transfer_type', '=', 'cod_payment'),
                ('to_account_id', '=', cash_account.id),
                ('hub_deposit_transfer_id', '=', False),
            ], order='transfer_date desc, id desc')

        hubs = request.env['logistics.hub'].sudo().search([('active', '=', True), ('hub_type', '=', 'district')])

        if request.httprequest.method == 'POST':
            try:
                hub_id = int(post.get('hub_id') or 0)
                hub = request.env['logistics.hub'].sudo().browse(hub_id)
                if not hub.exists():
                    raise UserError("Please select a valid hub.")
                selected_ids = request.httprequest.form.getlist('payment_ids')
                payments = Transfer.browse([int(i) for i in selected_ids if i]).exists()
                if not payments:
                    payments = undeposited
                transfer = Transfer.action_create_hub_deposit(
                    de=delivery_executive,
                    hub=hub,
                    payment_transfers=payments,
                    note=post.get('note'),
                )
                request.session['success'] = (
                    f"Deposited {transfer.amount:.2f} at {hub.name} ({transfer.name})."
                )
                return request.redirect('/my/cod_deposit')
            except (UserError, ValueError) as e:
                request.session['error'] = str(e)
                return request.redirect('/my/cod_deposit')

        values = {
            'page_name': 'cod_deposit',
            'delivery_executive': delivery_executive,
            'cash_account': cash_account,
            'undeposited': undeposited,
            'undeposited_total': sum(undeposited.mapped('amount')),
            'hubs': hubs,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_cod_deposit", values)

    @http.route(['/my/delivery/<int:shipment_id>/mark_delivered'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_delivery_mark_delivered(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search([('user_id', '=', request.env.user.id)], limit=1)
        if not delivery_executive:
            return request.redirect('/my')
            
        shipment = request.env['logistics.shipment'].sudo().search([('id', '=', shipment_id)], limit=1)
        if not shipment:
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
            
        if shipment.state in ('delivered', 'returned'):
            request.session['error'] = "Shipment is already completed."
            return request.redirect(f'/my/delivery/{shipment.id}')

        try:
            is_return = shipment.is_return_journey
            payment_method = None
            # COD collection only on outbound delivery — returns are free, no COD re-collect
            if not is_return and shipment.order_payment_type == 'cod':
                payment_method = post.get('cod_payment_method')
                if payment_method not in ['cash', 'upi']:
                    request.session['error'] = "Please select a valid COD payment method."
                    return request.redirect(f'/my/delivery/{shipment.id}')
                shipment.sudo().write({'cod_payment_method': payment_method})

            delivery_remarks = post.get('delivery_remarks') or ''
            shipment.action_mark_delivered(
                actor_de=delivery_executive,
                delivery_remarks=delivery_remarks,
            )
            if not is_return and shipment.order_payment_type == 'cod':
                shipment.sudo().action_create_payment_cod_from_portal(payment_method=payment_method)

            if is_return:
                request.session['success'] = (
                    f"Shipment {shipment.name} returned to seller successfully (free — no wallet charge)."
                )
            else:
                request.session['success'] = f"Shipment {shipment.name} marked as delivered successfully!"
            return request.redirect('/my/deliveries')
        except Exception as e:
            request.session['error'] = str(e)
            return request.redirect(f'/my/delivery/{shipment.id}')

    @http.route(
        ['/my/delivery/<int:shipment_id>/mark_delivery_failed'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_delivery_mark_delivery_failed(self, shipment_id=None, **post):
        delivery_executive = request.env['logistics.delivery.executive'].sudo().search(
            [('user_id', '=', request.env.user.id)], limit=1
        )
        if not delivery_executive:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().search(
            [('id', '=', shipment_id)], limit=1
        )
        if not shipment:
            request.session['error'] = "Shipment not found."
            return request.redirect('/my/deliveries')
        try:
            shipment.action_mark_delivery_failed(
                actor_de=delivery_executive,
                delivery_remarks=post.get('delivery_remarks') or '',
            )
            request.session['success'] = (
                f"Shipment {shipment.name} marked Delivery Failed (customer did not accept). "
                f"Return the package to the hub for Receive AWB."
            )
            return request.redirect(f'/my/delivery/{shipment.id}')
        except UserError as e:
            request.session['error'] = str(e)
            return request.redirect(f'/my/delivery/{shipment.id}')
        except Exception as e:
            request.session['error'] = str(e)
            return request.redirect(f'/my/delivery/{shipment.id}')

    # -------------------------------------------------------------------------
    # Hub Manager Portal
    # -------------------------------------------------------------------------
    def _get_managed_hubs(self):
        return request.env['logistics.hub'].sudo().search([
            ('manager_ids', 'in', request.env.user.ids),
            ('active', '=', True),
        ])

    def _hub_manager_sees_all_shipments(self, hubs):
        """Main hub (Thrissur) managers see every shipment system-wide."""
        return bool(hubs.filtered(lambda h: h.hub_type == 'main'))

    def _hub_all_shipments_domain(self, hubs):
        """Read-only list domain: related hubs, or unrestricted for main managers.

        Normal managers: source, destination, or current hub is managed
        (covers outbound and return journeys involving those hubs).
        Main hub managers: no hub filter.
        """
        if self._hub_manager_sees_all_shipments(hubs):
            return []
        return [
            '|', '|',
            ('source_hub_id', 'in', hubs.ids),
            ('destination_hub_id', 'in', hubs.ids),
            ('current_hub_id', 'in', hubs.ids),
        ]

    def _hub_pending_pickup_domain(self, hubs):
        """Shipments awaiting pickup for these hubs, including returns."""
        return hubs._kx_awaiting_pickup_domain()

    def _normalize_scan_code(self, raw):
        """AWB text from a wedge scanner or a tracking URL / QR payload."""
        code = (raw or '').strip()
        if not code:
            return ''
        if 'id=' in code:
            part = code.split('id=', 1)[1]
            part = part.split('&', 1)[0].split('#', 1)[0].strip()
            return part or code
        if '/' in code:
            tail = code.rstrip('/').rsplit('/', 1)[-1].strip()
            if tail and tail not in ('track', 'delivery', 'my'):
                return tail
        return code

    def _posted_scan_codes(self, post):
        codes = []
        for raw in request.httprequest.form.getlist('awbs'):
            code = self._normalize_scan_code(raw)
            if code and code not in codes:
                codes.append(code)
        single = self._normalize_scan_code(post.get('awb'))
        if single and single not in codes:
            codes.append(single)
        return codes

    def _shipment_for_scan(self, code):
        Shipment = request.env['logistics.shipment'].sudo()
        if not code:
            return Shipment.browse()
        return Shipment.search([('name', '=', code)], limit=1)

    @http.route(['/my/hub', '/my/hub/'], type='http', auth="user", website=True)
    def portal_my_hub_home(self, **kw):
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        inventory_count = Shipment.search_count([
            ('custodian_type', '=', 'hub'),
            ('current_hub_id', 'in', hubs.ids),
        ])
        # DE custody at managed hubs, plus picked packages headed to source hub
        # (no DE "drop" required — hub manager Receive AWB takes custody).
        awaiting_receive = Shipment.search_count([
            '|',
            '&',
            ('current_hub_id', 'in', hubs.ids),
            ('custodian_type', '=', 'de'),
            ('state', 'in', ('picked', 'return_picked', 'in_transit', 'delivery_failed')),
            '&',
            ('source_hub_id', 'in', hubs.ids),
            ('custodian_type', '=', 'de'),
            ('current_hub_id', '=', False),
            ('state', 'in', ('picked', 'return_picked')),
        ])
        pending_pickup_domain = self._hub_pending_pickup_domain(hubs)
        pending_pickups = Shipment.search_count(pending_pickup_domain)
        unassigned_pickups = Shipment.search_count(
            pending_pickup_domain + [('pickup_executive_id', '=', False)]
        )
        related_domain = self._hub_all_shipments_domain(hubs)
        active_related = Shipment.search_count(related_domain + [
            ('state', 'not in', ('delivered', 'cancelled', 'returned')),
        ])
        values = {
            'page_name': 'hub',
            'hubs': hubs,
            'inventory_count': inventory_count,
            'awaiting_receive': awaiting_receive,
            'pending_pickups': pending_pickups,
            'unassigned_pickups': unassigned_pickups,
            'active_related_shipments': active_related,
            'sees_all_shipments': self._hub_manager_sees_all_shipments(hubs),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_home", values)

    @http.route(['/my/hub/riders'], type='http', auth="user", website=True)
    def portal_my_hub_riders(self, **kw):
        """Own-network riders for this hub: open custody and COD cash held."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        values = {
            'page_name': 'hub_riders',
            'hubs': hubs,
            'rider_rows': hubs._kx_network_rider_rows(),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_riders", values)

    @http.route(['/my/hub/cod', '/my/hub/cod/'], type='http', auth="user", website=True, methods=['GET', 'POST'])
    def portal_my_hub_cod(self, **post):
        """Hub manager: review DE deposits and bank cash to company."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Transfer = request.env['logistics.account.transfer'].sudo()

        if request.httprequest.method == 'POST':
            try:
                hub_id = int(post.get('hub_id') or 0)
                hub = hubs.filtered(lambda h: h.id == hub_id)[:1]
                if not hub:
                    raise UserError("Please select one of your managed hubs.")
                selected_ids = request.httprequest.form.getlist('deposit_ids')
                deposits = Transfer.browse([int(i) for i in selected_ids if i]).exists()
                transfer = Transfer.action_create_hub_banking(
                    hub=hub,
                    deposit_transfers=deposits if deposits else None,
                    note=post.get('note'),
                )
                request.session['success'] = (
                    f"Banked {transfer.amount:.2f} from {hub.name} to company ({transfer.name})."
                )
                return request.redirect('/my/hub/cod')
            except (UserError, ValueError) as e:
                request.session['error'] = str(e)
                return request.redirect('/my/hub/cod')

        # Ensure cash accounts exist
        for hub in hubs:
            hub.get_or_create_cash_account()
        hub_accounts = hubs.mapped('cash_account_id')
        deposits = Transfer.search([
            ('transfer_type', '=', 'hub_deposit'),
            ('to_account_id', 'in', hub_accounts.ids),
        ], order='transfer_date desc, id desc', limit=100)
        unbanked = deposits.filtered(lambda d: not d.hub_banking_transfer_id)
        values = {
            'page_name': 'hub_cod',
            'hubs': hubs,
            'deposits': deposits,
            'unbanked': unbanked,
            'unbanked_total': sum(unbanked.mapped('amount')),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_cod", values)

    @http.route(['/my/hub/inventory', '/my/hub/inventory/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_hub_inventory(self, page=1, **kw):
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        domain = [
            ('custodian_type', '=', 'hub'),
            ('current_hub_id', 'in', hubs.ids),
        ]
        shipment_count = Shipment.search_count(domain)
        pager = portal_pager(
            url="/my/hub/inventory",
            total=shipment_count,
            page=page,
            step=self._items_per_page,
        )
        shipments = Shipment.search(domain, order='write_date desc', limit=self._items_per_page, offset=pager['offset'])
        all_executives = request.env['logistics.delivery.executive'].sudo().search([('active', '=', True)])
        # Per-shipment eligible DEs by active leg role (fallback: all)
        shipment_executives = {}
        for shipment in shipments:
            shipment._sync_active_leg()
            leg = shipment.active_leg_id
            if leg and leg.operation_type == 'pickup':
                eligible = all_executives.filtered(lambda d: shipment._de_eligible_for_operation(d, 'pickup'))
            elif leg and leg.operation_type == 'hub_transfer':
                eligible = all_executives.filtered(lambda d: shipment._de_eligible_for_operation(d, 'hub_transfer'))
            elif leg and leg.operation_type == 'delivery':
                eligible = all_executives.filtered(lambda d: shipment._de_eligible_for_operation(d, 'delivery'))
            else:
                eligible = all_executives
            shipment_executives[shipment.id] = eligible or all_executives
        values = {
            'page_name': 'hub_inventory',
            'hubs': hubs,
            'shipments': shipments,
            'executives': all_executives,
            'shipment_executives': shipment_executives,
            'pager': pager,
            'default_url': '/my/hub/inventory',
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_inventory", values)

    @http.route(['/my/hub/receive'], type='http', auth="user", website=True, methods=['GET', 'POST'])
    def portal_my_hub_receive(self, **post):
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        if request.httprequest.method == 'POST':
            codes = self._posted_scan_codes(post)
            try:
                hub_id = int(post.get('hub_id') or 0)
            except (TypeError, ValueError):
                hub_id = 0
            hub = hubs.filtered(lambda h: h.id == hub_id)[:1] or hubs[:1]
            done = []
            failed = []
            retry = []
            for code in codes:
                shipment = self._shipment_for_scan(code)
                if not shipment:
                    failed.append(_("No shipment found for '%s'.") % code)
                    retry.append(code)
                    continue
                try:
                    with request.env.cr.savepoint():
                        shipment.action_hub_receive(hub=hub, scanned_code=code)
                except UserError as error:
                    failed.append("%s: %s" % (shipment.name, error))
                    retry.append(code)
                else:
                    done.append(shipment.name)
            request.session['kx_receive_codes'] = retry
            if done:
                request.session['success'] = _(
                    "Received %(count)s at %(hub)s: %(names)s."
                ) % {'count': len(done), 'hub': hub.name, 'names': ', '.join(done)}
            if failed:
                request.session['error'] = ' '.join(failed)
            elif not done:
                request.session['error'] = _("Scan at least one AWB.")
            return request.redirect('/my/hub/receive')
        values = {
            'page_name': 'hub_receive',
            'hubs': hubs,
            'scan_codes': request.session.get('kx_receive_codes') or [],
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_receive", values)

    @http.route(['/my/hub/dispatch/<int:shipment_id>'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_hub_dispatch(self, shipment_id=None, **post):
        """Hub inventory: soft-assign DE (custody stays at hub until DE accepts)."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists() or shipment.current_hub_id not in hubs:
            request.session['error'] = "Shipment not in your hub inventory."
            return request.redirect('/my/hub/inventory')
        de_id = int(post.get('delivery_executive_id') or 0)
        de = request.env['logistics.delivery.executive'].sudo().browse(de_id)
        if not de.exists():
            request.session['error'] = "Please select a delivery executive."
            return request.redirect('/my/hub/inventory')
        try:
            shipment.action_assign_delivery_executive(delivery_executive=de)
            request.session['success'] = (
                f"Assigned {shipment.name} to {de.name} (pending accept). "
                f"Package stays in hub inventory until the DE accepts."
            )
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect('/my/hub/inventory')

    @http.route(['/my/hub/return_previous/<int:shipment_id>'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_hub_return_previous(self, shipment_id=None, **post):
        """Hub: open reverse transfer to source hub after delivery failure."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists() or shipment.current_hub_id not in hubs:
            request.session['error'] = "Shipment not in your hub inventory."
            return request.redirect('/my/hub/inventory')
        try:
            shipment.action_hub_return_to_previous_hub()
            request.session['success'] = (
                f"Opened return-to-source transfer for {shipment.name}. "
                f"Assign a DE for the hub transfer."
            )
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect('/my/hub/inventory')

    @http.route(['/my/hub/return_seller/<int:shipment_id>'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_hub_return_seller(self, shipment_id=None, **post):
        """Hub: start free return to seller from a failed delivery at hub."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists() or shipment.current_hub_id not in hubs:
            request.session['error'] = "Shipment not in your hub inventory."
            return request.redirect('/my/hub/inventory')
        try:
            shipment.action_hub_return_to_seller()
            request.session['success'] = (
                f"Final return to seller started for {shipment.name}. "
                f"COD is deducted and the delivery charge is back on the "
                f"recharge wallet. Assign a DE for the next hop."
            )
        except UserError as e:
            request.session['error'] = str(e)
        return request.redirect('/my/hub/inventory')

    @http.route(['/my/hub/pickups', '/my/hub/pickups/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_hub_pickups(self, page=1, **kw):
        """List shipments awaiting pickup for managed origin hubs; assign pickup DE."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        Executive = request.env['logistics.delivery.executive'].sudo()
        base_domain = self._hub_pending_pickup_domain(hubs)
        seller_id = 0
        try:
            seller_id = int(kw.get('seller_id') or 0)
        except (TypeError, ValueError):
            seller_id = 0
        domain = list(base_domain)
        if seller_id:
            domain.append(('seller_id', '=', seller_id))
        shipment_count = Shipment.search_count(domain)
        pager = portal_pager(
            url="/my/hub/pickups",
            url_args={'seller_id': seller_id or None},
            total=shipment_count,
            page=page,
            step=self._items_per_page,
        )
        shipments = Shipment.search(
            domain,
            order='pickup_requested_on desc, write_date desc, id desc',
            limit=self._items_per_page,
            offset=pager['offset'],
        )
        unassigned_count = Shipment.search_count(
            domain + [('pickup_executive_id', '=', False)]
        )
        shipment_executives = {}
        for shipment in shipments:
            try:
                eligible = shipment._get_eligible_pickup_executives()
            except (UserError, ValueError):
                eligible = Executive.search(
                    [('active', '=', True)]
                ).filtered(lambda d: shipment._de_eligible_for_operation(d, 'pickup'))
            if shipment.pickup_executive_id and shipment.pickup_executive_id not in eligible:
                eligible = shipment.pickup_executive_id | eligible
            shipment_executives[shipment.id] = eligible
        pickup_sellers = Shipment.search(base_domain).mapped('seller_id').sorted(
            key=lambda seller: (seller.name or '').lower())
        assigned = Shipment.search(domain + [
            ('pickup_executive_id', '!=', False),
        ])
        seller_marks = []
        for seller in assigned.mapped('seller_id').sorted(key=lambda rec: (rec.name or '').lower()):
            seller_marks.append({
                'seller': seller,
                'count': len(assigned.filtered(lambda shipment, seller=seller: shipment.seller_id == seller)),
            })
        bulk_executives = Executive.search([('active', '=', True)]).filtered(
            lambda executive: Shipment._de_eligible_for_operation(executive, 'pickup'))
        values = {
            'page_name': 'hub_pickups',
            'hubs': hubs,
            'shipments': shipments,
            'shipment_executives': shipment_executives,
            'unassigned_count': unassigned_count,
            'pager': pager,
            'default_url': '/my/hub/pickups',
            'seller_id': seller_id,
            'pickup_sellers': pickup_sellers,
            'seller_marks': seller_marks,
            'bulk_executives': bulk_executives,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_pickups", values)

    def _hub_pickups_redirect(self, seller_id=None):
        try:
            seller_id = int(seller_id or 0)
        except (TypeError, ValueError):
            seller_id = 0
        if seller_id:
            return request.redirect('/my/hub/pickups?seller_id=%s' % seller_id)
        return request.redirect('/my/hub/pickups')

    @http.route(['/my/hub/pickups/assign/<int:shipment_id>'], type='http', auth="user", website=True, methods=['POST'])
    def portal_my_hub_assign_pickup(self, shipment_id=None, **post):
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        shipment = request.env['logistics.shipment'].sudo().browse(shipment_id)
        if not shipment.exists():
            request.session['error'] = "Shipment is not awaiting pickup for your hub."
            return request.redirect('/my/hub/pickups')
        return_pickup = shipment.is_return_journey and shipment.state == 'return_requested'
        hub_ok = shipment.source_hub_id in hubs or (
            return_pickup and shipment.destination_hub_id in hubs)
        if not hub_ok:
            request.session['error'] = "Shipment is not awaiting pickup for your hub."
            return request.redirect('/my/hub/pickups')
        if not shipment._needs_keralaxpress_pickup():
            request.session['error'] = (
                f"{shipment.name} travels by India Post, which collects it "
                f"directly from the seller. There is no KeralaXpress pickup to "
                f"assign."
            )
            return request.redirect('/my/hub/pickups')
        if shipment.state not in ('pickup_requested', 'order_added') and not return_pickup:
            request.session['error'] = (
                f"Shipment {shipment.name} is no longer awaiting pickup "
                f"(status: {shipment.state})."
            )
            return request.redirect('/my/hub/pickups')
        try:
            de_id = int(post.get('delivery_executive_id') or 0)
        except (TypeError, ValueError):
            request.session['error'] = "Please select a pickup delivery executive."
            return request.redirect('/my/hub/pickups')
        de = request.env['logistics.delivery.executive'].sudo().browse(de_id)
        if not de.exists():
            request.session['error'] = "Please select a pickup delivery executive."
            return request.redirect('/my/hub/pickups')
        try:
            shipment.action_assign_pickup_executive(de)
            request.session['success'] = f"Assigned pickup of {shipment.name} to {de.name}."
        except UserError as e:
            request.session['error'] = str(e)
        return self._hub_pickups_redirect(post.get('seller_id'))

    @http.route(
        ['/my/hub/pickups/assign_bulk'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_hub_pickups_assign_bulk(self, **post):
        """Assign one pickup agent to the selected own-network rows, or a seller's queue."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        try:
            de_id = int(post.get('delivery_executive_id') or 0)
        except (TypeError, ValueError):
            de_id = 0
        executive = request.env['logistics.delivery.executive'].sudo().browse(de_id)
        if not executive.exists():
            request.session['error'] = _("Please select a pickup agent.")
            return self._hub_pickups_redirect(post.get('seller_id'))
        scope = post.get('scope') or 'selected'
        if scope == 'seller':
            try:
                seller_id = int(post.get('seller_id') or 0)
            except (TypeError, ValueError):
                seller_id = 0
            if not seller_id:
                request.session['error'] = _("Filter by a seller before assigning that seller's pickups.")
                return self._hub_pickups_redirect()
            shipments = Shipment.search(self._hub_pending_pickup_domain(hubs) + [
                ('seller_id', '=', seller_id),
            ])
        else:
            raw_ids = request.httprequest.form.getlist('shipment_ids')
            ids = []
            for raw in raw_ids:
                try:
                    ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            shipments = Shipment.browse(ids).exists().filtered(
                lambda shipment: (
                    shipment._needs_keralaxpress_pickup()
                    and (
                        (
                            shipment.source_hub_id in hubs
                            and shipment.state in ('pickup_requested', 'order_added')
                        )
                        or (
                            shipment.is_return_journey
                            and shipment.state == 'return_requested'
                            and (
                                shipment.source_hub_id in hubs
                                or shipment.destination_hub_id in hubs
                            )
                        )
                    )
                )
            )
        if not shipments:
            request.session['error'] = _("No KeralaXpress pickups were selected.")
            return self._hub_pickups_redirect(post.get('seller_id'))
        try:
            with request.env.cr.savepoint():
                for shipment in shipments:
                    shipment.action_assign_pickup_executive(executive)
        except UserError as error:
            request.session['error'] = str(error)
        else:
            request.session['success'] = _(
                "Assigned %(count)s pickups to %(name)s."
            ) % {'count': len(shipments), 'name': executive.name}
        return self._hub_pickups_redirect(post.get('seller_id'))

    @http.route(
        ['/my/hub/pickups/mark_picked'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_hub_pickups_mark_picked(self, **post):
        """Mark one seller's already-assigned own-network pickups, after the count is confirmed."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        try:
            seller_id = int(post.get('seller_id') or 0)
            expected = int(post.get('expected_count') or 0)
        except (TypeError, ValueError):
            request.session['error'] = _("Choose a seller and confirm the count.")
            return self._hub_pickups_redirect()
        remark = (post.get('remark') or '').strip()
        if not remark:
            request.session['error'] = _("A remark is required before marking these picked.")
            return self._hub_pickups_redirect(seller_id)
        shipments = request.env['logistics.shipment'].sudo().search(
            self._hub_pending_pickup_domain(hubs) + [
                ('seller_id', '=', seller_id),
                ('pickup_executive_id', '!=', False),
            ]
        )
        if not shipments or len(shipments) != expected:
            request.session['error'] = _(
                "This seller has %(count)s assigned pickups, not %(expected)s. Refresh and confirm again."
            ) % {'count': len(shipments), 'expected': expected}
            return self._hub_pickups_redirect(seller_id)
        try:
            with request.env.cr.savepoint():
                shipments.action_mark_picked(note=remark)
        except UserError as error:
            request.session['error'] = str(error)
        else:
            request.session['success'] = _(
                "Marked %s shipments picked."
            ) % len(shipments)
        return self._hub_pickups_redirect(seller_id)

    @http.route(
        ['/my/hub/shipments/bulk'],
        type='http', auth="user", website=True, methods=['POST'],
    )
    def portal_my_hub_shipments_bulk(self, **post):
        """Cancel, return, or mark delivered the KeralaXpress rows the hub selected."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        action = (post.get('bulk_action') or '').strip()
        raw_ids = request.httprequest.form.getlist('shipment_ids')
        ids = []
        for raw in raw_ids:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        Shipment = request.env['logistics.shipment'].sudo()
        allowed = Shipment.search(self._hub_all_shipments_domain(hubs) + [
            ('id', 'in', ids or [0]),
            ('fulfilment_method', '=', 'own_network'),
        ])
        if action not in ('cancel', 'return', 'deliver') or not allowed:
            request.session['error'] = _(
                "Select KeralaXpress shipments, then cancel, return, or mark them delivered."
            )
            return request.redirect('/my/hub/shipments')
        done = []
        failed = []
        for shipment in allowed:
            try:
                with request.env.cr.savepoint():
                    if action == 'cancel':
                        shipment.action_cancel_shipment()
                    elif action == 'deliver':
                        shipment.action_hub_mark_delivered()
                    else:
                        shipment.action_request_return()
            except UserError as error:
                failed.append("%s: %s" % (shipment.name, error))
            else:
                done.append(shipment.name)
        if done:
            if action == 'cancel':
                verb = _("Cancelled")
            elif action == 'deliver':
                verb = _("Marked delivered")
            else:
                verb = _("Started a return for")
            request.session['success'] = "%s %s." % (verb, ', '.join(done))
        if failed:
            request.session['error'] = ' '.join(failed)
        return request.redirect('/my/hub/shipments')

    @http.route(
        ['/my/hub/shipments', '/my/hub/shipments/page/<int:page>'],
        type='http', auth="user", website=True,
    )
    def portal_my_hub_shipments(self, page=1, filter_status=None, search=None, **kw):
        """Read-only shipments list for hub managers (no assign/dispatch/receive)."""
        hubs = self._get_managed_hubs()
        if not hubs:
            return request.redirect('/my')
        Shipment = request.env['logistics.shipment'].sudo()
        domain = self._hub_all_shipments_domain(hubs)
        sees_all = self._hub_manager_sees_all_shipments(hubs)

        domain = domain + [('fulfilment_method', '=', 'own_network')]

        filter_status = (filter_status or '').strip() or None
        search = (search or '').strip() or None
        district_id = 0
        try:
            district_id = int(kw.get('district_id') or 0)
        except (TypeError, ValueError):
            district_id = 0
        if filter_status:
            valid_states = {s[0] for s in Shipment._fields['state'].selection}
            if filter_status in valid_states:
                domain = domain + [('state', '=', filter_status)]
            else:
                filter_status = None
        if search:
            domain = domain + [('name', 'ilike', search)]
        district = request.env['logistics.district'].sudo().browse(district_id).exists()
        if not district:
            district_id = 0
        else:
            domain = domain + [('shipping_to_district_id', '=', district.id)]

        shipment_count = Shipment.search_count(domain)
        pager = portal_pager(
            url="/my/hub/shipments",
            url_args={
                'filter_status': filter_status or None,
                'search': search or None,
                'district_id': district_id or None,
            },
            total=shipment_count,
            page=page,
            step=self._items_per_page,
        )
        shipments = Shipment.search(
            domain,
            order='shipping_to_district_id, name, id',
            limit=self._items_per_page,
            offset=pager['offset'],
        )
        status_options = [
            (key, Shipment._PUBLIC_STATUS_LABELS.get(key) or label)
            for key, label in Shipment._fields['state'].selection
        ]
        values = {
            'page_name': 'hub_shipments',
            'hubs': hubs,
            'shipments': shipments,
            'district_groups': self._hub_district_groups(shipments),
            'shipment_count': shipment_count,
            'sees_all_shipments': sees_all,
            'filter_status': filter_status,
            'search': search or '',
            'district_id': district_id,
            'districts': request.env['logistics.district'].sudo().search([]),
            'status_options': status_options,
            'pager': pager,
            'default_url': '/my/hub/shipments',
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.portal_my_hub_shipments", values)

    def _hub_district_groups(self, shipments):
        groups = []
        current = None
        started = False
        bucket = request.env['logistics.shipment'].sudo().browse()
        for shipment in shipments:
            district = shipment.shipping_to_district_id
            if not started or district != current:
                if started:
                    groups.append({'district': current, 'shipments': bucket})
                current = district
                bucket = shipment
                started = True
            else:
                bucket |= shipment
        if started:
            groups.append({'district': current, 'shipments': bucket})
        return groups

    @http.route(['/my/cod_settlements', '/my/cod_settlements/page/<int:page>'], type='http', auth="user", website=True)
    def portal_my_cod_settlements(self, page=1, **kw):
        values = self._prepare_portal_layout_values()
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].sudo().search([('partner_id', '=', partner.id)], limit=1)
        
        if not seller:
            return request.redirect('/my')

        Transfer = request.env['logistics.account.transfer'].sudo()
        domain = [
            ('related_seller_id', '=', seller.id),
            ('transfer_type', 'in', list(COD_LEDGER_TRANSFER_TYPES)),
            ('state', 'in', ['draft', 'posted']),
        ]
        
        # count for pager
        transfer_count = Transfer.search_count(domain)
        # pager
        pager = portal_pager(
            url="/my/cod_settlements",
            url_args={},
            total=transfer_count,
            page=page,
            step=20
        )
        
        # content according to pager
        transfers = Transfer.search(domain, order='create_date desc, id desc', limit=20, offset=pager['offset'])
        
        cod_balance = Transfer.get_seller_cod_pending_balance(seller)
        withdrawable = Transfer.get_seller_cod_withdrawable_balance(seller)
        draft_withdrawals = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', '=', 'cod_withdrawal'),
            ('state', '=', 'draft'),
        ], order='create_date desc, id desc')

        # Every live withdrawal (requested, approved, paid) with its charge
        # breakdown. Cancelled requests are left out.
        withdrawal_requests = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', '=', 'cod_withdrawal'),
            ('state', 'in', ['draft', 'posted']),
        ], order='create_date desc, id desc', limit=10)

        # Withdrawals are listed above with their breakdown, so this only
        # carries finance-initiated clearances and legacy "other" payouts.
        recent_clearances = Transfer.search([
            ('related_seller_id', '=', seller.id),
            ('transfer_type', 'in', ['cod_clearance', 'other']),
            ('state', '=', 'posted'),
        ], order='create_date desc, id desc', limit=5)

        currency = seller.currency_id or request.env.company.currency_id
        withdrawal_preview = Transfer.get_cod_withdrawal_breakdown(
            withdrawable, currency=currency, seller=seller)
        cycle_info, cycle_blocked = Transfer.portal_cod_cycle_display(seller)

        has_bank_details = seller.has_cod_bank_details()
        
        values.update({
            'transfers': transfers,
            'page_name': 'cod_settlements',
            'pager': pager,
            'default_url': '/my/cod_settlements',
            'cod_balance': cod_balance,
            'withdrawable_balance': withdrawable,
            'draft_withdrawals': draft_withdrawals,
            'withdrawal_requests': withdrawal_requests,
            'recent_clearances': recent_clearances,
            'seller': seller,
            'has_bank_details': has_bank_details,
            'cod_cycle_info': cycle_info,
            'cod_cycle_blocked': cycle_blocked,
            'withdrawal_preview': withdrawal_preview,
            'currency_id': currency,
            'cod_type_label': self._cod_settlement_seller_type_label,
            'cod_type_badge': self._cod_settlement_seller_type_badge,
            'success': request.session.pop('success', None),
            'error': request.session.pop('error', None),
        })
        
        return request.render("keralariders_logistics.portal_my_cod_settlements", values)

    @http.route(['/my/cod_settlements/withdraw'], type='http', auth="user", website=True, methods=['POST'])
    def portal_cod_withdrawal_request(self, **post):
        partner = request.env.user.partner_id
        seller = request.env['logistics.seller'].sudo().search([('partner_id', '=', partner.id)], limit=1)
        if not seller:
            return request.redirect('/my')
        try:
            amount = float(post.get('amount') or 0)
            transfer = request.env['logistics.account.transfer'].sudo().action_create_cod_withdrawal(
                seller=seller,
                amount=amount,
            )
            settle = transfer.cod_settlement_date
            settle_txt = (
                format_date(request.env, settle, date_format='d MMMM y')
                if settle else ''
            )
            breakdown = transfer._cod_breakdown_display()
            request.session['success'] = _(
                "COD withdrawal request %(ref)s submitted. "
                "Requested amount %(gross)s, settlement charge (%(percent)s) "
                "%(charge)s, amount to your account %(net)s. "
                "Scheduled settlement date: %(settle)s. "
                "It will remain in draft until a logistics admin approves it.",
                ref=transfer.name,
                gross=breakdown['gross'],
                percent=breakdown['percent'],
                charge=breakdown['charge'],
                net=breakdown['net'],
                settle=settle_txt,
            )
        except (UserError, AccessError, ValueError) as e:
            request.session['error'] = str(e)
        return request.redirect('/my/cod_settlements')

    # -------------------------------------------------------------------------
    # Seller bank details for COD settlements
    # -------------------------------------------------------------------------
    @http.route(['/my/bank'], type='http', auth='user', website=True)
    def portal_my_bank(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        values = self._prepare_portal_layout_values()
        values.update({
            'page_name': 'bank',
            'seller': seller,
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        })
        return request.render('keralariders_logistics.portal_my_bank', values)

    @http.route(['/my/bank/update'], type='http', auth='user', website=True, methods=['POST'])
    def portal_my_bank_update(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        try:
            vals = request.env['logistics.seller'].prepare_cod_bank_vals(post)
            seller.sudo().write(vals)
            request.session['success'] = _(
                'Bank details updated. COD settlements will use this account.'
            )
        except (UserError, AccessError, ValidationError) as e:
            request.session['error'] = str(e)
        return request.redirect('/my/bank')

    # -------------------------------------------------------------------------
    # Optional seller survey
    # -------------------------------------------------------------------------
    @http.route(['/my/survey'], type='http', auth='user', website=True, methods=['GET', 'POST'])
    def portal_my_survey(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        Survey = request.env['logistics.seller.survey']
        if request.httprequest.method == 'POST':
            try:
                Survey.save_for_seller(seller, post)
                request.session['success'] = _('Survey saved. You can update these answers later.')
            except (UserError, AccessError, ValidationError) as e:
                request.session['error'] = str(e)
                request.session['survey_form'] = {
                    'monthly_order_slab': post.get('monthly_order_slab') or '',
                    'has_website': post.get('has_website') or '',
                    'website_url': post.get('website_url') or '',
                    'store_url': post.get('store_url') or '',
                    'instagram_personal': post.get('instagram_personal') or '',
                    'instagram_store': post.get('instagram_store') or '',
                    'operations_issues': post.get('operations_issues') or '',
                }
            return request.redirect('/my/survey')

        survey = Survey.sudo().search([('seller_id', '=', seller.id)], limit=1)
        form = request.session.pop('survey_form', None) or {}
        values = self._prepare_portal_layout_values()
        values.update({
            'page_name': 'survey',
            'seller': seller,
            'survey': survey,
            'survey_slabs': MONTHLY_ORDER_SLABS,
            'form_monthly_order_slab': form.get('monthly_order_slab', survey.monthly_order_slab or ''),
            'form_has_website': form.get('has_website', survey.has_website or ''),
            'form_website_url': form.get('website_url', survey.website_url or ''),
            'form_store_url': form.get('store_url', survey.store_url or ''),
            'form_instagram_personal': form.get('instagram_personal', survey.instagram_personal or ''),
            'form_instagram_store': form.get('instagram_store', survey.instagram_store or ''),
            'form_operations_issues': form.get('operations_issues', survey.operations_issues or ''),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        })
        return request.render('keralariders_logistics.portal_my_survey', values)

    # -------------------------------------------------------------------------
    # Seller REST API keys and documentation
    # -------------------------------------------------------------------------
    def _portal_api_base_url(self):
        root = (request.httprequest.url_root or '').rstrip('/')
        return root or request.env['ir.config_parameter'].sudo().get_param('web.base.url')

    def _portal_api_examples(self, base_url):
        auth = (
            '  -H "X-Api-Key: YOUR_API_KEY" \\\n'
            '  -H "X-Api-Secret: YOUR_API_SECRET"'
        )
        return {
            'wallet': (
                'curl -s %s/api/v1/seller/wallet \\\n%s'
            ) % (base_url, auth),
            'rates': (
                'curl -s -X POST %s/api/v1/seller/rates \\\n%s \\\n'
                '  -H "Content-Type: application/json" \\\n'
                '  -d \'{"origin_pincode":"682001","destination_pincode":"695001","weight_kg":1.5}\''
            ) % (base_url, auth),
            'pincode': (
                'curl -s %s/api/v1/seller/pincodes/695001 \\\n%s'
            ) % (base_url, auth),
            'create': (
                'curl -s -X POST %s/api/v1/seller/shipments \\\n%s \\\n'
                '  -H "Content-Type: application/json" \\\n'
                '  -H "Idempotency-Key: order-12345" \\\n'
                '  -d \'{"customer_name":"Jane Doe","customer_phone":"9876543210",'
                '"customer_address":"12 MG Road, Thiruvananthapuram",'
                '"destination_pincode":"695001","weight_kg":1.5,'
                '"item_description":"Clothing","payment_type":"prepaid","book":true}\''
            ) % (base_url, auth),
            'list': (
                'curl -s "%s/api/v1/seller/shipments?page=1&page_size=20" \\\n%s'
            ) % (base_url, auth),
            'get': (
                'curl -s %s/api/v1/seller/shipments/AWBNUMBER \\\n%s'
            ) % (base_url, auth),
            'track': (
                'curl -s %s/api/v1/seller/shipments/AWBNUMBER/track \\\n%s'
            ) % (base_url, auth),
            'pickup': (
                'curl -s -X POST %s/api/v1/seller/shipments/AWBNUMBER/pickup \\\n%s'
            ) % (base_url, auth),
            'return': (
                'curl -s -X POST %s/api/v1/seller/shipments/AWBNUMBER/return \\\n%s'
            ) % (base_url, auth),
        }

    @http.route(['/my/api'], type='http', auth='user', website=True)
    def portal_my_api(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        Credential = request.env['logistics.seller.api.credential'].sudo()
        credentials = Credential.search([
            ('seller_id', '=', seller.id),
        ], order='create_date desc')
        active = credentials.filtered(lambda c: c.state == 'active')[:1]
        base_url = self._portal_api_base_url()
        values = {
            'page_name': 'api',
            'seller': seller,
            'credentials': credentials,
            'active_credential': active,
            'base_url': base_url,
            'examples': self._portal_api_examples(base_url),
            'secret_once': request.session.pop('seller_api_secret_once', None),
            'key_once': request.session.pop('seller_api_key_once', None),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
            'daily_limit': Credential._daily_limit(),
        }
        return request.render('keralariders_logistics.portal_my_api', values)

    @http.route(['/my/api/keys/generate'], type='http', auth='user', website=True, methods=['POST'])
    def portal_my_api_generate(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        try:
            credential, secret = request.env['logistics.seller.api.credential'].sudo().generate_for_seller(seller)
            request.session['seller_api_secret_once'] = secret
            request.session['seller_api_key_once'] = credential.api_key
            request.session['success'] = _(
                'API credentials generated. Copy the secret now — it will not be shown again.'
            )
        except Exception as exc:
            request.session['error'] = str(exc)
        return request.redirect('/my/api')

    @http.route(['/my/api/keys/disable'], type='http', auth='user', website=True, methods=['POST'])
    def portal_my_api_disable(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        try:
            cred_id = int(post.get('credential_id') or 0)
        except (TypeError, ValueError):
            cred_id = 0
        credential = request.env['logistics.seller.api.credential'].sudo().search([
            ('id', '=', cred_id),
            ('seller_id', '=', seller.id),
            ('state', '=', 'active'),
        ], limit=1)
        if credential:
            credential.action_disable()
            request.session['success'] = _('API key disabled. Existing integrations will stop working.')
        else:
            request.session['error'] = _('No active API key found.')
        return request.redirect('/my/api')

    @http.route(['/my/sale-points'], type='http', auth='user', website=True)
    def portal_my_sale_points(self, **kw):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        values = self._prepare_portal_layout_values()
        values.update({
            'page_name': 'sale_points',
            'seller': seller,
            'sale_points': self._portal_sale_points(seller),
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        })
        return request.render('keralariders_logistics.portal_my_sale_points', values)

    @http.route(['/my/sale-points/save'], type='http', auth='user', website=True, methods=['POST'])
    def portal_my_sale_points_save(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        name = (post.get('name') or '').strip()
        zipcode = (post.get('zip') or '').strip()
        if not name or not zipcode:
            request.session['error'] = _('A sale point needs a name and a 6-digit pincode.')
            return request.redirect('/my/sale-points')
        vals = {
            'seller_id': seller.id,
            'name': name,
            'street': (post.get('street') or '').strip(),
            'street2': (post.get('street2') or '').strip(),
            'zip': zipcode,
            'phone': (post.get('phone') or '').strip(),
        }
        Location = request.env['logistics.seller.location'].sudo()
        try:
            location_id = int(post.get('location_id') or 0)
        except (TypeError, ValueError):
            location_id = 0
        try:
            if location_id:
                location = Location.search([
                    ('id', '=', location_id),
                    ('seller_id', '=', seller.id),
                ], limit=1)
                if not location:
                    request.session['error'] = _('That sale point was not found.')
                    return request.redirect('/my/sale-points')
                location.write(vals)
                request.session['success'] = _('Sale point updated.')
            else:
                Location.create(vals)
                request.session['success'] = _('Sale point added.')
        except (UserError, ValidationError) as exc:
            request.session['error'] = str(exc.args[0] if exc.args else exc)
        return request.redirect('/my/sale-points')

    @http.route(['/my/sale-points/delete'], type='http', auth='user', website=True, methods=['POST'])
    def portal_my_sale_points_delete(self, **post):
        seller = self._portal_seller()
        if not seller:
            return request.redirect('/my')
        try:
            location_id = int(post.get('location_id') or 0)
        except (TypeError, ValueError):
            location_id = 0
        location = request.env['logistics.seller.location'].sudo().search([
            ('id', '=', location_id),
            ('seller_id', '=', seller.id),
        ], limit=1)
        if not location:
            request.session['error'] = _('That sale point was not found.')
            return request.redirect('/my/sale-points')
        try:
            location.unlink()
            request.session['success'] = _('Sale point removed.')
        except Exception:
            request.env.cr.rollback()
            request.session['error'] = _(
                'This sale point is already used on a shipment, so it cannot be removed.'
            )
        return request.redirect('/my/sale-points')

