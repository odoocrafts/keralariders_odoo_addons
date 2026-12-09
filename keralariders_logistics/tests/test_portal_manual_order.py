"""Sellers can raise one order and its shipments from the portal, without Excel.

The new routes must reuse the same create / charge / fulfilment path as bulk
upload: a crafted POST cannot pick a carrier or a price, and a validation
error cannot leave a headless order behind.
"""

import re

from odoo import fields
from odoo.tests import HttpCase, tagged

from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin


@tagged('post_install', '-at_install')
class TestPortalManualOrder(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)

        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Manual Order Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.wallet = cls.seller.wallet_ids[0]
        cls.portal_login = 'kx_manual_order'
        cls.portal_user = cls.env['res.users'].create({
            'name': 'Manual Order Portal',
            'login': cls.portal_login,
            'password': cls.portal_login,
            'partner_id': cls.seller.partner_id.id,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

        cls.ip_seller = cls.env['logistics.seller'].create({
            'name': 'Manual Order IP Seller',
            'zip': '682001',
        })
        cls.ip_seller.write({'fulfilment_method': 'indiapost'})
        cls.ip_login = 'kx_manual_order_ip'
        cls.ip_user = cls.env['res.users'].create({
            'name': 'Manual Order IP Portal',
            'login': cls.ip_login,
            'password': cls.ip_login,
            'partner_id': cls.ip_seller.partner_id.id,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

    def setUp(self):
        super().setUp()
        self.env['logistics.wallet.transaction'].create({
            'wallet_id': self.wallet.id,
            'amount': 5000.0,
            'reference': 'Test top-up',
        })
        self.wallet.invalidate_recordset(['balance'])

    def _csrf(self, html):
        match = re.search(
            r'name="csrf_token"[^>]*\bvalue="([^"]*)"', html)
        self.assertTrue(match, 'no csrf_token in the rendered page')
        return match.group(1)

    def _hidden_value(self, html, name):
        match = re.search(
            r'name="%s"[^>]*\bvalue="([^"]*)"' % re.escape(name), html)
        self.assertTrue(match, 'no %s in the rendered page' % name)
        return match.group(1)

    def _shipment_post(self, csrf, **overrides):
        data = {
            'csrf_token': csrf,
            'shipping_to_name': 'Web Order Customer',
            'shipping_to_mobile': '9876543210',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '1.5',
            'order_payment_type': 'prepaid',
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
        }
        data.update(overrides)
        return data

    def _orders_of(self, seller):
        return self.env['logistics.order'].search([('seller_id', '=', seller.id)])

    def _rate_card(self, shipment):
        return self.env['logistics.delivery.charges'].calculate_delivery_charge(
            shipment.total_weight,
            shipment.shipping_from_district_id == shipment.shipping_to_district_id,
            package_id=self.seller.delivery_package_id.id or None,
        )

    def test_orders_list_offers_add_order_next_to_bulk_upload(self):
        self.authenticate(self.portal_login, self.portal_login)
        page = self.url_open('/my/orders')
        self.assertEqual(page.status_code, 200)
        self.assertIn('/my/orders/manual', page.text)
        self.assertIn('Add Order', page.text)
        self.assertIn('/my/orders/new', page.text)
        self.assertIn('Bulk Upload Order', page.text)
        actions = re.search(
            r'<div class="kx-portal-order-actions[^"]*"[^>]*>(.*?)</div>',
            page.text,
            re.DOTALL,
        )
        self.assertTrue(
            actions,
            'Add/Bulk buttons must sit in kx-portal-order-actions, not the hamburger',
        )
        self.assertIn('/my/orders/manual', actions.group(1))
        self.assertIn('/my/orders/new', actions.group(1))

    def test_own_network_seller_creates_an_order_and_shipment_without_excel(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        self.assertEqual(form.status_code, 200)
        self.assertIn('Create Order', form.text)
        self.assertIn('name="shipping_to_name"', form.text)

        result = self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
        ))
        self.assertEqual(result.status_code, 200)

        self.env.invalidate_all()
        order = self._orders_of(self.seller)
        self.assertEqual(len(order), 1, 'the portal POST did not create an order')
        self.assertEqual(len(order.shipment_ids), 1)
        shipment = order.shipment_ids
        self.assertEqual(shipment.shipping_to_name, 'Web Order Customer')
        self.assertEqual(shipment.shipping_to_zip, '695001')
        self.assertEqual(shipment.total_weight, 1.5)
        self.assertEqual(shipment.state, 'order_added')
        self.assertEqual(shipment.fulfilment_method, 'own_network')
        self.assertAlmostEqual(
            shipment.delivery_charges_total, self._rate_card(shipment), places=2,
        )
        self.assertIn('/my/orders/%s' % order.id, result.url)

        detail = self.url_open('/my/orders/%s' % order.id)
        self.assertIn('Add Shipment', detail.text)
        self.assertIn('/my/orders/%s/shipments/new' % order.id, detail.text)

    def test_a_second_shipment_can_be_added_to_the_same_draft_order(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        created = self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
        ))
        self.env.invalidate_all()
        order = self._orders_of(self.seller)
        self.assertEqual(len(order.shipment_ids), 1)

        add_form = self.url_open('/my/orders/%s/shipments/new' % order.id)
        self.assertEqual(add_form.status_code, 200)
        self.assertIn('Add Shipment', add_form.text)

        self.url_open(
            '/my/orders/%s/shipments/create' % order.id,
            data=self._shipment_post(
                self._csrf(add_form.text),
                shipping_to_name='Second Customer',
                shipping_to_zip='695014',
            ),
        )
        self.env.invalidate_all()
        self.assertEqual(len(order.shipment_ids), 2)
        self.assertEqual(
            set(order.shipment_ids.mapped('shipping_to_name')),
            {'Web Order Customer', 'Second Customer'},
        )
        self.assertTrue(created.url.endswith('/my/orders/%s' % order.id)
                        or ('/my/orders/%s' % order.id) in created.url)

    def test_seller_cannot_inject_fulfilment_or_delivery_charge_via_post(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
            fulfilment_method='indiapost',
            delivery_charges_subtotal='1.0',
            delivery_charges_total='1.0',
            tax_percentage='-1',
        ))
        self.env.invalidate_all()
        order = self._orders_of(self.seller)
        self.assertEqual(len(order), 1, 'the injected POST must still create the order')
        shipment = order.shipment_ids
        self.assertEqual(
            shipment.fulfilment_method, 'own_network',
            'the seller posted a carrier and it stuck',
        )
        expected = self._rate_card(shipment)
        self.assertNotAlmostEqual(shipment.delivery_charges_total, 1.0, places=2)
        self.assertAlmostEqual(shipment.delivery_charges_total, expected, places=2)
        self.assertEqual(shipment.tax_percentage, 0.0)

    def test_validation_errors_do_not_create_a_half_order(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        csrf = self._csrf(form.text)
        before = self.env['logistics.order'].search_count([])

        missing_customer = self.url_open('/my/orders/create', data=self._shipment_post(
            csrf, shipping_to_name='',
        ))
        self.assertEqual(missing_customer.status_code, 200)

        missing_pincode = self.url_open('/my/orders/create', data=self._shipment_post(
            csrf, shipping_to_zip='',
        ))
        self.assertEqual(missing_pincode.status_code, 200)

        missing_weight = self.url_open('/my/orders/create', data=self._shipment_post(
            csrf, total_weight='0',
        ))
        self.assertEqual(missing_weight.status_code, 200)

        self.env.invalidate_all()
        self.assertEqual(
            self.env['logistics.order'].search_count([]), before,
            'a rejected form left a draft order with no shipments',
        )
        self.assertFalse(self._orders_of(self.seller))

    def test_indiapost_seller_gets_seller_fulfilment_not_posted_carrier(self):
        self.authenticate(self.ip_login, self.ip_login)
        form = self.url_open('/my/orders/manual')
        self.assertEqual(form.status_code, 200)
        self.assertIn('name="length_cm"', form.text)

        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
            length_cm='30',
            breadth_cm='20',
            height_cm='15',
            fulfilment_method='own_network',
            delivery_charges_subtotal='1.0',
            delivery_charges_total='1.0',
        ))
        self.env.invalidate_all()
        order = self._orders_of(self.ip_seller)
        self.assertEqual(len(order), 1)
        shipment = order.shipment_ids
        self.assertEqual(shipment.fulfilment_method, 'indiapost')
        self.assertEqual(shipment.length_cm, 30.0)
        self.assertEqual(
            shipment.indiapost_article_type, 'SP',
            'a POST without the service radio falls back to Speed Post',
        )
        self.assertNotAlmostEqual(shipment.delivery_charges_total, 1.0, places=2)

    def test_indiapost_order_form_offers_speed_post_and_business_parcel(self):
        self.authenticate(self.ip_login, self.ip_login)
        form = self.url_open('/my/orders/manual')
        self.assertEqual(form.status_code, 200)
        self.assertIn('name="indiapost_article_type"', form.text)
        self.assertIn('Speed Post', form.text)
        self.assertIn('Business Parcel', form.text)
        self.assertIn('normal parcel', form.text)

    def test_indiapost_order_stores_posted_business_parcel(self):
        self.authenticate(self.ip_login, self.ip_login)
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
            length_cm='30',
            breadth_cm='20',
            height_cm='15',
            indiapost_article_type='BP',
        ))
        self.env.invalidate_all()
        shipment = self._orders_of(self.ip_seller).shipment_ids
        self.assertEqual(shipment.indiapost_article_type, 'BP')

    def test_under_500_g_speed_post_stays_selected_and_books_business_parcel(self):
        self.authenticate(self.ip_login, self.ip_login)
        form = self.url_open('/my/orders/manual')
        self.assertNotIn('only Business Parcel can be booked', form.text)
        self.assertNotIn('value="SP" disabled', form.text)
        self.assertNotIn('disabled="disabled" value="SP"', form.text)
        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
            total_weight='0.4',
            length_cm='20',
            breadth_cm='15',
            height_cm='2',
            indiapost_article_type='SP',
        ))
        self.env.invalidate_all()
        shipment = self._orders_of(self.ip_seller).shipment_ids
        self.assertEqual(len(shipment), 1)
        self.assertEqual(shipment.indiapost_article_type, 'SP')
        self.assertEqual(shipment._ip_product(), 'BP')
        self.assertEqual(shipment._awb_label_service_name(), 'SPEED POST')
        self.assertAlmostEqual(shipment.total_weight, 0.4, places=3)

    def test_invalid_article_type_falls_back_to_speed_post(self):
        self.authenticate(self.ip_login, self.ip_login)
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
            length_cm='30',
            breadth_cm='20',
            height_cm='15',
            indiapost_article_type='HACK',
        ))
        self.env.invalidate_all()
        shipment = self._orders_of(self.ip_seller).shipment_ids
        self.assertEqual(shipment.indiapost_article_type, 'SP')

    def test_cannot_add_a_shipment_to_another_sellers_order(self):
        other = self.env['logistics.order'].create({
            'seller_id': self.ip_seller.id,
        })
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        before = len(other.shipment_ids)

        stolen = self.url_open(
            '/my/orders/%s/shipments/create' % other.id,
            data=self._shipment_post(self._csrf(form.text)),
        )
        self.assertEqual(stolen.status_code, 200)
        self.env.invalidate_all()
        self.assertEqual(len(other.shipment_ids), before)
        self.assertFalse(self._orders_of(self.seller))

    def _print_redirect(self, path):
        return self.url_open(path, allow_redirects=False)

    def _create_own_network_order(self):
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data=self._shipment_post(
            self._csrf(form.text),
        ))
        self.env.invalidate_all()
        order = self._orders_of(self.seller)
        self.assertEqual(len(order), 1)
        return order

    def test_draft_order_hides_print_and_rejects_print_url(self):
        self.authenticate(self.portal_login, self.portal_login)
        order = self._create_own_network_order()
        shipment = order.shipment_ids
        self.assertEqual(order.state, 'draft')
        self.assertEqual(shipment.state, 'order_added')
        self.assertFalse(order.portal_awb_printable())
        self.assertFalse(shipment.portal_awb_printable())

        listing = self.url_open('/my/orders')
        self.assertNotIn('/my/orders/%s/print' % order.id, listing.text)

        detail = self.url_open('/my/orders/%s' % order.id)
        self.assertNotIn('Print AWBs', detail.text)
        self.assertNotIn('/my/orders/%s/print' % order.id, detail.text)

        shipments = self.url_open('/my/shipments')
        self.assertNotIn('/my/shipments/%s/print' % shipment.id, shipments.text)

        denied = self._print_redirect('/my/orders/%s/print' % order.id)
        self.assertIn(denied.status_code, (301, 302, 303, 307))
        self.assertIn('/my/orders/%s' % order.id, denied.headers.get('Location', ''))
        self.assertNotIn('/report/pdf', denied.headers.get('Location', ''))

        follow = self.url_open('/my/orders/%s/print' % order.id)
        self.assertIn('after you request pickup', follow.text)
        self.assertNotIn(
            'application/pdf', follow.headers.get('Content-Type', ''))

        ship_denied = self._print_redirect(
            '/my/shipments/%s/print' % shipment.id)
        self.assertIn(ship_denied.status_code, (301, 302, 303, 307))
        self.assertIn('/my/shipments', ship_denied.headers.get('Location', ''))
        self.assertNotIn('/report/pdf', ship_denied.headers.get('Location', ''))

    def test_print_is_allowed_after_request_pickup(self):
        self.authenticate(self.portal_login, self.portal_login)
        order = self._create_own_network_order()
        shipment = order.shipment_ids

        detail = self.url_open('/my/orders/%s' % order.id)
        pickup = self.url_open('/my/orders/request_pickup', data={
            'csrf_token': self._csrf(detail.text),
            'order_id': str(order.id),
            'pickup_confirm_token': self._hidden_value(
                detail.text, 'pickup_confirm_token'),
        })
        self.assertEqual(pickup.status_code, 200)
        self.env.invalidate_all()
        self.assertEqual(order.state, 'pickup_requested')
        self.assertEqual(shipment.state, 'pickup_requested')
        self.assertTrue(order.portal_awb_printable())
        self.assertTrue(shipment.portal_awb_printable())

        listing = self.url_open('/my/orders')
        self.assertIn('/my/orders/%s/print' % order.id, listing.text)
        self.assertIn('Print', listing.text)

        detail = self.url_open('/my/orders/%s' % order.id)
        self.assertIn('Print AWBs', detail.text)
        self.assertIn('/my/orders/%s/print' % order.id, detail.text)

        allowed = self._print_redirect('/my/orders/%s/print' % order.id)
        self.assertIn(allowed.status_code, (301, 302, 303, 307))
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment',
            allowed.headers.get('Location', ''),
        )

        ship_allowed = self._print_redirect(
            '/my/shipments/%s/print' % shipment.id)
        self.assertIn(ship_allowed.status_code, (301, 302, 303, 307))
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment/%s'
            % shipment.id,
            ship_allowed.headers.get('Location', ''),
        )

    def test_cancelled_hides_print_and_rejects_print_url(self):
        self.authenticate(self.portal_login, self.portal_login)
        order = self._create_own_network_order()
        shipment = order.shipment_ids

        detail = self.url_open('/my/orders/%s' % order.id)
        self.url_open('/my/orders/request_pickup', data={
            'csrf_token': self._csrf(detail.text),
            'order_id': str(order.id),
            'pickup_confirm_token': self._hidden_value(
                detail.text, 'pickup_confirm_token'),
        })
        self.env.invalidate_all()
        self.assertTrue(order.portal_awb_printable())
        self.assertTrue(shipment.portal_awb_printable())

        shipment.sudo().write({'state': 'cancelled'})
        order.sudo().write({'state': 'cancelled'})
        self.env.invalidate_all()
        self.assertFalse(order.portal_awb_printable())
        self.assertFalse(shipment.portal_awb_printable())

        listing = self.url_open('/my/orders')
        self.assertNotIn('/my/orders/%s/print' % order.id, listing.text)

        order_detail = self.url_open('/my/orders/%s' % order.id)
        self.assertNotIn('Print AWBs', order_detail.text)
        self.assertNotIn('/my/orders/%s/print' % order.id, order_detail.text)

        shipments = self.url_open('/my/shipments')
        self.assertNotIn('/my/shipments/%s/print' % shipment.id, shipments.text)

        ship_detail = self.url_open('/my/shipments/%s' % shipment.id)
        self.assertNotIn('Print AWB', ship_detail.text)
        self.assertNotIn('/my/shipments/%s/print' % shipment.id, ship_detail.text)

        denied = self._print_redirect('/my/orders/%s/print' % order.id)
        self.assertIn(denied.status_code, (301, 302, 303, 307))
        self.assertIn('/my/orders/%s' % order.id, denied.headers.get('Location', ''))
        self.assertNotIn('/report/pdf', denied.headers.get('Location', ''))

        follow = self.url_open('/my/orders/%s/print' % order.id)
        self.assertIn('after you request pickup', follow.text)
        self.assertNotIn(
            'application/pdf', follow.headers.get('Content-Type', ''))

        ship_denied = self._print_redirect(
            '/my/shipments/%s/print' % shipment.id)
        self.assertIn(ship_denied.status_code, (301, 302, 303, 307))
        self.assertIn('/my/shipments', ship_denied.headers.get('Location', ''))
        self.assertNotIn('/report/pdf', ship_denied.headers.get('Location', ''))

    def test_order_detail_uses_phone_layout_without_hiding_print(self):
        self.authenticate(self.portal_login, self.portal_login)
        order = self._create_own_network_order()
        draft = self.url_open('/my/orders/%s' % order.id)
        self.assertIn('kx-order-detail-header', draft.text)
        self.assertIn('kx-order-meta', draft.text)
        self.assertIn('kx-shipment-card', draft.text)
        self.assertIn('kx-shipment-table', draft.text)
        self.assertIn('Add Shipment', draft.text)
        self.assertNotIn('Print AWBs', draft.text)

        detail = self.url_open('/my/orders/%s' % order.id)
        self.url_open('/my/orders/request_pickup', data={
            'csrf_token': self._csrf(detail.text),
            'order_id': str(order.id),
            'pickup_confirm_token': self._hidden_value(
                detail.text, 'pickup_confirm_token'),
        })
        printable = self.url_open('/my/orders/%s' % order.id)
        self.assertIn('Print AWBs', printable.text)
        self.assertIn('kx-print-awb', printable.text)
        self.assertIn('kxPrintLabelModal', printable.text)
        self.assertIn('100 × 150 mm landscape', printable.text)
        self.assertIn('100 × 150 mm portrait', printable.text)
        self.assertNotIn('/indiapost_label', printable.text)
        self.assertIn('d-md-none kx-shipment-cards', printable.text)
        self.assertIn('d-none d-md-block kx-shipment-table-wrap', printable.text)

        listing = self.url_open('/my/orders')
        self.assertIn('badge bg-secondary', listing.text)
        self.assertIn('kx-print-awb', listing.text)
        self.assertNotIn('kx-order-detail-header', listing.text)
        self.assertIn('<th>Status</th>', listing.text)
        self.assertIn('text-end">Actions', listing.text)

    def test_shipments_list_posts_request_pickup_without_404(self):
        self.authenticate(self.portal_login, self.portal_login)
        order = self._create_own_network_order()
        shipment = order.shipment_ids
        listing = self.url_open('/my/shipments')
        self.assertEqual(listing.status_code, 200)
        self.assertIn('action="/my/shipments/request_pickup"', listing.text)
        self.assertIn('kx-submit-once', listing.text)
        self.assertIn('Requesting pickup...', listing.text)
        self.assertIn('name="shipment_id"', listing.text)
        self.assertIn('value="%s"' % shipment.id, listing.text)
        self.assertIn('will be deducted from your wallet.', listing.text)
        self.assertIn('Request pickup for AWB %s?' % shipment.name, listing.text)
        self.assertNotIn('/my/shipments/%s/print' % shipment.id, listing.text)

        get_legacy = self._print_redirect(
            '/my/shipments/%s/pickup' % shipment.id)
        self.assertIn(get_legacy.status_code, (301, 302, 303, 307))
        self.assertIn(
            '/my/orders/%s' % order.id,
            get_legacy.headers.get('Location', ''),
        )

        get_form = self._print_redirect('/my/shipments/request_pickup')
        self.assertIn(get_form.status_code, (301, 302, 303, 307))
        self.assertIn('/my/shipments', get_form.headers.get('Location', ''))
        self.assertNotEqual(get_form.status_code, 404)

        csrf = self._csrf(listing.text)
        opening = self.wallet.balance
        charge = order.total_charges
        pickup = self.url_open('/my/shipments/request_pickup', data={
            'csrf_token': csrf,
            'shipment_id': str(shipment.id),
        })
        self.assertEqual(pickup.status_code, 200)
        self.assertNotIn("couldn't find the page", pickup.text.lower())
        self.assertIn('/my/shipments', pickup.url)
        self.env.invalidate_all()
        self.assertEqual(order.state, 'pickup_requested')
        self.assertEqual(shipment.state, 'pickup_requested')
        self.wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.wallet.balance, opening - charge, places=2)

        booked = self.url_open('/my/shipments')
        self.assertIn('/my/shipments/%s/print' % shipment.id, booked.text)
        self.assertNotIn('action="/my/shipments/request_pickup"', booked.text)
        self.assertNotIn('Request Pickup', booked.text)

        second = self.url_open('/my/shipments/request_pickup', data={
            'csrf_token': csrf,
            'shipment_id': str(shipment.id),
        })
        self.assertEqual(second.status_code, 200)
        self.env.invalidate_all()
        self.wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.wallet.balance, opening - charge, places=2)
        self.assertEqual(order.state, 'pickup_requested')

        get_after = self._print_redirect(
            '/my/shipments/%s/pickup' % shipment.id)
        self.assertIn(get_after.status_code, (301, 302, 303, 307))
        self.assertIn('/my/shipments', get_after.headers.get('Location', ''))
