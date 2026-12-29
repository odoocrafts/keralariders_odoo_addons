"""Print AWB is a single QWeb page for every fulfilment method.

India Post shipments use ``report_shipment_document_indiapost``. The official
CEPT sticker stays on the separate Print India Post Label action and is not
merged onto this report.
"""

from collections import OrderedDict

from odoo import api, models, _
from odoo.exceptions import AccessError

SHIPMENT_AWB_REPORT = 'keralariders_logistics.report_shipment_document'
KX_LABEL_BATCH_SIZE = 25
KX_LABEL_REPORTS = frozenset({
    SHIPMENT_AWB_REPORT,
    'keralariders_logistics.report_shipment_document_100x150',
    'keralariders_logistics.report_shipment_document_100x150_portrait',
    'keralariders_logistics.report_shipment_document_100x150_classic',
})
SHIPMENT_AWB_REPORTS = frozenset({
    SHIPMENT_AWB_REPORT,
    'keralariders_logistics.report_shipment_document_100x150',
    'keralariders_logistics.report_shipment_document_100x150_portrait',
})


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    def _kx_portal_forbid_draft_awb(self, report_ref, res_ids):
        """Sellers cannot download AWB PDFs for unbooked, draft, or cancelled shipments."""
        if not res_ids or not self.env.user.share:
            return
        try:
            report = self._get_report(report_ref)
        except Exception:
            return
        if report.report_name not in SHIPMENT_AWB_REPORTS:
            return
        seller = self.env['logistics.seller'].sudo().search(
            [('partner_id', '=', self.env.user.partner_id.id)], limit=1)
        if not seller:
            return
        shipments = self.env['logistics.shipment'].browse(res_ids).exists()
        state = shipments.portal_awb_print_state()
        if state in ('pending', 'failed'):
            raise AccessError(_(
                'India Post booking is still in progress. Print the label once '
                'the India Post article number is allocated.'
            ))
        if shipments and state != 'ready':
            raise AccessError(_(
                'AWB labels are available after you request pickup.'
            ))

    def _build_wkhtmltopdf_args(
            self,
            paperformat_id,
            landscape,
            specific_paperformat_args=None,
            set_viewport_size=False):
        command_args = super()._build_wkhtmltopdf_args(
            paperformat_id,
            landscape,
            specific_paperformat_args=specific_paperformat_args,
            set_viewport_size=set_viewport_size)
        # Odoo writes UTF-8 HTML files but does not pass --encoding. Older
        # wkhtmltopdf then treats ₹ (E2 82 B9) as Latin-1 and prints â,¹.
        if '--encoding' not in command_args:
            command_args.extend(['--encoding', 'utf-8'])
        return command_args

    def _kx_is_batched_label_report(self, report_ref):
        try:
            report = self._get_report(report_ref)
        except Exception:
            return False
        return report.model == 'logistics.shipment' and report.report_name in KX_LABEL_REPORTS

    def _render_qweb_pdf_prepare_streams(self, report_ref, data, res_ids=None):
        self._kx_portal_forbid_draft_awb(report_ref, res_ids)
        # Large label prints used to render every label in one wkhtmltopdf run
        # and could hold an HTTP worker past the 120 s limit, which made other
        # users see connection-lost warnings. Render them in batches of 25;
        # Odoo merges the per-record streams afterwards, so the PDF is the same.
        if (
            res_ids
            and len(res_ids) > KX_LABEL_BATCH_SIZE
            and len(res_ids) == len(set(res_ids))
            and not self.env.context.get('kx_label_batch')
            and self._kx_is_batched_label_report(report_ref)
        ):
            collected = OrderedDict()
            ids = list(res_ids)
            for start in range(0, len(ids), KX_LABEL_BATCH_SIZE):
                chunk = ids[start:start + KX_LABEL_BATCH_SIZE]
                collected.update(self.with_context(
                    kx_label_batch=True
                )._render_qweb_pdf_prepare_streams(report_ref, data, chunk))
        else:
            collected = super()._render_qweb_pdf_prepare_streams(
                report_ref, data, res_ids)
        try:
            report = self._get_report(report_ref)
        except Exception:
            return collected
        if report.report_name != SHIPMENT_AWB_REPORT:
            return collected
        return self._ip_append_indiapost_labels(collected)

    @api.model
    def _render_qweb_html(self, report_ref, docids, data=None):
        self._kx_portal_forbid_draft_awb(report_ref, docids)
        return super()._render_qweb_html(report_ref, docids, data=data)

    def _ip_append_indiapost_labels(self, collected_streams):
        """Identity: Print AWB must not grow a second CEPT page."""
        return collected_streams
