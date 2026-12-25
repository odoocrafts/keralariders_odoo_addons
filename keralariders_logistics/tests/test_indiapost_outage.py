"""India Post outage: drafts stay open, confirm does not debit.

The availability probe is mocked. These tests never call India Post.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.keralariders_logistics.models import indiapost_common as ipc
from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin


DOWN = {
    'down': True,
    'reason': 'public site HTTP 503',
    'checked_at': 0.0,
    'public_down': True,
    'api_down': False,
}
UP = {
    'down': False,
    'reason': '',
    'checked_at': 0.0,
    'public_down': False,
    'api_down': False,
}


@tagged('post_install', '-at_install')
class TestIndiapostOutage(IndiapostHermeticMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.ip_seller = cls.env['logistics.seller'].create({
            'name': 'Outage IP Seller',
            'zip': '682001',
            'phone': '9400662693',
            'street': 'Kochi Head Office',
        })
        cls.ip_seller.write({'fulfilment_method': 'indiapost'})
        cls.own_seller = cls.env['logistics.seller'].create({
            'name': 'Outage Hub Seller',
            'zip': '682001',
            'phone': '9400662693',
            'street': 'Kochi Head Office',
        })
        cls.own_seller.write({'fulfilment_method': 'own_network'})
        cls.ip_wallet = cls.ip_seller.wallet_ids[0]
        cls.own_wallet = cls.own_seller.wallet_ids[0]

    def setUp(self):
        super().setUp()
        self.env['logistics.wallet.transaction'].create({
            'wallet_id': self.ip_wallet.id,
            'amount': 5000.0,
            'reference': 'Test top-up',
        })
        self.ip_wallet.invalidate_recordset(['balance'])
        self.env['logistics.wallet.transaction'].create({
            'wallet_id': self.own_wallet.id,
            'amount': 5000.0,
            'reference': 'Test top-up',
        })
        self.own_wallet.invalidate_recordset(['balance'])

    def _patch_status(self, down):
        return patch.object(
            self.registry['logistics.indiapost.client'],
            '_ip_service_status',
            return_value=DOWN if down else UP,
        )

    def _new_order(self, seller, **overrides):
        order = self.env['logistics.order'].create({'seller_id': seller.id})
        vals = {
            'order_id': order.id,
            'seller_id': seller.id,
            'shipping_to_name': 'Outage Customer',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'shipping_to_mobile': '9876543210',
            'item_description': 'Test article',
            'total_weight': 1.5,
            'length_cm': 30,
            'breadth_cm': 20,
            'height_cm': 15,
        }
        vals.update(overrides)
        shipment = self.env['logistics.shipment'].create(vals)
        return order, shipment

    def _store_quote(self, shipment, total=118.0, base=100.0, tax=18.0):
        shipment.write({
            'indiapost_base_tariff': base,
            'indiapost_vas_charges': 0.0,
            'indiapost_tax_amount': tax,
            'indiapost_total_tariff': total,
            'indiapost_quoted_weight_g': ipc.band_weight(
                ipc.kg_to_grams(shipment.total_weight)),
            'indiapost_tariff_quoted_on': fields.Datetime.now(),
            'indiapost_quote_signature': shipment._ip_quote_signature(),
        })

    def test_indiapost_pickup_is_refused_while_down_without_a_debit(self):
        order, shipment = self._new_order(self.ip_seller)
        self._store_quote(shipment)
        opening = self.ip_wallet.balance

        with self._patch_status(down=True):
            with self.assertRaises(UserError) as err:
                order.action_request_pickup()

        self.assertIn('wallet has not been charged', str(err.exception))
        self.assertEqual(order.state, 'draft')
        self.assertEqual(shipment.state, 'order_added')
        self.assertFalse(shipment.wallet_transaction_id)
        self.assertEqual(
            self.env['logistics.wallet.transaction'].search_count([
                ('shipment_id', '=', shipment.id),
                ('amount', '<', 0),
            ]),
            0,
        )
        self.ip_wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.ip_wallet.balance, opening, places=2)

    def test_indiapost_pickup_succeeds_while_up(self):
        order, shipment = self._new_order(self.ip_seller)
        self._store_quote(shipment)
        opening = self.ip_wallet.balance

        with self._patch_status(down=False), self._ip_patch_call():
            order.action_request_pickup()

        self.assertEqual(shipment.state, 'pickup_requested')
        self.assertTrue(shipment.wallet_transaction_id)
        self.ip_wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.ip_wallet.balance, opening - 118.0, places=2)

    def test_own_network_pickup_is_not_blocked_while_indiapost_is_down(self):
        order, shipment = self._new_order(self.own_seller)
        self.assertEqual(shipment.fulfilment_method, 'own_network')

        with self._patch_status(down=True), self._ip_patch_call() as mocked:
            order.action_request_pickup()

        mocked.assert_not_called()
        self.assertEqual(shipment.state, 'pickup_requested')
        self.assertTrue(shipment.wallet_transaction_id)

    def _probe_get(self, public_status, api_status):
        def fake_get(url, **kwargs):
            if 'www.indiapost.gov.in' in url:
                return SimpleNamespace(status_code=public_status)
            return SimpleNamespace(status_code=api_status)
        return fake_get

    def test_public_site_503_marks_india_post_down_even_if_the_api_answers(self):
        Client = self.env['logistics.indiapost.client']
        with patch.object(
            self.registry['logistics.indiapost.client'],
            '_ip_availability_probes_enabled',
            return_value=True,
        ), patch(
            'odoo.addons.keralariders_logistics.models.indiapost_client.requests.get',
            side_effect=self._probe_get(503, 404),
        ):
            status = Client._ip_probe_availability()
        self.assertTrue(status['down'])
        self.assertTrue(status['public_down'])
        self.assertFalse(status['api_down'])
        self.assertIn('HTTP 503', status['reason'])

    def test_booking_api_404_counts_as_up_when_the_public_site_answers(self):
        Client = self.env['logistics.indiapost.client']
        with patch.object(
            self.registry['logistics.indiapost.client'],
            '_ip_availability_probes_enabled',
            return_value=True,
        ), patch(
            'odoo.addons.keralariders_logistics.models.indiapost_client.requests.get',
            side_effect=self._probe_get(200, 404),
        ):
            status = Client._ip_probe_availability()
        self.assertFalse(status['down'])
        self.assertFalse(status['public_down'])
        self.assertFalse(status['api_down'])

    def test_manual_book_is_refused_while_down(self):
        _order, shipment = self._new_order(self.ip_seller)
        self._store_quote(shipment)
        shipment.sudo().with_context(allow_shipment_state_write=True).write({
            'state': 'pickup_requested',
        })

        with self._patch_status(down=True):
            with self.assertRaises(UserError) as err:
                shipment.action_indiapost_book()

        self.assertIn('unavailable', str(err.exception).lower())
        self.assertFalse(shipment.indiapost_article_number)


@tagged('post_install', '-at_install')
class TestIndiapostOutageSellerApi(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Outage API Seller',
            'zip': '682001',
            'phone': '9400662693',
            'street': 'Kochi Head Office',
        })
        cls.seller.write({'fulfilment_method': 'indiapost'})
        cls.wallet = cls.seller.wallet_ids[0]
        cls.credential, cls.api_secret = cls.env[
            'logistics.seller.api.credential'
        ].generate_for_seller(cls.seller)
        cls.api_key = cls.credential.api_key

    def setUp(self):
        super().setUp()
        self.env['logistics.wallet.transaction'].create({
            'wallet_id': self.wallet.id,
            'amount': 5000.0,
            'reference': 'API test top-up',
        })
        self.wallet.invalidate_recordset(['balance'])

    def _headers(self):
        return {
            'Content-Type': 'application/json',
            'X-Api-Key': self.api_key,
            'X-Api-Secret': self.api_secret,
        }

    def _post(self, path, payload):
        return self.url_open(
            path,
            data=json.dumps(payload).encode(),
            headers=self._headers(),
        )

    def test_create_with_book_keeps_the_draft_and_does_not_debit_while_down(self):
        opening = self.wallet.balance
        payload = {
            'customer_name': 'API Customer',
            'customer_phone': '9876543210',
            'customer_address': '12 Test Road, Test Nagar',
            'destination_pincode': '695001',
            'weight_kg': 1.5,
            'length_cm': 30,
            'breadth_cm': 20,
            'height_cm': 15,
            'item_description': 'API parcel',
            'payment_type': 'prepaid',
            'book': True,
        }
        with patch.object(
            self.registry['logistics.indiapost.client'],
            '_ip_service_status',
            return_value=DOWN,
        ):
            response = self._post('/api/v1/seller/shipments', payload)

        self.assertEqual(response.status_code, 201, response.text)
        body = json.loads(response.text)
        self.assertTrue(body['ok'])
        data = body['data']
        self.assertFalse(data['booked'])
        self.assertFalse(data['wallet_debited'])
        self.assertIn('wallet has not been charged', data.get('message') or '')

        self.env.invalidate_all()
        shipment = self.env['logistics.shipment'].search([
            ('name', '=', data['awb']),
            ('seller_id', '=', self.seller.id),
        ], limit=1)
        self.assertTrue(shipment)
        self.assertEqual(shipment.state, 'order_added')
        self.assertEqual(shipment.order_id.state, 'draft')
        self.assertFalse(shipment.wallet_transaction_id)
        self.wallet.invalidate_recordset(['balance'])
        self.assertAlmostEqual(self.wallet.balance, opening, places=2)

        with patch.object(
            self.registry['logistics.indiapost.client'],
            '_ip_service_status',
            return_value=DOWN,
        ):
            pickup = self._post(
                '/api/v1/seller/shipments/%s/pickup' % shipment.name, {},
            )
        self.assertEqual(pickup.status_code, 503, pickup.text)
        pickup_body = json.loads(pickup.text)
        self.assertFalse(pickup_body['ok'])
        self.assertIn(
            'wallet has not been charged',
            pickup_body['error']['message'],
        )
        self.env.invalidate_all()
        shipment.invalidate_recordset()
        self.assertFalse(shipment.wallet_transaction_id)
        self.assertEqual(shipment.order_id.state, 'draft')
