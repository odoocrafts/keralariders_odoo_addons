"""Cancelled-by-India-Post shipments are polled again and can resume.

Hermetic: no India Post HTTP.
"""

import datetime
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.keralariders_logistics.tests.common import IndiapostHermeticMixin


@tagged('post_install', '-at_install')
class TestIndiapostCancelledRecheck(IndiapostHermeticMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'India Post Cancel Recheck Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'indiapost'})
        cls.Tracking = cls.env['logistics.indiapost.tracking']
        cls.Event = cls.env['logistics.shipment.event'].sudo()

    def _shipment(self, article, state='cancelled'):
        shipment = self.env['logistics.shipment'].create({
            'seller_id': self.seller.id,
            'shipping_to_name': 'Cancel Customer',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'shipping_to_mobile': '9876543210',
            'item_description': 'Cancel article',
            'total_weight': 0.4,
            'length_cm': 20,
            'breadth_cm': 15,
            'height_cm': 10,
        })
        shipment.sudo().with_context(allow_shipment_state_write=True).write({
            'fulfilment_method': 'indiapost',
            'indiapost_article_number': article,
            'state': state,
        })
        return shipment

    def _scan_event(self, shipment, code, when):
        stamp = when.strftime('%Y%m%d%H%M%S')
        return self.Event.create({
            'shipment_id': shipment.id,
            'event_type': 'indiapost_transit_scan',
            'event_time': when,
            'actor_user_id': False,
            'note': code,
            'indiapost_event_code': code,
            'indiapost_event_key': '%s|1|%s' % (stamp, code),
            'indiapost_office_name': 'Test PO',
        })

    def _odoo_cancel_event(self, shipment, note):
        return self.Event.create({
            'shipment_id': shipment.id,
            'event_type': 'status_override',
            'event_time': fields.Datetime.now(),
            'note': note,
        })

    @staticmethod
    def _scan(code, when):
        ist = when + datetime.timedelta(hours=5, minutes=30)
        return {
            'event': code,
            'eventDate': ist.strftime('%d-%m-%Y'),
            'eventTime': ist.strftime('%H:%M:%S'),
            'office': 'Test PO',
            'officeid': '1',
        }

    def _ip_cancelled(self, article, days_ago=2):
        shipment = self._shipment(article)
        now = fields.Datetime.now()
        self._scan_event(shipment, 'Item Booked', now - datetime.timedelta(days=days_ago, hours=2))
        self._scan_event(shipment, 'Item Pickup Cancelled', now - datetime.timedelta(days=days_ago))
        return shipment

    # -- selection -----------------------------------------------------
    def test_indiapost_cancelled_is_selected_for_recheck(self):
        shipment = self._ip_cancelled('EY600000001IN')
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertIn(shipment, found)

    def test_admin_cancelled_is_not_selected(self):
        shipment = self._ip_cancelled('EY600000002IN')
        self._odoo_cancel_event(shipment, 'Cancelled by Administrator.')
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertNotIn(shipment, found)

    def test_cancelled_without_indiapost_cancel_scan_is_not_selected(self):
        shipment = self._shipment('EY600000003IN')
        self._scan_event(shipment, 'Item Booked', fields.Datetime.now())
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertNotIn(shipment, found)

    def test_old_cancellation_is_not_selected(self):
        shipment = self._ip_cancelled('EY600000004IN', days_ago=90)
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertNotIn(shipment, found)

    def test_recently_polled_cancelled_waits(self):
        shipment = self._ip_cancelled('EY600000005IN')
        shipment.sudo().write({'indiapost_last_tracking_sync': fields.Datetime.now()})
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertNotIn(shipment, found)
        shipment.sudo().write({
            'indiapost_last_tracking_sync': fields.Datetime.now() - datetime.timedelta(hours=7),
        })
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertIn(shipment, found)

    def test_pre_scan_cancel_without_article_is_not_selected(self):
        shipment = self._ip_cancelled('EY600000006IN')
        shipment.sudo().write({'indiapost_article_number': False})
        found = self.Tracking._ip_cancelled_recheck_candidates(limit=50)
        self.assertNotIn(shipment, found)

    def test_cron_includes_cancelled_within_limit(self):
        cancelled = self._ip_cancelled('EY600000007IN')
        opened = self._shipment('EY600000008IN', state='in_transit')
        seen = []

        def fake_sync(*args):
            seen.extend(args[-1].ids)
            return 0

        Client = type(self.env['logistics.indiapost.client'])
        with patch.object(Client, '_ip_is_configured', return_value=True), \
                patch.object(type(self.Tracking), 'sync_shipments',
                             side_effect=fake_sync), \
                patch.object(type(self.Tracking), '_ip_apply_pending_scan_adjustments',
                             return_value=0):
            self.Tracking.cron_sync_tracking(limit=400)
        self.assertIn(cancelled.id, seen)
        self.assertIn(opened.id, seen)
        self.assertLessEqual(len(seen), 400)

    # -- state changes ---------------------------------------------------
    def test_later_transit_scan_revives_cancelled(self):
        shipment = self._ip_cancelled('EY600000009IN')
        now = fields.Datetime.now()
        self.Tracking._ip_apply_tracking(shipment, {'tracking_details': [
            self._scan('Item Booked', now - datetime.timedelta(days=2, hours=2)),
            self._scan('Item Pickup Cancelled', now - datetime.timedelta(days=2)),
            self._scan('Item Dispatched', now - datetime.timedelta(days=1)),
        ]})
        self.assertEqual(shipment.state, 'in_transit')

    def test_later_delivery_revives_cancelled_to_delivered(self):
        shipment = self._ip_cancelled('EY600000010IN')
        now = fields.Datetime.now()
        self.Tracking._ip_apply_tracking(shipment, {'tracking_details': [
            self._scan('Item Pickup Cancelled', now - datetime.timedelta(days=2)),
            self._scan('Item Delivered to Customer', now - datetime.timedelta(hours=3)),
        ]})
        self.assertEqual(shipment.state, 'delivered')

    def test_no_movement_after_cancel_stays_cancelled(self):
        shipment = self._ip_cancelled('EY600000011IN')
        now = fields.Datetime.now()
        self.Tracking._ip_apply_tracking(shipment, {'tracking_details': [
            self._scan('Item Booked', now - datetime.timedelta(days=2, hours=2)),
            self._scan('Item Pickup Cancelled', now - datetime.timedelta(days=2)),
        ]})
        self.assertEqual(shipment.state, 'cancelled')

    def test_admin_cancelled_is_not_revived(self):
        shipment = self._ip_cancelled('EY600000012IN')
        self._odoo_cancel_event(shipment, 'Cancelled by Administrator.')
        now = fields.Datetime.now()
        self.Tracking._ip_apply_tracking(shipment, {'tracking_details': [
            self._scan('Item Pickup Cancelled', now - datetime.timedelta(days=2)),
            self._scan('Item Dispatched', now - datetime.timedelta(days=1)),
        ]})
        self.assertEqual(shipment.state, 'cancelled')

    def test_delivered_stays_delivered(self):
        shipment = self._shipment('EY600000013IN', state='delivered')
        now = fields.Datetime.now()
        self.Tracking._ip_apply_tracking(shipment, {'tracking_details': [
            self._scan('Item Dispatched', now - datetime.timedelta(days=1)),
        ]})
        self.assertEqual(shipment.state, 'delivered')
