"""Seller portal Orders list: print the ticked orders together."""

from odoo.tests import HttpCase, tagged

from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin

ARTICLE = 'EA123456789IN'


@tagged('post_install', '-at_install')
class TestPortalOrderBulkPrint(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        portal_group = cls.env.ref('base.group_portal')

        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Bulk Print Seller',
            'zip': '682001',
            'phone': '9400662693',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.login = 'kx_bulk_print'
        cls.env['res.users'].create({
            'name': 'Bulk Print Seller',
            'login': cls.login,
            'password': cls.login,
            'partner_id': cls.seller.partner_id.id,
            'group_ids': [(6, 0, [portal_group.id])],
        })

        cls.other = cls.env['logistics.seller'].create({
            'name': 'Bulk Print Other Seller',
            'zip': '682001',
            'phone': '9400662694',
        })
        cls.other.write({'fulfilment_method': 'own_network'})

        cls.ip_seller = cls.env['logistics.seller'].create({
            'name': 'Bulk Print IP Seller',
            'zip': '682001',
            'phone': '9400662695',
        })
        cls.ip_seller.write({'fulfilment_method': 'indiapost'})
        cls.ip_login = 'kx_bulk_print_ip'
        cls.env['res.users'].create({
            'name': 'Bulk Print IP Seller',
            'login': cls.ip_login,
            'password': cls.ip_login,
            'partner_id': cls.ip_seller.partner_id.id,
            'group_ids': [(6, 0, [portal_group.id])],
        })

    def _shipment(self, seller, state='pickup_requested', **overrides):
        order = self.env['logistics.order'].create({'seller_id': seller.id})
        vals = {
            'order_id': order.id,
            'seller_id': seller.id,
            'shipping_to_name': 'Bulk Print Customer',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'shipping_to_mobile': '9876543210',
            'item_description': 'Bulk print article',
            'total_weight': 1.0,
        }
        vals.update(overrides)
        shipment = self.env['logistics.shipment'].create(vals)
        if state != 'order_added':
            shipment.sudo().with_context(
                allow_shipment_state_write=True,
            ).write({'state': state})
        order.invalidate_recordset(['state'])
        return shipment

    def _print(self, path):
        return self.url_open(path, allow_redirects=False)

    def test_orders_list_has_select_column_and_disabled_print_selected(self):
        shipment = self._shipment(self.seller)
        self.authenticate(self.login, self.login)
        listing = self.url_open('/my/orders')
        self.assertEqual(listing.status_code, 200)
        self.assertIn('id="kx-order-select-all"', listing.text)
        self.assertIn('class="kx-order-select"', listing.text)
        self.assertIn('value="%s"' % shipment.order_id.id, listing.text)
        self.assertIn('id="kx-print-selected"', listing.text)
        self.assertIn('Print Selected', listing.text)
        self.assertIn('disabled="disabled"', listing.text)
        self.assertIn('/my/orders/%s/print' % shipment.order_id.id, listing.text)
        self.assertIn('kxPrintLabelModal', listing.text)
        self.assertIn('Add Order', listing.text)
        self.assertIn('Bulk Upload Order', listing.text)

    def test_print_selected_redirects_to_the_same_awb_report(self):
        first = self._shipment(self.seller)
        second = self._shipment(self.seller)
        self.authenticate(self.login, self.login)
        response = self._print(
            '/my/orders/print?orders=%s,%s&paper=100x150'
            % (first.order_id.id, second.order_id.id)
        )
        self.assertIn(response.status_code, (301, 302, 303, 307))
        location = response.headers.get('Location', '')
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment_100x150/',
            location,
        )
        self.assertIn(str(first.id), location)
        self.assertIn(str(second.id), location)

        a4 = self._print(
            '/my/orders/print?orders=%s&paper=a4' % first.order_id.id)
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment/',
            a4.headers.get('Location', ''),
        )
        self.assertNotIn('100x150', a4.headers.get('Location', ''))

    def test_print_selected_ignores_another_sellers_order(self):
        mine = self._shipment(self.seller)
        theirs = self._shipment(self.other)
        self.authenticate(self.login, self.login)
        response = self._print(
            '/my/orders/print?orders=%s,%s&paper=a4'
            % (mine.order_id.id, theirs.order_id.id)
        )
        location = response.headers.get('Location', '')
        self.assertIn('/report/pdf/', location)
        self.assertIn(str(mine.id), location)
        self.assertNotIn(str(theirs.id), location)

    def test_print_selected_skips_draft_and_warns(self):
        ready = self._shipment(self.seller)
        draft = self._shipment(self.seller, state='order_added')
        self.assertEqual(draft.order_id.state, 'draft')
        self.authenticate(self.login, self.login)
        response = self._print(
            '/my/orders/print?orders=%s,%s&paper=a4'
            % (ready.order_id.id, draft.order_id.id)
        )
        location = response.headers.get('Location', '')
        self.assertIn('/report/pdf/', location)
        self.assertIn(str(ready.id), location)
        self.assertNotIn(str(draft.id), location)

        listing = self.url_open('/my/orders')
        self.assertIn('Skipped 1 order(s)', listing.text)
        self.assertIn('alert-warning', listing.text)

    def test_print_selected_with_nothing_printable_returns_to_orders(self):
        draft = self._shipment(self.seller, state='order_added')
        cancelled = self._shipment(self.seller, state='cancelled')
        self.authenticate(self.login, self.login)
        response = self._print(
            '/my/orders/print?orders=%s,%s'
            % (draft.order_id.id, cancelled.order_id.id)
        )
        self.assertIn(response.status_code, (301, 302, 303, 307))
        location = response.headers.get('Location', '')
        self.assertIn('/my/orders', location)
        self.assertNotIn('/report/pdf', location)
        self.assertIn('kx_bulk_print_error', response.headers.get('Set-Cookie', ''))

        listing = self.url_open('/my/orders')
        self.assertIn('None of the selected orders can be printed', listing.text)

    def test_print_selected_skips_indiapost_order_still_waiting_for_arn(self):
        pending = self._shipment(self.ip_seller)
        self.assertEqual(pending.order_id.portal_awb_print_state(), 'pending')
        ready = self._shipment(self.ip_seller)
        ready.sudo().write({'indiapost_article_number': ARTICLE})
        self.assertEqual(ready.order_id.portal_awb_print_state(), 'ready')

        self.authenticate(self.ip_login, self.ip_login)
        response = self._print(
            '/my/orders/print?orders=%s,%s&paper=a4'
            % (pending.order_id.id, ready.order_id.id)
        )
        location = response.headers.get('Location', '')
        self.assertIn('/report/pdf/', location)
        self.assertIn(str(ready.id), location)
        self.assertNotIn(str(pending.id), location)

        listing = self.url_open('/my/orders')
        self.assertIn('Skipped 1 order(s)', listing.text)

    def test_print_selected_requires_a_seller_login(self):
        response = self._print('/my/orders/print?orders=1')
        self.assertIn(response.status_code, (301, 302, 303, 307))
        self.assertIn('/web/login', response.headers.get('Location', ''))
