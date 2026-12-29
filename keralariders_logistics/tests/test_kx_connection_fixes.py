from unittest.mock import patch

from odoo.tests import TransactionCase, tagged
from odoo.addons.keralariders_logistics.models.ir_actions_report import KX_LABEL_BATCH_SIZE


@tagged('post_install', '-at_install')
class TestKxConnectionFixes(TransactionCase):

    def test_large_label_print_is_rendered_in_batches(self):
        Report = self.env['ir.actions.report']
        report = self.env.ref('keralariders_logistics.action_report_shipment')
        ids = list(range(1000, 1000 + KX_LABEL_BATCH_SIZE * 2 + 3))
        calls = []

        def fake(self_, report_ref, data, res_ids=None):
            calls.append(list(res_ids or []))
            return {rid: {'stream': None, 'attachment': None} for rid in res_ids or []}

        with patch.object(type(Report), '_kx_portal_forbid_draft_awb', lambda *a, **k: None), \
                patch('odoo.addons.base.models.ir_actions_report.IrActionsReport.'
                      '_render_qweb_pdf_prepare_streams', fake):
            result = Report._render_qweb_pdf_prepare_streams(report.report_name, {}, ids)
        self.assertEqual([len(c) for c in calls], [KX_LABEL_BATCH_SIZE, KX_LABEL_BATCH_SIZE, 3])
        self.assertEqual(list(result), ids)

    def test_small_label_print_is_rendered_once(self):
        Report = self.env['ir.actions.report']
        report = self.env.ref('keralariders_logistics.action_report_shipment')
        ids = list(range(2000, 2005))
        calls = []

        def fake(self_, report_ref, data, res_ids=None):
            calls.append(list(res_ids or []))
            return {}

        with patch.object(type(Report), '_kx_portal_forbid_draft_awb', lambda *a, **k: None), \
                patch('odoo.addons.base.models.ir_actions_report.IrActionsReport.'
                      '_render_qweb_pdf_prepare_streams', fake):
            Report._render_qweb_pdf_prepare_streams(report.report_name, {}, ids)
        self.assertEqual(calls, [ids])

    def test_api_rate_counter_counts_and_throttles_last_used(self):
        seller = self.env['logistics.seller'].search([], limit=1)
        if not seller:
            seller = self.env['logistics.seller'].create({
                'name': 'KX Rate Test Seller',
                'zip': '682001',
            })
        credential, _secret = self.env['logistics.seller.api.credential'].generate_for_seller(seller)
        allowed, limit, remaining = credential.consume_rate_limit()
        self.assertTrue(allowed)
        credential.invalidate_recordset()
        first_count = credential.request_count
        first_used = credential.last_used_at
        credential.consume_rate_limit()
        credential.invalidate_recordset()
        self.assertEqual(credential.request_count, first_count + 1)
        self.assertEqual(credential.last_used_at, first_used)
        credential.sudo().write({'request_count': limit})
        credential.flush_recordset()
        allowed, _limit, remaining = credential.consume_rate_limit()
        self.assertFalse(allowed)
        self.assertEqual(remaining, 0)

    def test_autobook_cron_runs_every_five_minutes(self):
        cron = self.env.ref('keralariders_logistics.cron_indiapost_autobook')
        self.assertEqual(cron.interval_type, 'minutes')
        self.assertEqual(cron.interval_number, 5)
