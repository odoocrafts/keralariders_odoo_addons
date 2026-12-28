"""Paste a WhatsApp order message into the seller portal.

The copy button and the parser share ``WHATSAPP_ORDER_TEMPLATE``. Bulk create
reuses the draft shipment path: Order Added, no pickup, no wallet debit.
A block that fails to parse is reported and does not cancel the others.
"""

import html
import json
import re

from odoo import fields
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.keralariders_logistics.models.whatsapp_order_paste import (
    WHATSAPP_ORDER_TEMPLATE,
    parse_whatsapp_orders,
)
from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin


def _ok_posts(text):
    return [block['post'] for block in parse_whatsapp_orders(text) if block['ok']]


# The copy button no longer uses this. It stays so an old labeled paste still parses.
_LABELED_MESSAGE = (
    "Name: Customer Name\n"
    "Mobile: 9800000000\n"
    "Address: House name, Street, Area\n"
    "Pincode: 682001\n"
    "Weight g: 500\n"
    "Length cm: 10\n"
    "Breadth cm: 10\n"
    "Height cm: 10\n"
    "Payment: Prepaid\n"
    "COD amount: 0\n"
    "Item: Sample item"
)


@tagged('post_install', '-at_install')
class TestWhatsappOrderPaste(TransactionCase):

    def test_one_valid_message_extracts_the_form_fields(self):
        self.assertEqual(
            WHATSAPP_ORDER_TEMPLATE,
            "Customer Name\n"
            "9800000000\n"
            "House name, Street, Area\n"
            "682001\n"
            "COD\n"
            "500\n"
            "Sample item\n"
            "500\n"
            "10x10x10",
        )
        blocks = parse_whatsapp_orders(WHATSAPP_ORDER_TEMPLATE)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]['ok'], blocks[0]['reason'])
        post = blocks[0]['post']
        self.assertEqual(post['shipping_to_name'], 'Customer Name')
        self.assertEqual(post['shipping_to_mobile'], '9800000000')
        self.assertEqual(
            post['shipping_to_address'],
            'House name, Street, Area',
        )
        self.assertEqual(post['shipping_to_zip'], '682001')
        self.assertEqual(post['total_weight'], '0.5')
        self.assertEqual(post['length_cm'], '10')
        self.assertEqual(post['breadth_cm'], '10')
        self.assertEqual(post['height_cm'], '10')
        self.assertEqual(post['order_payment_type'], 'cod')
        self.assertEqual(post['total_order_value'], '500')
        self.assertEqual(post['item_description'], 'Sample item')
        self.assertNotIn('shipping_to_state_name', post)
        self.assertNotIn('indiapost_article_type', post)
        self.assertNotIn('sale_point', post)

    def test_old_labeled_message_still_parses(self):
        blocks = parse_whatsapp_orders(_LABELED_MESSAGE)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]['ok'], blocks[0]['reason'])
        post = blocks[0]['post']
        self.assertEqual(post['shipping_to_name'], 'Customer Name')
        self.assertEqual(post['shipping_to_mobile'], '9800000000')
        self.assertEqual(post['shipping_to_address'], 'House name, Street, Area')
        self.assertEqual(post['shipping_to_zip'], '682001')
        self.assertEqual(post['total_weight'], '0.5')
        self.assertEqual(post['length_cm'], '10')
        self.assertEqual(post['breadth_cm'], '10')
        self.assertEqual(post['height_cm'], '10')
        self.assertEqual(post['order_payment_type'], 'prepaid')
        self.assertEqual(post['total_order_value'], '0')
        self.assertEqual(post['item_description'], 'Sample item')
        self.assertNotIn('sale_point', post)

    def test_labeled_sale_point_is_optional(self):
        text = _LABELED_MESSAGE + "\nSale point: Shop Two"
        post = _ok_posts(text)[0]
        self.assertEqual(post['sale_point'], 'Shop Two')
        self.assertEqual(post['shipping_to_name'], 'Customer Name')

    def test_label_case_and_separator_still_parse(self):
        text = (
            "name - Customer Name\n"
            "MOBILE: 9800000000\n"
            "Address: House name\n"
            "Street, Area\n"
            "Pin code : 682001\n"
            "weight g: 500\n"
            "Item - Sample item"
        )
        post = _ok_posts(text)[0]
        self.assertEqual(post['shipping_to_name'], 'Customer Name')
        self.assertEqual(post['shipping_to_mobile'], '9800000000')
        self.assertEqual(
            post['shipping_to_address'],
            'House name Street, Area',
        )
        self.assertEqual(post['shipping_to_zip'], '682001')
        self.assertEqual(post['total_weight'], '0.5')
        self.assertEqual(post['item_description'], 'Sample item')
        self.assertEqual(post['order_payment_type'], 'prepaid')

    def test_blank_line_splits_two_messages(self):
        text = (
            WHATSAPP_ORDER_TEMPLATE
            + "\n\n"
            + WHATSAPP_ORDER_TEMPLATE.replace('Customer Name', 'Second Customer')
        )
        blocks = parse_whatsapp_orders(text)
        self.assertEqual(len(blocks), 2)
        self.assertTrue(all(block['ok'] for block in blocks))
        self.assertEqual(
            [block['post']['shipping_to_name'] for block in blocks],
            ['Customer Name', 'Second Customer'],
        )

    def test_rule_line_splits_two_messages(self):
        text = (
            WHATSAPP_ORDER_TEMPLATE
            + "\n---\n"
            + WHATSAPP_ORDER_TEMPLATE.replace('Customer Name', 'Second Customer')
        )
        blocks = parse_whatsapp_orders(text)
        self.assertEqual(len(blocks), 2)
        self.assertTrue(all(block['ok'] for block in blocks))
        self.assertEqual(blocks[1]['post']['shipping_to_name'], 'Second Customer')

    def test_missing_mobile_is_reported_and_not_ok(self):
        bad = WHATSAPP_ORDER_TEMPLATE.replace('9800000000', '-').replace(
            'Customer Name', 'No Phone',
        )
        blocks = parse_whatsapp_orders(
            WHATSAPP_ORDER_TEMPLATE + '\n\n' + bad,
        )
        self.assertEqual(len(blocks), 2)
        self.assertTrue(blocks[0]['ok'], blocks[0]['reason'])
        self.assertFalse(blocks[1]['ok'])
        self.assertIn('Mobile', blocks[1]['reason'])
        self.assertNotIn('shipping_to_mobile', blocks[1]['post'])
        self.assertEqual(blocks[0]['post']['shipping_to_name'], 'Customer Name')

    def test_missing_pincode_is_reported_and_not_ok(self):
        bad = WHATSAPP_ORDER_TEMPLATE.replace('682001', '------').replace(
            'Customer Name', 'No Pin',
        )
        blocks = parse_whatsapp_orders(
            WHATSAPP_ORDER_TEMPLATE + '\n\n' + bad,
        )
        self.assertEqual(len(blocks), 2)
        self.assertTrue(blocks[0]['ok'], blocks[0]['reason'])
        self.assertFalse(blocks[1]['ok'])
        self.assertIn('Pincode', blocks[1]['reason'])
        self.assertNotIn('shipping_to_zip', blocks[1]['post'])
        self.assertEqual(blocks[0]['post']['shipping_to_mobile'], '9800000000')

    def test_a_bad_block_does_not_drop_a_good_one(self):
        text = (
            WHATSAPP_ORDER_TEMPLATE
            + "\n---\n"
            + "Name: No Phone\nAddress: 1 Road\nPincode: 695001\n"
            + "Weight g: 500\nItem: Hat\n"
        )
        blocks = parse_whatsapp_orders(text)
        self.assertEqual(len(blocks), 2)
        self.assertTrue(blocks[0]['ok'])
        self.assertFalse(blocks[1]['ok'])
        self.assertIn('Mobile', blocks[1]['reason'])

    def test_payment_cod_and_prepaid_are_recognized(self):
        prepaid = _ok_posts(
            _LABELED_MESSAGE.replace('Payment: Prepaid', 'PAYMENT: PREPAID')
        )[0]
        self.assertEqual(prepaid['order_payment_type'], 'prepaid')

        cod_text = _LABELED_MESSAGE.replace(
            'Payment: Prepaid', 'Payment: COD',
        ).replace('COD amount: 0', 'COD amount: 1500')
        cod = _ok_posts(cod_text)[0]
        self.assertEqual(cod['order_payment_type'], 'cod')
        self.assertEqual(cod['total_order_value'], '1500')

        words = _ok_posts(
            _LABELED_MESSAGE.replace(
                'Payment: Prepaid', 'Payment - cash on delivery',
            ).replace('COD amount: 0', 'COD amount: 250')
        )[0]
        self.assertEqual(words['order_payment_type'], 'cod')
        self.assertEqual(words['total_order_value'], '250')

        missing_amount = parse_whatsapp_orders(
            _LABELED_MESSAGE.replace('Payment: Prepaid', 'Payment: COD').replace(
                'COD amount: 0\n', '',
            )
        )
        self.assertFalse(missing_amount[0]['ok'])
        self.assertIn('COD amount', missing_amount[0]['reason'])

        line_cod = _ok_posts(WHATSAPP_ORDER_TEMPLATE.replace('\nCOD\n', '\ncod\n'))[0]
        self.assertEqual(line_cod['order_payment_type'], 'cod')
        self.assertEqual(line_cod['total_order_value'], '500')

        line_prepaid = _ok_posts(
            WHATSAPP_ORDER_TEMPLATE.replace('\nCOD\n', '\nPrepaid\n')
        )[0]
        self.assertEqual(line_prepaid['order_payment_type'], 'prepaid')
        self.assertEqual(line_prepaid['total_order_value'], '0')

        for size in ('15x10x10', '15X10X10', '15×10×10', '15 x 10 x 10'):
            sized = _ok_posts(WHATSAPP_ORDER_TEMPLATE.replace('10x10x10', size))[0]
            self.assertEqual(sized['length_cm'], '15', size)
            self.assertEqual(sized['breadth_cm'], '10', size)
            self.assertEqual(sized['height_cm'], '10', size)


