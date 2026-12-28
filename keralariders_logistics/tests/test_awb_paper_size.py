"""100×150 mm KeralaXpress shipping label and paper-size picker."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.keralariders_logistics.tests.common import (
    IndiapostHermeticMixin,
    assert_awb_barcodes_are_data_uris,
)

ARTICLE = 'EY547878418IN'
SELLER_STREET = 'Managath House Pickup Lane'


@tagged('post_install', '-at_install')
class TestAwbPaperSize(IndiapostHermeticMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.ip_seller = cls.env['logistics.seller'].create({
            'name': 'Label IP Seller',
            'zip': '682001',
            'phone': '9400662693',
            'street': SELLER_STREET,
        })
        cls.ip_seller.write({'fulfilment_method': 'indiapost'})
        cls.hub_seller = cls.env['logistics.seller'].create({
            'name': 'Label Hub Seller',
            'zip': '682001',
            'phone': '9400662693',
            'street': 'Hub Pickup Street',
        })
        cls.hub_seller.write({'fulfilment_method': 'own_network'})

    def _new_shipment(self, seller, **overrides):
        order = self.env['logistics.order'].create({'seller_id': seller.id})
        vals = {
            'order_id': order.id,
            'seller_id': seller.id,
            'shipping_to_name': 'Label Customer',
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
        return self.env['logistics.shipment'].create(vals)

    def _label_html(self, shipment):
        html = self.env['ir.actions.report']._render_qweb_html(
            'keralariders_logistics.report_shipment_document_100x150',
            shipment.ids,
        )[0]
        if isinstance(html, bytes):
            html = html.decode('utf-8')
        return html

    def test_paper_param_selects_100x150_report(self):
        Shipment = self.env['logistics.shipment']
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('100x150'),
            'keralariders_logistics.action_report_shipment_100x150',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('100 × 150'),
            'keralariders_logistics.action_report_shipment_100x150',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('100x150-portrait'),
            'keralariders_logistics.action_report_shipment_100x150_portrait',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('portrait'),
            'keralariders_logistics.action_report_shipment_100x150_portrait',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('100x150-classic'),
            'keralariders_logistics.action_report_shipment_100x150_classic',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('classic'),
            'keralariders_logistics.action_report_shipment_100x150_classic',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('landscape'),
            'keralariders_logistics.action_report_shipment_100x150',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('a4'),
            'keralariders_logistics.action_report_shipment',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper(None),
            'keralariders_logistics.action_report_shipment',
        )
        self.assertEqual(
            Shipment._awb_report_xmlid_for_paper('letter'),
            'keralariders_logistics.action_report_shipment',
        )

    def test_paperformat_is_exactly_100x150(self):
        paper = self.env.ref(
            'keralariders_logistics.paperformat_shipping_label_100x150')
        self.assertEqual(paper.format, 'custom')
        self.assertEqual(float(paper.page_width), 100.0)
        self.assertEqual(float(paper.page_height), 150.0)
        self.assertEqual(paper.orientation, 'Landscape')
        self.assertEqual(float(paper.margin_top), 3.0)
        self.assertEqual(float(paper.margin_bottom), 3.0)
        self.assertEqual(float(paper.margin_left), 3.0)
        self.assertEqual(float(paper.margin_right), 3.0)
        self.assertFalse(paper.css_margins)
        report = self.env.ref(
            'keralariders_logistics.action_report_shipment_100x150')
        self.assertEqual(report.paperformat_id, paper)
        self.assertEqual(
            report.report_name,
            'keralariders_logistics.report_shipment_document_100x150',
        )
        portrait = self.env.ref(
            'keralariders_logistics.paperformat_shipping_label_100x150_portrait')
        self.assertEqual(portrait.format, 'custom')
        self.assertEqual(float(portrait.page_width), 100.0)
        self.assertEqual(float(portrait.page_height), 150.0)
        self.assertEqual(portrait.orientation, 'Portrait')
        portrait_report = self.env.ref(
            'keralariders_logistics.action_report_shipment_100x150_portrait')
        self.assertEqual(portrait_report.paperformat_id, portrait)

    def test_shipment_print_menu_lists_every_awb_paper_size(self):
        shipment_model = self.env['ir.model']._get('logistics.shipment')
        reports = self.env['ir.actions.report'].search([
            ('binding_model_id', '=', shipment_model.id),
            ('binding_type', '=', 'report'),
            ('model', '=', 'logistics.shipment'),
        ])
        names = set(reports.mapped('name'))
        self.assertEqual(names, {
            'AWB / Shipping Label',
            'AWB 100×150 mm landscape',
            'AWB 100×150 mm portrait',
            'AWB 100×150 mm classic',
        })

    def test_backend_wizard_prints_matching_report(self):
        shipment = self._new_shipment(self.hub_seller)
        action = shipment.action_print_awb_picker()
        self.assertEqual(action['type'], 'ir.actions.act_window')
        self.assertEqual(action['res_model'], 'logistics.awb.print.wizard')
        self.assertEqual(action['target'], 'new')
        wizard = self.env['logistics.awb.print.wizard'].browse(action['res_id'])
        self.assertEqual(wizard.shipment_ids, shipment)
        self.assertEqual(wizard.paper_size, 'a4')

        a4 = wizard.action_print()
        self.assertEqual(a4['type'], 'ir.actions.report')
        self.assertEqual(
            a4['report_name'],
            'keralariders_logistics.report_shipment_document',
        )

        wizard.paper_size = '100x150'
        thermal = wizard.action_print()
        self.assertEqual(
            thermal['report_name'],
            'keralariders_logistics.report_shipment_document_100x150',
        )
        wizard.paper_size = '100x150-portrait'
        portrait = wizard.action_print()
        self.assertEqual(
            portrait['report_name'],
            'keralariders_logistics.report_shipment_document_100x150_portrait',
        )
        wizard.paper_size = '100x150-classic'
        classic = wizard.action_print()
        self.assertEqual(
            classic['report_name'],
            'keralariders_logistics.report_shipment_document_100x150_classic',
        )

        order_action = shipment.order_id.action_print_awb_delivery_slips()
        self.assertEqual(order_action['res_model'], 'logistics.awb.print.wizard')
        order_wizard = self.env['logistics.awb.print.wizard'].browse(
            order_action['res_id'])
        self.assertEqual(order_wizard.shipment_ids, shipment)

    def test_backend_wizard_view_exists(self):
        view = self.env.ref(
            'keralariders_logistics.view_awb_print_wizard_form')
        self.assertEqual(view.model, 'logistics.awb.print.wizard')
        self.assertIn('paper_size', view.arch_db)

    def test_empty_order_print_raises(self):
        order = self.env['logistics.order'].create({
            'seller_id': self.hub_seller.id,
        })
        with self.assertRaises(UserError):
            order.action_print_awb_delivery_slips()

    def _binary_in_html(self, html, value):
        if isinstance(value, bytes):
            value = value.decode()
        if not value:
            return False
        return (
            value in html
            or value.replace('+', '&#43;') in html
            or value.replace('/', '&#47;') in html
        )

    def test_100x150_header_uses_company_logo_when_seller_has_one(self):
        seller_logo = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR42mOI0hAB'
            'AAF2AJcMRvd0AAAAAElFTkSuQmCC'
        )
        company_logo = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR42mMQcdsC'
            'AAGAAQ9HwWu3AAAAAElFTkSuQmCC'
        )
        self.env.company.sudo().write({'logo': company_logo})
        stored_company = self.env.company.logo
        self.assertTrue(stored_company)
        self.ip_seller.sudo().write({'image_1920': seller_logo})
        stored_seller = self.ip_seller.image_1920
        self.assertTrue(stored_seller)
        self.assertNotEqual(stored_seller, stored_company)
        shipment = self._new_shipment(self.ip_seller)
        shipment.sudo().write({
            'indiapost_article_number': ARTICLE,
            'indiapost_booking_state': 'booked',
        })
        html = self._label_html(shipment)
        self.assertIn('kx-label-kx-logo', html)
        self.assertIn('alt="KeralaXpress"', html)
        self.assertTrue(
            self._binary_in_html(html, stored_company),
            '100x150 header is missing the company logo',
        )
        self.assertFalse(
            self._binary_in_html(html, stored_seller),
            'Seller brand logo leaked onto the 100x150 label',
        )
        self.assertIn('alt="India Post"', html)

    def test_hub_100x150_has_kx_marks_not_indiapost(self):
        shipment = self._new_shipment(self.hub_seller)
        html = self._label_html(shipment)
        self.assertIn('kx-label-100x150', html)
        self.assertIn(shipment.name, html)
        self.assertIn('Hub Pickup Street', html)
        self.assertIn('Label Customer', html)
        self.assertIn('9876543210', html)
        self.assertIn('PREPAID', html)
        self.assertIn('KERALAXPRESS', html)
        self.assertIn('kx-label-qr', html)
        self.assertIn('kx-label-kx-logo', html)
        self.assertIn('width: 144mm', html)
        self.assertIn('box-sizing: border-box', html)
        self.assertNotIn('awb-indiapost-logo', html)
        self.assertNotIn('alt="India Post"', html)
        self.assertNotIn(ARTICLE, html)
        self.assertEqual(shipment._awb_label_top_barcode_value(), shipment.name)
        src = shipment._awb_label_top_barcode_img_src()
        self.assertTrue(src.startswith('data:image/png;base64,'))
        self.assertIn('kx-label-awb-barcode', html)
        self.assertIn('alt="AWB Barcode"', html)
        bottom = shipment._awb_kx_barcode_img_src()
        self.assertTrue(bottom.startswith('data:image/png;base64,'))
        self.assertTrue(bottom in html or bottom.replace('+', '&#43;') in html)
        assert_awb_barcodes_are_data_uris(self, html)

    def test_indiapost_100x150_includes_both_logos_and_arn(self):
        shipment = self._new_shipment(self.ip_seller)
        shipment.sudo().write({
            'indiapost_article_number': ARTICLE,
            'indiapost_booking_state': 'booked',
            'indiapost_sort_code': 'S',
        })
        html = self._label_html(shipment)
        self.assertIn('kx-label-100x150', html)
        self.assertIn('awb-indiapost-logo', html)
        self.assertIn('alt="India Post"', html)
        self.assertIn('kx-label-kx-logo', html)
        self.assertIn(ARTICLE, html)
        self.assertIn('awb-indiapost-barcode', html)
        self.assertIn(SELLER_STREET, html)
        self.assertIn('Label Customer', html)
        self.assertIn('SPEED POST', html)
        self.assertIn('awb-indiapost-article', html)
        self.assertEqual(shipment._awb_label_top_barcode_value(), ARTICLE)
        src = shipment._awb_label_top_barcode_img_src()
        self.assertTrue(src.startswith('data:image/png;base64,'))
        self.assertTrue(src in html or src.replace('+', '&#43;') in html)
        self.assertEqual(shipment.portal_indiapost_arn(), ARTICLE)
        self.assertNotIn('kx-label-awb-barcode', html)
        self.assertNotIn('alt="AWB Barcode"', html)
        self.assertFalse(shipment._awb_kx_barcode_img_src())
        assert_awb_barcodes_are_data_uris(self, html)

    def test_labels_print_indiapost_customer_id(self):
        """A4 and 100×150 labels show CUSTOMER ID from India Post settings."""
        customer_id = '9999537187'
        self.assertEqual(
            self.env['logistics.shipment']._awb_indiapost_customer_id(),
            customer_id,
        )
        ip = self._new_shipment(self.ip_seller)
        hub = self._new_shipment(self.hub_seller)
        line = 'CUSTOMER ID: %s' % customer_id
        ip_thermal = self._label_html(ip)
        self.assertIn('CUSTOMER ID:', ip_thermal)
        self.assertIn(customer_id, ip_thermal)
        self.assertIn('awb-customer-id', ip_thermal)
        hub_thermal = self._label_html(hub)
        self.assertNotIn('CUSTOMER ID', hub_thermal)
        ip_a4_plain = self.env['ir.actions.report']._render_qweb_html(
            'keralariders_logistics.report_shipment_document',
            ip.ids,
        )[0]
        if isinstance(ip_a4_plain, bytes):
            ip_a4_plain = ip_a4_plain.decode('utf-8')
        self.assertIn('CUSTOMER ID:', ip_a4_plain)
        self.assertIn(customer_id, ip_a4_plain)
        self.assertIn('awb-customer-id', ip_a4_plain)
        hub_a4 = self.env['ir.actions.report']._render_qweb_html(
            'keralariders_logistics.report_shipment_document',
            hub.ids,
        )[0]
        if isinstance(hub_a4, bytes):
            hub_a4 = hub_a4.decode('utf-8')
        self.assertNotIn('CUSTOMER ID', hub_a4)
        ip.sudo().write({
            'indiapost_article_number': ARTICLE,
            'indiapost_booking_state': 'booked',
        })
        ip_a4 = self.env['ir.actions.report']._render_qweb_html(
            'keralariders_logistics.report_shipment_document',
            ip.ids,
        )[0]
        if isinstance(ip_a4, bytes):
            ip_a4 = ip_a4.decode('utf-8')
        self.assertLess(ip_a4.find(ARTICLE), ip_a4.find('CUSTOMER ID:'))
        self.assertLess(ip_a4.find('CUSTOMER ID:'), ip_a4.find('Ship To:'))

    def test_indiapost_100x150_without_arn_prints_awb_in_top_cell(self):
        shipment = self._new_shipment(self.ip_seller)
        self.assertFalse(shipment.portal_indiapost_arn())
        html = self._label_html(shipment)
        self.assertIn('kx-label-100x150', html)
        self.assertIn(shipment.name, html)
        self.assertIn('AWB', html)
        self.assertIn('awb-indiapost-barcode', html)
        self.assertIn('awb-indiapost-article', html)
        self.assertEqual(shipment._awb_label_top_barcode_value(), shipment.name)
        src = shipment._awb_label_top_barcode_img_src()
        self.assertTrue(src.startswith('data:image/png;base64,'))
        self.assertNotIn('kx-label-awb-barcode', html)
        self.assertNotIn('alt="AWB Barcode"', html)
        self.assertFalse(shipment._awb_kx_barcode_img_src())
        assert_awb_barcodes_are_data_uris(self, html)

    def test_indiapost_100x150_hides_bottom_awb_barcode_hub_keeps_it(self):
        ip = self._new_shipment(self.ip_seller)
        ip.sudo().write({
            'indiapost_article_number': ARTICLE,
            'indiapost_booking_state': 'booked',
        })
        ip_html = self._label_html(ip)
        self.assertIn('awb-indiapost-barcode', ip_html)
        self.assertIn(ARTICLE, ip_html)
        self.assertNotIn('kx-label-awb-barcode', ip_html)
        self.assertNotIn('alt="AWB Barcode"', ip_html)
        self.assertFalse(ip._awb_kx_barcode_img_src())
        top = ip._awb_label_top_barcode_img_src()
        self.assertTrue(top.startswith('data:image/png;base64,'))
        self.assertTrue(top in ip_html or top.replace('+', '&#43;') in ip_html)

        hub = self._new_shipment(self.hub_seller)
        hub_html = self._label_html(hub)
        self.assertIn('kx-label-awb-barcode', hub_html)
        self.assertIn('alt="AWB Barcode"', hub_html)
        self.assertIn('AWB', hub_html)
        bottom = hub._awb_kx_barcode_img_src()
        self.assertTrue(bottom.startswith('data:image/png;base64,'))
        self.assertTrue(
            bottom in hub_html or bottom.replace('+', '&#43;') in hub_html)

    def test_label_xml_parses(self):
        layout = (
            Path(__file__).resolve().parents[1]
            / 'report' / 'shipment_label_100x150.xml'
        )
        tree = ET.parse(layout)
        ids = {
            el.attrib.get('id')
            for el in tree.iter()
            if el.attrib.get('id')
        }
        self.assertIn('paperformat_shipping_label_100x150', ids)
        self.assertIn('report_shipment_document_100x150', ids)
        self.assertIn('action_report_shipment_100x150', ids)
        self.assertIn('paperformat_shipping_label_100x150_portrait', ids)
        self.assertIn('report_shipment_document_100x150_portrait', ids)
        self.assertIn('action_report_shipment_100x150_portrait', ids)
        self.assertIn('paperformat_shipping_label_100x150_classic', ids)
        self.assertIn('report_shipment_document_100x150_classic', ids)
        self.assertIn('action_report_shipment_100x150_classic', ids)
        source = layout.read_text(encoding='utf-8')
        self.assertIn('page_width">100<', source)
        self.assertIn('page_height">150<', source)
        self.assertIn('margin_right">3<', source)
        self.assertIn('width: 144mm', source)
        self.assertIn('max-height: 94mm', source)
        self.assertIn('size: 150mm 100mm', source)
        self.assertIn('size: 100mm 150mm', source)
        self.assertIn('width: 94mm', source)
        self.assertIn('orientation">Landscape<', source)
        self.assertIn('orientation">Portrait<', source)
        self.assertIn('page-break-after: avoid', source)
        self.assertIn('box-sizing: border-box', source)
        self.assertIn('max-width: 100%', source)
        self.assertNotIn('width: 96mm', source)
        self.assertNotIn('overflow: hidden; font-family', source)
        self.assertIn('kx-label-item-text', source)
        self.assertIn('-webkit-line-clamp: 2', source)
        self.assertIn('_awb_label_item_description()', source)
        self.assertIn('kx-awb-money', source)
        self.assertIn('t-out="o._awb_format_money(o.cod_amount)"', source)
        self.assertNotIn('t-esc="o._awb_format_money', source)
        self.assertIn('docs._awb_money_font_css()', source)
        self.assertIn('<meta charset="utf-8"/>', source)
        self.assertNotIn('t-field="o.cod_amount"', source)
        self.assertNotIn('t-field="o.item_description"', source)
        self.assertIn('portal_indiapost_arn()', source)
        self.assertIn('_awb_label_top_barcode_img_src()', source)
        self.assertIn('awb-indiapost-barcode', source)
        self.assertIn('kx-label-awb-barcode', source)
        self.assertIn('t-if="not is_ip"', source)
        self.assertNotIn('bwipjs-api.metafloor.com', source)
        self.assertNotIn('/report/barcode', source)
        self.assertIn('t-elif="o.seller_id.image_1920"', source)
        self.assertIn('is_ip and o._awb_indiapost_customer_id()', source)
        self.assertIn('alt="KeralaXpress"', source)
        self.assertIn('image_data_uri(company.logo)', source)
        self.assertIn('_awb_indiapost_logo_data_uri()', source)
        font = (
            Path(__file__).resolve().parents[1]
            / 'static' / 'src' / 'fonts' / 'KxAwbRupee-Bold.ttf'
        )
        self.assertTrue(font.is_file(), 'AWB rupee font is missing')
        self.assertGreater(font.stat().st_size, 1000)

    def test_100x150_cod_uses_rupee_entity(self):
        shipment = self._new_shipment(
            self.ip_seller,
            order_payment_type='cod',
            total_order_value=299,
            cod_amount=299,
        )
        shipment.currency_id = self.env.ref('base.INR')
        formatted = shipment._awb_format_money(shipment.cod_amount)
        self.assertNotIn('₹', str(formatted))
        self.assertNotIn('\u20b9', str(formatted))
        self.assertIn('&#8377;', str(formatted))
        self.assertIn('299.00', str(formatted))
        self.assertEqual(str(formatted), '&#8377;299.00')
        str(formatted).encode('latin-1')
        html = self._label_html(shipment)
        self.assertIn('COD', html)
        self.assertNotIn('PREPAID', html)
        self.assertIn('kx-awb-money', html)
        self.assertIn('KxAwbRupee', html)
        self.assertIn('@font-face', html)
        self.assertIn('data:font/ttf;base64,', html)
        self.assertIn('<meta charset="utf-8"/>', html)
        self.assertIn('&#8377;299.00', html)
        self.assertEqual(html.count('&#8377;299.00'), 1)
        self.assertNotIn('₹', html)
        self.assertNotIn('\u20b9', html)
        self.assertNotIn('&amp;#8377;', html)

    def test_100x150_item_description_clamped_on_label(self):
        long_desc = (
            'BOAT BLUE wireless earbuds with charging case and extra long '
            'product marketing copy that must not force a second thermal page'
        )
        shipment = self._new_shipment(
            self.ip_seller,
            item_description=long_desc + '\n\nsecond paragraph',
        )
        clamped = shipment._awb_label_item_description()
        self.assertNotIn('\n', clamped)
        self.assertLessEqual(len(clamped), 96)
        self.assertTrue(clamped.endswith('…'))
        self.assertIn('BOAT BLUE', clamped)
        html = self._label_html(shipment)
        self.assertIn('kx-label-item-text', html)
        self.assertIn('BOAT BLUE', html)
        self.assertNotIn('second paragraph', html)
        self.assertIn('max-height: 94mm', html)
        self.assertIn('-webkit-line-clamp: 2', html)


@tagged('post_install', '-at_install')
class TestAwbPaperSizePortal(IndiapostHermeticMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ip_make_hermetic(enabled=True)
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Label Portal Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.wallet = cls.seller.wallet_ids[0]
        cls.portal_login = 'kx_label_paper_portal'
        cls.portal_user = cls.env['res.users'].create({
            'name': 'Label Portal',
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

    def _print_redirect(self, path):
        return self.url_open(path, allow_redirects=False)

    def _create_printable_order(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data={
            'csrf_token': self._csrf(form.text),
            'shipping_to_name': 'Web Order Customer',
            'shipping_to_mobile': '9876543210',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '0.5',
            'order_payment_type': 'prepaid',
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
        })
        self.env.invalidate_all()
        order = self.env['logistics.order'].search(
            [('seller_id', '=', self.seller.id)], order='id desc', limit=1)
        self.assertTrue(order)
        detail = self.url_open('/my/orders/%s' % order.id)
        self.url_open('/my/orders/request_pickup', data={
            'csrf_token': self._csrf(detail.text),
            'order_id': str(order.id),
            'pickup_confirm_token': self._hidden_value(
                detail.text, 'pickup_confirm_token'),
        })
        self.env.invalidate_all()
        return order

    def test_portal_modal_present_on_print_pages(self):
        order = self._create_printable_order()
        shipment = order.shipment_ids
        listing = self.url_open('/my/orders')
        self.assertIn('kxPrintLabelModal', listing.text)
        self.assertIn('Print shipping labels', listing.text)
        self.assertIn('100 × 150 mm landscape', listing.text)
        self.assertIn('100 × 150 mm portrait', listing.text)
        self.assertIn('kx-print-awb', listing.text)
        self.assertIn('/my/orders/%s/print' % order.id, listing.text)

        detail = self.url_open('/my/orders/%s' % order.id)
        self.assertIn('kxPrintLabelModal', detail.text)
        self.assertIn('Print AWBs', detail.text)

        shipments = self.url_open('/my/shipments')
        self.assertIn('kxPrintLabelModal', shipments.text)
        self.assertIn('/my/shipments/%s/print' % shipment.id, shipments.text)

    def test_portal_paper_param_selects_100x150_report(self):
        order = self._create_printable_order()
        shipment = order.shipment_ids[0]
        thermal = self._print_redirect(
            '/my/orders/%s/print?paper=100x150' % order.id)
        self.assertIn(thermal.status_code, (301, 302, 303, 307))
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment_100x150',
            thermal.headers.get('Location', ''),
        )

        a4 = self._print_redirect('/my/orders/%s/print?paper=a4' % order.id)
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment/',
            a4.headers.get('Location', ''),
        )
        self.assertNotIn('100x150', a4.headers.get('Location', ''))

        default = self._print_redirect('/my/orders/%s/print' % order.id)
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment/',
            default.headers.get('Location', ''),
        )
        self.assertNotIn('100x150', default.headers.get('Location', ''))

        portrait = self._print_redirect(
            '/my/orders/%s/print?paper=100x150-portrait' % order.id)
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment_100x150_portrait',
            portrait.headers.get('Location', ''),
        )
        ship_thermal = self._print_redirect(
            '/my/shipments/%s/print?paper=100x150' % shipment.id)
        self.assertIn(
            '/report/pdf/keralariders_logistics.action_report_shipment_100x150/%s'
            % shipment.id,
            ship_thermal.headers.get('Location', ''),
        )

    def test_draft_still_forbidden_for_100x150(self):
        self.authenticate(self.portal_login, self.portal_login)
        form = self.url_open('/my/orders/manual')
        self.url_open('/my/orders/create', data={
            'csrf_token': self._csrf(form.text),
            'shipping_to_name': 'Draft Customer',
            'shipping_to_mobile': '9876543210',
            'shipping_to_address': '12 Test Road, Test Nagar',
            'shipping_to_zip': '695001',
            'item_description': 'Toys',
            'total_weight': '0.5',
            'order_payment_type': 'prepaid',
            'pickup_date': fields.Date.context_today(self.env.user).isoformat(),
        })
        self.env.invalidate_all()
        order = self.env['logistics.order'].search(
            [('seller_id', '=', self.seller.id)], order='id desc', limit=1)
        shipment = order.shipment_ids
        self.assertFalse(order.portal_awb_printable())

        denied = self._print_redirect(
            '/my/orders/%s/print?paper=100x150' % order.id)
        self.assertIn(denied.status_code, (301, 302, 303, 307))
        self.assertNotIn('/report/pdf', denied.headers.get('Location', ''))

        ship_denied = self._print_redirect(
            '/my/shipments/%s/print?paper=100x150' % shipment.id)
        self.assertNotIn('/report/pdf', ship_denied.headers.get('Location', ''))

        listing = self.url_open('/my/orders')
        self.assertNotIn('/my/orders/%s/print' % order.id, listing.text)

        with self.assertRaises(AccessError):
            self.env['ir.actions.report'].with_user(self.portal_user)._render_qweb_html(
                'keralariders_logistics.report_shipment_document_100x150',
                shipment.ids,
            )
