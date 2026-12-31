import logging
import threading
import time
from unittest.mock import patch

from odoo import api, SUPERUSER_ID, modules
from odoo.orm.environments import Transaction

from odoo.tests import TransactionCase, tagged
from odoo.addons.keralariders_logistics.models.ir_actions_report import KX_LABEL_BATCH_SIZE


class _BadQueryCounter(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record):
        if 'could not serialize access' in record.getMessage():
            self.count += 1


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

    def test_api_rate_counter_parallel_requests_all_count(self):
        """Parallel requests with one key must all be counted and none fail.

        Production updates the counter in its own cursor. Test records are not
        committed, so this test commits a temporary credential of its own,
        runs the production path from several threads while another
        transaction holds the row lock, and removes the rows afterwards.
        """
        registry = self.env.registry
        # In test mode registry.cursor() hands out test cursors that share one
        # lock, so threads could never run in parallel. Use real cursors here.
        left_test_mode = bool(type(self)._registry_patched)
        if left_test_mode:
            self.registry_leave_test_mode()
        with registry.cursor() as cr:
            cr.execute(
                "INSERT INTO logistics_seller (name, fulfilment_method, create_date, write_date) "
                "VALUES ('KX Counter Concurrency Seller', 'indiapost', now(), now()) RETURNING id"
            )
            seller_id = cr.fetchone()[0]
            cr.execute(
                "INSERT INTO logistics_seller_api_credential "
                "(seller_id, name, api_key, secret_salt, secret_hash, state, request_count, create_date, write_date) "
                "VALUES (%s, 'concurrency', 'kx_counter_concurrency_test', 'salt', 'hash', 'active', 0, now(), now()) "
                "RETURNING id",
                (seller_id,),
            )
            credential_id = cr.fetchone()[0]
            cr.commit()

        workers = 4
        errors = []
        start = threading.Barrier(workers + 1)

        def call_counter():
            try:
                start.wait(timeout=30)
                with registry.cursor() as cr:
                    # Bind the transaction to the loaded registry directly:
                    # looking the registry up by name waits on a lock that the
                    # test runner holds while post-install tests run.
                    cr.transaction = Transaction(registry)
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env['logistics.seller.api.credential'].browse(credential_id).consume_rate_limit()
                    cr.commit()
            except Exception as exc:  # noqa: BLE001 - reported by the assertion
                errors.append(repr(exc))

        threads = [threading.Thread(target=call_counter) for _ in range(workers)]
        try:
            with registry.cursor() as holder:
                # Hold the credential row so every worker is waiting on it
                # when the lock is released.
                holder.execute(
                    'SELECT id FROM logistics_seller_api_credential WHERE id = %s FOR UPDATE',
                    (credential_id,),
                )
                bad_queries = _BadQueryCounter()
                sql_logger = logging.getLogger('odoo.sql_db')
                sql_logger.addHandler(bad_queries)
                with patch.object(modules.module, 'current_test', False):
                    for thread in threads:
                        thread.start()
                    start.wait(timeout=30)
                    time.sleep(1.5)
                    holder.rollback()
                    for thread in threads:
                        thread.join(timeout=30)
                sql_logger.removeHandler(bad_queries)
            with registry.cursor() as cr:
                cr.execute(
                    'SELECT request_count FROM logistics_seller_api_credential WHERE id = %s',
                    (credential_id,),
                )
                count = cr.fetchone()[0]
            self.assertEqual(errors, [])
            self.assertEqual(count, workers)
            # The old REPEATABLE READ update still ended with the right count
            # after retries, but logged each conflict as a bad query.
            self.assertEqual(bad_queries.count, 0)
        finally:
            with registry.cursor() as cr:
                cr.execute('DELETE FROM logistics_seller_api_credential WHERE id = %s', (credential_id,))
                cr.execute('DELETE FROM logistics_seller WHERE id = %s', (seller_id,))
                cr.commit()
            if left_test_mode:
                self.registry_enter_test_mode(register_cleanup=False)