@tagged('post_install', '-at_install')
class TestPortalWhatsappOrders(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'WhatsApp Order Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.wallet = cls.seller.wallet_ids[0]
        cls.portal_login = 'kx_wa_order'
        cls.env['res.users'].create({
            'name': 'WhatsApp Order Portal',
            'login': cls.portal_login,
            'password': cls.portal_login,
            'partner_id': cls.seller.partner_id.id,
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

    def _csrf(self, html_text):
        match = re.search(r'name="csrf_token"[^>]*\bvalue="([^"]*)"', html_text)
        self.assertTrue(match, 'no csrf_token in the rendered page')
        return match.group(1)

    def _hidden_value(self, html_text, name):
        match = re.search(
            r'name="%s"[^>]*\bvalue="([^"]*)"' % re.escape(name), html_text)
        self.assertTrue(match, 'no %s in the rendered page' % name)
        return match.group(1)

    def _orders_of(self):
        return self.env['logistics.order'].search([
            ('seller_id', '=', self.seller.id),
        ])

    def _template_text(self, page_html):
        match = re.search(
            r'\bkx-wa-copy\b[^>]*\bdata-template="([^"]*)"',
            page_html,
            re.DOTALL,
        )
        self.assertTrue(match, 'copy button data-template missing')
        return html.unescape(match.group(1))

    def _assert_whatsapp_controls(self, page_html):
        self.assertIn('Copy WhatsApp template', page_html)
        self.assertIn('Paste from WhatsApp', page_html)
        self.assertIn(
            'One field per line: name, mobile, address, pincode, COD or Prepaid, '
            'COD amount, item, weight in grams, size as LxBxH.',
            page_html,
        )
        self.assertIn('class="kx-wa-paste-panel d-none mt-3"', page_html)
        self.assertNotIn('kx-wa-template-text', page_html)
        self.assertEqual(self._template_text(page_html), WHATSAPP_ORDER_TEMPLATE)
        copy_tag = re.search(r'<button\b[^>]*\bkx-wa-copy\b[^>]*>', page_html)
        self.assertTrue(copy_tag, 'copy button missing')
        self.assertIn('type="button"', copy_tag.group(0))

    def test_add_order_and_bulk_pages_offer_the_same_template(self):
        self.authenticate(self.portal_login, self.portal_login)
        manual = self.url_open('/my/orders/manual')
        self.assertEqual(manual.status_code, 200)
        self._assert_whatsapp_controls(manual.text)
        self.assertIn('id="kx_wa_paste"', manual.text)
        self.assertIn('id="kx_wa_single"', manual.text)
        self.assertIn('Create Order', manual.text)
        self.assertIn('name="shipping_to_name"', manual.text)

        bulk = self.url_open('/my/orders/new')
        self.assertEqual(bulk.status_code, 200)
        self._assert_whatsapp_controls(bulk.text)
        self.assertIn('name="excel_file"', bulk.text)
        self.assertIn('Download Excel Template', bulk.text)
        self.assertIn('id="kx_wa_bulk_form"', bulk.text)
        self.assertIn('name="whatsapp_create_token"', bulk.text)
        self.assertIn('---', bulk.text)
        self.assertIn('id="kx_wa_one_order_form"', manual.text)
        self.assertIn('name="whatsapp_one_order_token"', manual.text)
        self.assertIn('Create one order with all shipments', manual.text)

    def test_two_messages_create_two_drafts_and_skip_the_bad_block(self):
        self.authenticate(self.portal_login, self.portal_login)
        opening = self.wallet.balance
        form = self.url_open('/my/orders/new')
        message = "\n".join([
            "First Customer",
            "9876543210",
            "12 Test Road",
            "695001",
            "Prepaid",
            "0",
            "Clothes",
            "500",
            "20x15x10",
            "",
            "Second Customer",
            "9876543211",
            "13 Test Road",
            "695014",
            "COD",
            "250",
            "Books",
            "1500",
            "20x15x10",
            "",
            "Broken Customer",
            "-",
            "14 Test Road",
            "695001",
            "Prepaid",
            "0",
            "Hat",
            "500",
            "10x10x10",
        ])
        preview = self.url_open('/my/orders/whatsapp_preview', data={
            'csrf_token': self._csrf(form.text),
            'message': message,
        })
        self.assertEqual(preview.status_code, 200)
        payload = json.loads(preview.text)
        self.assertEqual(payload['ok_count'], 2)
        self.assertEqual(payload['fail_count'], 1)
        self.assertIn('Mobile', payload['blocks'][2]['reason'])
        self.env.invalidate_all()
        self.assertFalse(self._orders_of(), 'preview must not create orders')

        created = self.url_open('/my/orders/whatsapp_create', data={
            'csrf_token': self._csrf(form.text),
            'whatsapp_create_token': self._hidden_value(
                form.text, 'whatsapp_create_token'),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'message': message,
        })
        self.assertEqual(created.status_code, 200)
        self.assertIn('Created 2 draft orders', created.text)
        self.assertIn('Mobile', created.text)

        self.env.invalidate_all()
        orders = self._orders_of()
        self.assertEqual(len(orders), 2)
        self.assertEqual(set(orders.mapped('state')), {'draft'})
        shipments = orders.mapped('shipment_ids')
        self.assertEqual(len(shipments), 2)
        self.assertEqual(set(shipments.mapped('state')), {'order_added'})
        self.assertEqual(set(shipments.mapped('fulfilment_method')), {'own_network'})
        by_name = {shipment.shipping_to_name: shipment for shipment in shipments}
        self.assertEqual(set(by_name), {'First Customer', 'Second Customer'})
        self.assertNotIn('Broken Customer', by_name)
        self.assertEqual(by_name['First Customer'].total_weight, 0.5)
        self.assertEqual(by_name['First Customer'].order_payment_type, 'prepaid')
        self.assertEqual(by_name['First Customer'].shipping_to_zip, '695001')
        second = by_name['Second Customer']
        self.assertEqual(second.total_weight, 1.5)
        self.assertEqual(second.order_payment_type, 'cod')
        self.assertEqual(second.cod_amount, 250.0)
        self.assertEqual(second.total_order_value, 250.0)
        self.assertEqual(second.length_cm, 20.0)
        self.assertEqual(second.breadth_cm, 15.0)
        self.assertEqual(second.height_cm, 10.0)
        self.assertFalse(shipments.filtered('pickup_requested_on'))
        self.wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.wallet.balance, opening, places=2)
        self.assertFalse(self.env['logistics.wallet.transaction'].search([
            ('wallet_id', '=', self.wallet.id),
            ('shipment_id', 'in', shipments.ids),
        ]))

    def _two_good_and_one_bad_message(self):
        return "\n".join([
            "First Customer",
            "9876543210",
            "12 Test Road",
            "695001",
            "Prepaid",
            "0",
            "Clothes",
            "500",
            "20x15x10",
            "",
            "Second Customer",
            "9876543211",
            "13 Test Road",
            "695014",
            "COD",
            "250",
            "Books",
            "1500",
            "20x15x10",
            "",
            "Broken Customer",
            "-",
            "14 Test Road",
            "695001",
            "Prepaid",
            "0",
            "Hat",
            "500",
            "10x10x10",
        ])

    def _assert_draft_uncharged(self, order, opening, expected_names):
        self.assertEqual(order.state, 'draft')
        shipments = order.shipment_ids
        self.assertEqual(len(shipments), len(expected_names))
        self.assertEqual(set(shipments.mapped('state')), {'order_added'})
        self.assertEqual(set(shipments.mapped('shipping_to_name')), set(expected_names))
        self.assertFalse(shipments.filtered('pickup_requested_on'))
        self.wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.wallet.balance, opening, places=2)
        self.assertFalse(self.env['logistics.wallet.transaction'].search([
            ('wallet_id', '=', self.wallet.id),
            ('shipment_id', 'in', shipments.ids),
        ]))

    def test_several_messages_create_one_draft_order_with_those_shipments(self):
        self.authenticate(self.portal_login, self.portal_login)
        opening = self.wallet.balance
        form = self.url_open('/my/orders/manual')
        created = self.url_open('/my/orders/whatsapp_create_one', data={
            'csrf_token': self._csrf(form.text),
            'whatsapp_one_order_token': self._hidden_value(
                form.text, 'whatsapp_one_order_token'),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'message': self._two_good_and_one_bad_message(),
        })
        self.assertEqual(created.status_code, 200)
        self.assertIn('Created draft order', created.text)
        self.assertIn('with 2 shipments', created.text)
        self.assertIn('Mobile', created.text)
        self.assertIn('wallet was not charged', created.text)

        self.env.invalidate_all()
        orders = self._orders_of()
        self.assertEqual(len(orders), 1)
        self._assert_draft_uncharged(
            orders, opening, {'First Customer', 'Second Customer'},
        )
        by_name = {
            shipment.shipping_to_name: shipment
            for shipment in orders.shipment_ids
        }
        self.assertEqual(by_name['First Customer'].total_weight, 0.5)
        self.assertEqual(by_name['Second Customer'].order_payment_type, 'cod')
        self.assertEqual(by_name['Second Customer'].cod_amount, 250.0)

        replay = self.url_open('/my/orders/whatsapp_create_one', data={
            'csrf_token': self._csrf(form.text),
            'whatsapp_one_order_token': self._hidden_value(
                form.text, 'whatsapp_one_order_token'),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'message': self._two_good_and_one_bad_message(),
        })
        self.assertIn('already submitted', replay.text)
        self.env.invalidate_all()
        self.assertEqual(len(self._orders_of()), 1)

    def test_add_shipment_page_can_paste_several_messages_onto_the_draft(self):
        self.authenticate(self.portal_login, self.portal_login)
        opening = self.wallet.balance
        manual = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data={
            'csrf_token': self._csrf(manual.text),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'shipping_to_name': 'Existing Customer',
            'shipping_to_mobile': '9876543212',
            'shipping_to_address': '15 Test Road',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '1.0',
            'order_payment_type': 'prepaid',
        })
        self.env.invalidate_all()
        order = self._orders_of()
        self.assertEqual(len(order), 1)
        self.assertEqual(order.state, 'draft')

        page = self.url_open('/my/orders/%s/shipments/new' % order.id)
        self.assertEqual(page.status_code, 200)
        self._assert_whatsapp_controls(page.text)
        self.assertIn('id="kx_wa_add_shipments_form"', page.text)
        self.assertIn('name="whatsapp_add_shipments_token"', page.text)
        self.assertIn('Add all shipments to this order', page.text)

        added = self.url_open(
            '/my/orders/%s/shipments/whatsapp' % order.id,
            data={
                'csrf_token': self._csrf(page.text),
                'whatsapp_add_shipments_token': self._hidden_value(
                    page.text, 'whatsapp_add_shipments_token'),
                'message': self._two_good_and_one_bad_message(),
            },
        )
        self.assertEqual(added.status_code, 200)
        self.assertIn('Added 2 shipments', added.text)
        self.assertIn('Mobile', added.text)

        self.env.invalidate_all()
        self._assert_draft_uncharged(
            order, opening,
            {'Existing Customer', 'First Customer', 'Second Customer'},
        )

    def test_one_whatsapp_message_can_be_added_as_a_shipment(self):
        self.authenticate(self.portal_login, self.portal_login)
        opening = self.wallet.balance
        manual = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data={
            'csrf_token': self._csrf(manual.text),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'shipping_to_name': 'Existing Customer',
            'shipping_to_mobile': '9876543212',
            'shipping_to_address': '15 Test Road',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '1.0',
            'order_payment_type': 'prepaid',
        })
        self.env.invalidate_all()
        order = self._orders_of()
        page = self.url_open('/my/orders/%s/shipments/new' % order.id)
        added = self.url_open(
            '/my/orders/%s/shipments/whatsapp' % order.id,
            data={
                'csrf_token': self._csrf(page.text),
                'whatsapp_add_shipments_token': self._hidden_value(
                    page.text, 'whatsapp_add_shipments_token'),
                'message': WHATSAPP_ORDER_TEMPLATE,
            },
        )
        self.assertEqual(added.status_code, 200)
        self.assertIn('Added 1 shipment', added.text)
        self.env.invalidate_all()
        self._assert_draft_uncharged(
            order, opening, {'Existing Customer', 'Customer Name'},
        )

    def test_whatsapp_shipments_cannot_be_added_after_pickup(self):
        self.authenticate(self.portal_login, self.portal_login)
        manual = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data={
            'csrf_token': self._csrf(manual.text),
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
            'shipping_to_name': 'Existing Customer',
            'shipping_to_mobile': '9876543212',
            'shipping_to_address': '15 Test Road',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '1.0',
            'order_payment_type': 'prepaid',
        })
        self.env.invalidate_all()
        order = self._orders_of()
        detail = self.url_open('/my/orders/%s' % order.id)
        self.url_open('/my/orders/request_pickup', data={
            'csrf_token': self._csrf(detail.text),
            'order_id': str(order.id),
            'pickup_confirm_token': self._hidden_value(
                detail.text, 'pickup_confirm_token'),
        })
        self.env.invalidate_all()
        self.assertEqual(order.state, 'pickup_requested')
        before = len(order.shipment_ids)

        denied = self.url_open(
            '/my/orders/%s/shipments/whatsapp' % order.id,
            data={
                'csrf_token': self._csrf(detail.text),
                'whatsapp_add_shipments_token': 'unused',
                'message': WHATSAPP_ORDER_TEMPLATE,
            },
        )
        self.assertIn('still a draft', denied.text)
        self.env.invalidate_all()
        self.assertEqual(len(order.shipment_ids), before)
