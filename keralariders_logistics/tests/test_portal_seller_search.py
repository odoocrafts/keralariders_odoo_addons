"""Seller portal search on shipments and orders.

One box matches the AWB or order reference, the recipient or sender name,
and the phone, including a number typed with spaces or a +91 prefix.
Another seller's parcels never appear.
"""

from odoo.tests import HttpCase, tagged

from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin


@tagged('post_install', '-at_install')
class TestPortalSellerSearch(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Portal Search Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.other = cls.env['logistics.seller'].create({
            'name': 'Portal Search Other',
            'zip': '682001',
        })
        cls.other.write({'fulfilment_method': 'own_network'})
        cls.portal_login = 'kx_portal_search'
        cls.env['res.users'].create({
            'name': 'Portal Search User',
            'login': cls.portal_login,
            'password': cls.portal_login,
            'partner_id': cls.seller.partner_id.id,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

    def _shipment(self, seller, customer, phone):
        order = self.env['logistics.order'].create({'seller_id': seller.id})
        shipment = self.env['logistics.shipment'].create({
            'order_id': order.id,
            'seller_id': seller.id,
            'shipping_to_name': customer,
            'shipping_to_address': '12 Test Road',
            'shipping_to_zip': '695001',
            'shipping_to_mobile': phone,
            'item_description': 'Toys',
            'total_weight': 1.0,
            'state': 'order_added',
        })
        return order, shipment

    def test_search_matches_name_or_phone_and_stays_on_this_seller(self):
        order, shipment = self._shipment(self.seller, 'Aiden Joy', '9645440598')
        _other_order, other = self._shipment(self.seller, 'Joseph K', '8921552772')
        _foreign_order, foreign = self._shipment(
            self.other, 'Aiden Joy', '9645440598')
        self.authenticate(self.portal_login, self.portal_login)

        listing = self.url_open('/my/shipments')
        self.assertEqual(listing.status_code, 200)
        self.assertIn('name="search"', listing.text)
        self.assertIn('Name or phone number', listing.text)

        by_name = self.url_open('/my/shipments?search=Aiden')
        self.assertIn(shipment.name, by_name.text)
        self.assertNotIn(other.name, by_name.text)
        self.assertNotIn(foreign.name, by_name.text)

        by_phone = self.url_open('/my/shipments?search=%2B91%2096454%2040598')
        self.assertIn(shipment.name, by_phone.text)
        self.assertNotIn(other.name, by_phone.text)

        orders = self.url_open('/my/orders?search=8921552772')
        self.assertIn(other.order_id.name, orders.text)
        self.assertNotIn(order.name, orders.text)
        self.assertNotIn(foreign.order_id.name, orders.text)

        missed = self.url_open('/my/shipments?search=nobody-here')
        self.assertIn('No shipments match', missed.text)
        self.assertNotIn(shipment.name, missed.text)
