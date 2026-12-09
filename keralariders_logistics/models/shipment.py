from odoo import models, fields, api, _
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.float_utils import float_compare, float_round
from odoo.tools.misc import file_path
from markupsafe import Markup
import base64
import logging
import re
import uuid

_logger = logging.getLogger(__name__)

# What the seller is billed for a shipment: the charge itself and the
# multiplier applied to it. Whoever can write these picks their own price.
DELIVERY_CHARGE_PRICE_FIELDS = (
    'delivery_charges_subtotal',
    'delivery_charges_total',
    'tax_percentage',
)

# The provenance of a manual price. The debit trusts these instead of the
# charge columns, so they are exactly as sensitive as the charge itself: a
# seller who could stamp their own override would simply price their own
# parcel, one indirection further out.
DELIVERY_CHARGE_OVERRIDE_FIELDS = (
    'delivery_charge_override_amount',
    'delivery_charge_override_signature',
    'delivery_charge_override_uid',
    'delivery_charge_override_on',
)

# ``wallet_transaction_id`` decides whether the debit happens at all: pointing
# it at an existing transaction makes action_add_wallet_transaction a no-op, so
# it belongs to the same guard even though it carries no amount.
DELIVERY_CHARGE_FIELDS = (
    DELIVERY_CHARGE_PRICE_FIELDS
    + DELIVERY_CHARGE_OVERRIDE_FIELDS
    + ('wallet_transaction_id',)
)

# Only a Logistics Administrator prices a shipment by hand. Hub managers and
# delivery executives are deliberately excluded: they are portal users with
# write access to every shipment passing through their hub or round, so
# including them would leave the hole open to a much wider set of accounts.
DELIVERY_CHARGE_ADMIN_GROUP = 'keralariders_logistics.group_logistics_admin'

# Bumped whenever _delivery_charge_signature_parts changes shape, so an
# override stamped by an older version lapses instead of being misread.
CHARGE_SIGNATURE_VERSION = 'c1'

delivery_states = [
    ('order_added', 'Order Added'),
    ('pickup_requested', 'Pickup Requested'),
    ('picked', 'Picked'),
    ('in_transit', 'In Transit'),
    ('at_source_hub', 'At Source Hub'),
    ('at_central_hub', 'At Central Hub'),
    ('at_destination_hub', 'At Destination Hub'),
    ('out_for_delivery', 'Out for Delivery'),
    ('delivery_failed', 'Delivery Failed'),
    ('delivered', 'Delivered'),
    ('cancelled', 'Cancelled'),
    ('return_requested', 'Return Requested'),
    ('return_picked', 'Return Picked'),
    ('returned', 'Returned'),
]

class Shipment(models.Model):
    _name = 'logistics.shipment'
    _description = 'Shipment'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'

    def init(self):
        """Migrate legacy duplicate cancel key → cancelled."""
        self.env.cr.execute("""
            UPDATE logistics_shipment
               SET state = 'cancelled'
             WHERE state = 'cancel'
        """)

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = f"AWB - {rec.name}"
    
    name = fields.Char(string='Shipment Reference (AWB)', required=True, copy=False, readonly=True, index=True, default=lambda self: _('New'))
    tracking_token = fields.Char(string='Tracking Token', default=lambda self: str(uuid.uuid4()), copy=False, index=True)
    tracking_url = fields.Char(string='Tracking URL', compute='_compute_tracking_url')

    def _compute_tracking_url(self):
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        for shipment in self:
            if shipment.tracking_token:
                shipment.tracking_url = f"{base_url}/track/{shipment.tracking_token}"
            else:
                shipment.tracking_url = False

    def _awb_seller_address(self):
        """Seller / pickup address for Print AWB.

        Same source the portal copies onto ``shipping_from_*``: the shipment's
        origin fields, falling back to the seller record. Never the company or
        the India Post consignor-of-record settings.
        """
        self.ensure_one()
        seller = self.seller_id
        name = (self.shipping_from_name or '').strip()
        if not name and seller:
            name = (seller.name or '').strip()
        street = (self.shipping_from_address or '').strip()
        if not street and seller:
            street = '\n'.join(
                part for part in (seller.street, seller.street2) if part)
        street = ', '.join(
            part.strip() for part in street.splitlines() if part.strip())
        district = ''
        if self.shipping_from_district_id:
            district = self.shipping_from_district_id.name or ''
        elif seller and seller.district_id:
            district = seller.district_id.name or ''
        elif seller:
            district = seller.city or ''
        state = ''
        if self.shipping_from_state_id:
            state = self.shipping_from_state_id.name or ''
        elif seller and seller.state_id:
            state = seller.state_id.name or ''
        zipcode = (self.shipping_from_zip or '').strip()
        if not zipcode and seller:
            zipcode = (seller.zip or '').strip()
        return {
            'name': name,
            'street': street,
            'district': district,
            'state': state,
            'zip': zipcode,
            'phone': self._awb_seller_phone(),
        }

    def _awb_customer_phone(self):
        """Customer / consignee delivery mobile shown on Print AWB.

        Same field India Post booking uses as ``receiver_mobile_no``.
        Empty string when unset — never invent a number.
        """
        self.ensure_one()
        return (self.shipping_to_mobile or '').strip()

    def _awb_seller_phone(self):
        """Seller pickup phone shown on Print AWB.

        Same sources as India Post pickup (``_ip_seller_mobile``): seller
        phone, partner phone, partner mobile if present, then a shipping-from
        phone field if one exists. Returns empty when none is set so the AWB
        can omit the line instead of raising.
        """
        self.ensure_one()
        seller = self.seller_id
        partner = seller.partner_id if seller else self.env['res.partner']
        candidates = []
        if (self.shipping_from_phone or '').strip():
            candidates.append(self.shipping_from_phone)
        if seller:
            candidates.append(seller.phone)
        if partner:
            candidates.append(partner.phone)
            if 'mobile' in partner._fields:
                candidates.append(partner.mobile)
        for field_name in ('shipping_from_mobile', 'shipping_from_phone'):
            if field_name in self._fields:
                candidates.append(self[field_name])
        for candidate in candidates:
            value = (candidate or '').strip()
            if value:
                return value
        return ''

    def _awb_barcode_png_bytes(self, barcode_type, value, width=600, height=100):
        """In-process PNG bytes. Never HTTP ``/report/barcode``.

        Odoo ``barcode()`` needs reportlab renderPM/rlPyCairo. This host may
        lack that backend, so Code128 falls back to python-barcode+Pillow and
        QR to the qrcode package — both already use Pillow, which Odoo ships.
        """
        value = (value or '').strip()
        if not value:
            return b''
        kind = (barcode_type or '').replace('-', '').lower()
        try:
            png = self.env['ir.actions.report'].barcode(
                barcode_type,
                value,
                width=width,
                height=height,
                humanreadable=0,
                quiet=1,
            )
            if hasattr(png, 'getvalue'):
                png = png.getvalue()
            elif hasattr(png, 'data'):
                png = png.data
            if isinstance(png, str):
                png = png.encode('latin-1')
            if png and png[:8] == b'\x89PNG\r\n\x1a\n':
                return png
        except Exception:
            _logger.info(
                'Odoo barcode() PNG unavailable for %s %r; using fallback',
                barcode_type, value, exc_info=True,
            )
        if kind == 'code128':
            try:
                from io import BytesIO
                import barcode
                from barcode.writer import ImageWriter
                buf = BytesIO()
                barcode.get('code128', value, writer=ImageWriter()).write(buf, {
                    'module_width': 0.2,
                    'module_height': 15.0,
                    'quiet_zone': 1.0,
                    'write_text': False,
                    'format': 'PNG',
                })
                return buf.getvalue()
            except Exception:
                _logger.warning(
                    'python-barcode Code128 failed for %r', value, exc_info=True)
        if kind in ('qr', 'qrcode'):
            try:
                from io import BytesIO
                import qrcode
                img = qrcode.make(value, box_size=4, border=1)
                buf = BytesIO()
                img.save(buf, format='PNG')
                return buf.getvalue()
            except Exception:
                _logger.warning('qrcode PNG failed for %r', value, exc_info=True)
        return b''

    def _awb_barcode_png_data_uri(self, barcode_type, value, width=600, height=100):
        """PNG (or SVG) data-URI so wkhtmltopdf never HTTP-fetches barcodes.

        With more than one worker, the process rendering the PDF cannot serve
        a nested ``/report/barcode`` request (classic deadlock).
        """
        self.ensure_one()
        value = (value or '').strip()
        if not value:
            return ''
        png = self._awb_barcode_png_bytes(barcode_type, value, width, height)
        if png:
            return 'data:image/png;base64,%s' % base64.b64encode(png).decode()
        try:
            from reportlab.graphics.barcode import createBarcodeDrawing
            drawing = createBarcodeDrawing(
                barcode_type, value=value, format='svg',
                width=width, height=height, humanReadable=False,
            )
            svg = drawing.asString('svg')
            if isinstance(svg, bytes):
                svg = svg.decode('utf-8')
            if svg:
                return 'data:image/svg+xml;base64,%s' % base64.b64encode(
                    svg.encode('utf-8')).decode()
        except Exception:
            _logger.warning(
                'AWB %s barcode failed for %r', barcode_type, value,
                exc_info=True,
            )
        return ''

    def _awb_indiapost_qr_payload(self):
        """Public DoP tracking URL encoded in the India Post AWB QR."""
        self.ensure_one()
        return self.indiapost_tracking_ref or ''

    def _awb_indiapost_qr_img_src(self):
        self.ensure_one()
        return self._awb_barcode_png_data_uri(
            'QR', self._awb_indiapost_qr_payload() or self.name or '',
            width=150, height=150,
        )

    def _awb_indiapost_barcode_img_src(self):
        self.ensure_one()
        article = (self.indiapost_article_number or '').strip()
        png = self._awb_scan_code128_png(article)
        if not png:
            return self._awb_barcode_png_data_uri('Code128', article)
        return 'data:image/png;base64,%s' % base64.b64encode(png).decode()

    def _awb_indiapost_customer_id(self):
        """India Post contract customer id printed on shipping labels.

        Read from settings so a change in Configuration updates every A4 and
        100×150 label. Empty when the integration has no customer id yet.
        """
        settings = self.env['logistics.indiapost.client']._ip_settings()
        return (settings.get('indiapost_customer_id') or '').strip()

    def _awb_indiapost_logo_data_uri(self):
        """Inline the official India Post wordmark so Print AWB needs no URL.

        PNG (the 2008 red-envelope / yellow-wing mark) prints reliably in
        wkhtmltopdf; the SVG sibling is the same mark for anything that
        prefers vectors.
        """
        path = file_path(
            'keralariders_logistics/static/src/img/indiapost_logo.png')
        with open(path, 'rb') as handle:
            encoded = base64.b64encode(handle.read()).decode()
        return 'data:image/png;base64,%s' % encoded

    AWB_REPORT_XMLID_A4 = 'keralariders_logistics.action_report_shipment'
    AWB_REPORT_XMLID_100x150 = (
        'keralariders_logistics.action_report_shipment_100x150'
    )
    AWB_REPORT_XMLID_100x150_PORTRAIT = (
        'keralariders_logistics.action_report_shipment_100x150_portrait'
    )
    AWB_REPORT_XMLID_100x150_CLASSIC = (
        'keralariders_logistics.action_report_shipment_100x150_classic'
    )

    @classmethod
    def _awb_report_xmlid_for_paper(cls, paper=None):
        """Map a portal/wizard paper choice to the Print AWB report xmlid.

        ``100x150`` stays the landscape sheet. Portrait and classic are
        separate tokens so existing links keep printing landscape.
        """
        value = (paper or 'a4').strip().lower().replace('×', 'x')
        value = value.replace(' ', '')
        if value in (
            '100x150-classic', '100x150c', '100x150classic',
            'classic', '4x6-classic',
        ):
            return cls.AWB_REPORT_XMLID_100x150_CLASSIC
        if value in (
            '100x150-portrait', '100x150p', '100x150portrait',
            'portrait', '4x6-portrait', '4x6p',
        ):
            return cls.AWB_REPORT_XMLID_100x150_PORTRAIT
        if value in (
            '100x150', '100x150-landscape', '100x150l', '100x150landscape',
            'landscape', '4x6', '4x6in', '4x6"', '4x6-landscape',
        ):
            return cls.AWB_REPORT_XMLID_100x150
        return cls.AWB_REPORT_XMLID_A4

    def _awb_kx_barcode_img_src(self):
        """Bottom (and A4 hub) KX AWB Code128. Empty for India Post: the
        thermal label already encodes the ARN in the top barcode cell.
        """
        self.ensure_one()
        if self.fulfilment_method == 'indiapost':
            return ''
        # The shared renderer returns a nearly square PNG. Stretching that
        # across the label makes the bars thick, so draw a wide Code128 here.
        png = self._awb_wide_code128_png(self.name or '')
        if not png:
            return self._awb_barcode_png_data_uri('Code128', self.name or '')
        return 'data:image/png;base64,%s' % base64.b64encode(png).decode()

    def _awb_wide_code128_png(self, value):
        """KX AWB Code128 with bars tall enough for a handheld scanner."""
        value = (value or '').strip()
        if not value:
            return b''
        try:
            from io import BytesIO
            import barcode
            from barcode.writer import ImageWriter
            buf = BytesIO()
            barcode.get('code128', value, writer=ImageWriter()).write(buf, {
                'module_width': 0.30,
                'module_height': 12.0,
                'quiet_zone': 2.5,
                'write_text': False,
                'font_size': 0,
                'format': 'PNG',
                'dpi': 300,
            })
            return buf.getvalue()
        except Exception:
            _logger.warning(
                'Wide Code128 failed for %r', value, exc_info=True)
            return b''

    def _awb_kx_qr_img_src(self):
        """Vector KeralaXpress QR. A scaled PNG blurs on the self-print sheet.
        India Post keeps its own image.
        """
        self.ensure_one()
        svg = self._awb_kx_qr_svg(self.name or '')
        if svg:
            return 'data:image/svg+xml;base64,%s' % base64.b64encode(
                svg.encode('utf-8')).decode()
        png = self._awb_kx_qr_png(self.name or '')
        if not png:
            return self._awb_barcode_png_data_uri(
                'QR', self.name or '', width=150, height=150,
            )
        return 'data:image/png;base64,%s' % base64.b64encode(png).decode()

    def _awb_kx_qr_svg(self, value):
        """Path QR so every module stays a hard edge at print size."""
        value = (value or '').strip()
        if not value:
            return ''
        try:
            from io import BytesIO
            import qrcode
            import qrcode.image.svg
            from qrcode.constants import ERROR_CORRECT_M
            code = qrcode.QRCode(
                error_correction=ERROR_CORRECT_M,
                image_factory=qrcode.image.svg.SvgPathImage,
                box_size=10,
                border=1,
            )
            code.add_data(value)
            code.make(fit=True)
            image = code.make_image()
            buf = BytesIO()
            image.save(buf)
            svg = buf.getvalue().decode('utf-8')
            return svg if '<svg' in svg else ''
        except Exception:
            _logger.warning('KX QR SVG failed for %r', value, exc_info=True)
            return ''

    def _awb_kx_qr_png(self, value):
        """Integer-module QR so the self-print sheet does not blur the blocks."""
        value = (value or '').strip()
        if not value:
            return b''
        try:
            from io import BytesIO
            import qrcode
            from qrcode.constants import ERROR_CORRECT_M
            code = qrcode.QRCode(
                error_correction=ERROR_CORRECT_M,
                box_size=12,
                border=1,
            )
            code.add_data(value)
            code.make(fit=True)
            image = code.make_image(fill_color='black', back_color='white')
            buf = BytesIO()
            image.save(buf, format='PNG')
            return buf.getvalue()
        except Exception:
            _logger.warning('KX QR failed for %r', value, exc_info=True)
            return b''

    def _awb_label_qr_img_src(self):
        """QR already used on the A4 AWB: India Post tracking, else KX AWB."""
        self.ensure_one()
        if (
            self.fulfilment_method == 'indiapost'
            and (self.indiapost_article_number or '').strip()
        ):
            return self._awb_indiapost_qr_img_src()
        return self._awb_kx_qr_img_src()

    def _awb_label_top_barcode_value(self):
        """Top Code128 on 100×150: ARN when booked, otherwise the KX AWB."""
        self.ensure_one()
        return self.portal_indiapost_arn() or (self.name or '').strip()

    def _awb_label_top_barcode_img_src(self):
        """Scannable Code128 for the 100×150 India Post article (or KX AWB).

        Drawn at India Post sticker proportions and printed 1:1. Scaling a
        short image down to the cell makes the same scanner miss the bars.
        """
        self.ensure_one()
        value = self._awb_label_top_barcode_value()
        png = self._awb_scan_code128_png(value)
        if not png:
            return self._awb_barcode_png_data_uri('Code128', value)
        return 'data:image/png;base64,%s' % base64.b64encode(png).decode()

    def _awb_scan_code128_png(self, value):
        """Code128 about 56 mm wide with 14 mm bars.

        India Post's pre-printed stickers are about 62 × 22 mm and need bars
        at least 9 mm tall plus a quiet zone. A 13-character article at
        0.30 mm modules is ~56 mm including quiet zone, so every label can
        print it without squeezing the bars.
        """
        value = (value or '').strip()
        if not value:
            return b''
        try:
            from io import BytesIO
            import barcode
            from barcode.writer import ImageWriter
            buf = BytesIO()
            barcode.get('code128', value, writer=ImageWriter()).write(buf, {
                'module_width': 0.30,
                'module_height': 14.0,
                'quiet_zone': 2.5,
                'write_text': False,
                'font_size': 0,
                'dpi': 300,
                'format': 'PNG',
            })
            return buf.getvalue()
        except Exception:
            _logger.warning(
                'Scan Code128 failed for %r', value, exc_info=True)
            return b''

    def _awb_label_service_code(self):
        """Large mark on the 100×150 thermal label (sort letter, else KX)."""
        self.ensure_one()
        if self.fulfilment_method == 'indiapost':
            sort = self._awb_indiapost_sort_code()
            if sort:
                return sort
            article = (self.indiapost_article_type or '').strip().upper()
            if article:
                return article[0]
            return 'IP'
        return 'KX'

    def _awb_label_service_name(self):
        """Service line the seller chose, e.g. SPEED POST or KERALAXPRESS.

        At 500 g or below the barcode is still a Business Parcel article number.
        The printed name stays the selection stored on the shipment.
        """
        self.ensure_one()
        if self.fulfilment_method == 'indiapost':
            selection = self._fields['indiapost_article_type'].selection
            label = dict(selection).get(self.indiapost_article_type) or 'India Post'
            return (label or 'INDIA POST').upper()
        return 'KERALAXPRESS'

    def _awb_label_item_description(self, max_chars=96):
        """Item line for the 100×150 label: single paragraph, hard length cap.

        QWeb also CSS-clamps to two lines; this keeps unbroken strings from
        blowing the thermal page height (wkhtmltopdf ignores td max-height).
        """
        self.ensure_one()
        text = ' '.join((self.item_description or '').split())
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 1].rstrip(' ,.;:-') + '…'

    def _awb_html_currency_symbol(self):
        """ASCII-only currency mark for AWB HTML (numeric entities, never raw ₹).

        UTF-8 U+20B9 is ``E2 82 B9``. wkhtmltopdf often reads the HTML file as
        Latin-1/Windows-1252, which turns those three bytes into ``â,¹``.
        ``&#8377;`` is ASCII so it survives that parser; QWeb must t-out the
        Markup, not a Python ``'₹'`` string.
        """
        self.ensure_one()
        symbol = ''
        if self.currency_id:
            symbol = (self.currency_id.symbol or '').strip()
        if not symbol:
            return Markup('&#8377;')
        encoded = []
        for ch in symbol:
            code = ord(ch)
            if ch == '₹' or code == 0x20B9:
                encoded.append('&#8377;')
            elif 32 <= code < 128 and ch not in '&<>"\'':
                encoded.append(ch)
            else:
                encoded.append('&#%d;' % code)
        return Markup(''.join(encoded))

    def _awb_format_money(self, amount):
        """One currency symbol + 2 decimals for AWB PDFs.

        Returns Markup so ``t-out`` emits ``&#8377;299.00`` instead of a raw
        ₹ that Latin-1 wkhtmltopdf would print as â,¹. Pair with
        ``kx-awb-money`` (glyph) and ``--encoding utf-8``.
        """
        self.ensure_one()
        number = '%0.2f' % (amount or 0.0)
        return Markup('%s%s') % (self._awb_html_currency_symbol(), number)

    @api.model
    def _awb_money_font_css(self):
        """Inline @font-face so wkhtmltopdf can draw U+20B9 after entity decode.

        The font does not fix encoding: HTML must still avoid a raw ₹ byte
        sequence. Data-URI TTF can fail silently; the numeric entity is the
        encoding fix, this face is only the glyph.
        """
        path = file_path(
            'keralariders_logistics/static/src/fonts/KxAwbRupee-Bold.ttf')
        with open(path, 'rb') as handle:
            encoded = base64.b64encode(handle.read()).decode()
        return Markup(
            '@font-face{font-family:KxAwbRupee;'
            'src:url(data:font/ttf;base64,%s) format("truetype");'
            'font-weight:700;font-style:normal}'
            '.kx-awb-money{font-family:KxAwbRupee,Arial,Helvetica,sans-serif}'
            % encoded
        )

    def action_print_awb_picker(self):
        """Backend Print AWB: paper-size wizard, then the matching report."""
        return self.env['logistics.awb.print.wizard']._action_open(self)

    @api.model
    def _sale_point_from_name(self, seller, name):
        """The seller's extra pickup address, or an empty record when unnamed.

        A blank name means the seller's own address. An unknown name is an
        error so a typo cannot silently ship from the wrong place.
        """
        label = (name or '').strip()
        Location = self.env['logistics.seller.location']
        if not seller or not label:
            return Location.browse()
        point = Location.search([
            ('seller_id', '=', seller.id),
            ('name', '=ilike', label),
        ], limit=1)
        if not point:
            raise UserError(_("Unknown sale point %s.") % label)
        return point

    @api.model
    def _shipping_from_vals_for_seller(self, seller, sale_point=None):
        """Copy the pickup address onto shipment shipping_from_* fields.

        Used by create() / portal bulk upload so required shipping_from_zip is never
        left null when seller_id is set (stored compute alone is not enough on insert).
        With no sale point, the seller record is copied, as before.
        """
        if not seller:
            return {}
        if sale_point:
            if sale_point.seller_id != seller:
                raise UserError(_("That sale point belongs to another seller."))
            from_zip = (sale_point.zip or '').strip()
            street = sale_point.street or ''
            street2 = sale_point.street2 or ''
            district = sale_point.district_id
            state = sale_point.state_id
            country = sale_point.country_id or seller.country_id
            phone = (sale_point.phone or '').strip()
        else:
            from_zip = (seller.zip or '').strip() or (
                (seller.partner_id.zip or '').strip() if seller.partner_id else ''
            )
            street = seller.street or (seller.partner_id.street if seller.partner_id else '') or ''
            street2 = seller.street2 or (seller.partner_id.street2 if seller.partner_id else '') or ''
            district = seller.district_id
            state = seller.state_id or (seller.partner_id.state_id if seller.partner_id else False)
            country = seller.country_id or (seller.partner_id.country_id if seller.partner_id else False)
            phone = ''
        address = '\n'.join([street, street2]) if (street or street2) else ''
        if from_zip and not district:
            pincode_info = self.env['logistics.district'].get_district_from_pincode(from_zip)
            if pincode_info and pincode_info.get('district_id'):
                district = pincode_info['district_id']
                state = state or district.state_id
        vals = {
            'sale_point_id': sale_point.id if sale_point else False,
            'shipping_from_name': seller.name or (seller.partner_id.name if seller.partner_id else '') or '',
            'shipping_from_address': address,
            'shipping_from_zip': from_zip or False,
            'shipping_from_district_id': district.id if district else False,
            'shipping_from_state_id': state.id if state else False,
            'shipping_from_country_id': country.id if country else False,
            'shipping_from_phone': phone or False,
        }
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        Seller = self.env['logistics.seller']
        for vals in vals_list:
            # Portal creates run sudoed, so the price has to be guarded here
            # too or a crafted RPC create would simply arrive pre-priced.
            self._check_delivery_charge_write(vals)
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].sudo().next_by_code('logistics.shipment') or _('New')
            # Initial custody: package starts with the seller until DE pickup.
            vals.setdefault('custodian_type', 'seller')
            if vals.get('state') == 'cancel':
                vals['state'] = 'cancelled'
            # Ensure origin pincode/address are present before INSERT (required column).
            # A named sale point replaces the seller address. No sale point keeps
            # the previous behaviour: fill from the seller only when the zip is empty.
            if vals.get('sale_point_id'):
                point = self.env['logistics.seller.location'].browse(vals['sale_point_id']).exists()
                seller = Seller.browse(vals['seller_id']) if vals.get('seller_id') else point.seller_id
                if not point or not seller or point.seller_id != seller:
                    raise UserError(_("That sale point belongs to another seller."))
                from_vals = self._shipping_from_vals_for_seller(seller, point)
                if not from_vals.get('shipping_from_zip'):
                    raise UserError(_("That sale point needs a 6-digit pincode."))
                vals.update(from_vals)
            elif vals.get('seller_id') and not vals.get('shipping_from_zip'):
                seller = Seller.browse(vals['seller_id'])
                from_vals = self._shipping_from_vals_for_seller(seller)
                if not from_vals.get('shipping_from_zip'):
                    raise UserError(_(
                        "Update seller pickup pincode before creating shipments."
                    ))
                for key, value in from_vals.items():
                    vals.setdefault(key, value)
        shipments = super(Shipment, self).create(vals_list)
        # The stored seller compute runs on insert and would put the seller
        # address back. Write the sale-point snapshot afterwards, and do not
        # depend on the location fields, so a later edit of that address does
        # not rewrite shipments already booked.
        for vals, shipment in zip(vals_list, shipments):
            if not vals.get('sale_point_id'):
                continue
            point = shipment.sale_point_id
            if not point or point.seller_id != shipment.seller_id:
                continue
            shipment.write(self._shipping_from_vals_for_seller(shipment.seller_id, point))
        priced_by_hand = self.browse()
        for vals, shipment in zip(vals_list, shipments):
            if any(name in vals for name in DELIVERY_CHARGE_PRICE_FIELDS):
                priced_by_hand |= shipment
        priced_by_hand._sync_delivery_charge_override()
        shipments.filtered(lambda s: s.estimated_route_ids and not s.active_leg_id)._sync_active_leg()
        shipments._needs_keralaxpress_pickup()._auto_assign_pickup_executive()
        return shipments

    def write(self, vals):
        if vals.get('state') == 'cancel':
            vals = dict(vals, state='cancelled')
        # Harden: non-admins cannot freely write state via RPC/UI; use transition methods.
        if 'state' in vals and not self.env.context.get('allow_shipment_state_write'):
            is_admin = self.env.user.has_group('keralariders_logistics.group_logistics_admin')
            if not is_admin:
                raise UserError(_(
                    "Shipment status can only be changed via the dedicated action buttons "
                    "(pickup, hub receive, dispatch, deliver, etc.). "
                    "Contact a Logistics Administrator for overrides."
                ))
        self._check_delivery_charge_write(vals)
        res = super().write(vals)
        if any(name in vals for name in DELIVERY_CHARGE_PRICE_FIELDS):
            self._sync_delivery_charge_override()
        return res

    def _write_with_state(self, vals):
        """Internal helper for transition methods that may update state."""
        return self.with_context(allow_shipment_state_write=True).write(vals)

    # -------------------------------------------------------------------------
    # Custody
    # Custody after DE "drop at hub" stays with DE until hub manager receive
    # scan — that receive is the source of truth that sets custodian_type=hub.
    # -------------------------------------------------------------------------
    custodian_type = fields.Selection([
        ('seller', 'Seller'),
        ('de', 'Delivery Executive'),
        ('hub', 'Hub'),
        ('customer', 'Customer'),
    ], string='Custodian', default='seller', tracking=True, index=True)
    custodian_de_id = fields.Many2one(
        'logistics.delivery.executive',
        string='Custodian DE',
        tracking=True,
    )
    current_hub_id = fields.Many2one('logistics.hub', string='Current Hub', tracking=True, index=True)
    custodian_display = fields.Char(
        string='Custodian',
        compute='_compute_custodian_display',
        store=True,
        help='Readable custodian for list views, e.g. "Hub: Ernakulam" or "DE: Ashik".',
    )
    active_leg_id = fields.Many2one('logistics.shipment.estimated.route', string='Active Route Leg')
    route_locked = fields.Boolean(
        string='Route Locked',
        default=False,
        help='When set, estimated route is not recomputed (ops have started). Admins can force recompute.',
    )
    event_ids = fields.One2many('logistics.shipment.event', 'shipment_id', string='Custody Events')
    event_count = fields.Integer(compute='_compute_event_count')

    @api.depends('event_ids')
    def _compute_event_count(self):
        for rec in self:
            rec.event_count = len(rec.event_ids)

    @api.depends('custodian_type', 'custodian_de_id', 'custodian_de_id.name', 'current_hub_id', 'current_hub_id.name')
    def _compute_custodian_display(self):
        for rec in self:
            ctype = rec.custodian_type
            if ctype == 'hub':
                rec.custodian_display = (
                    f"Hub: {rec.current_hub_id.name}" if rec.current_hub_id else 'Hub'
                )
            elif ctype == 'de':
                rec.custodian_display = (
                    f"DE: {rec.custodian_de_id.name}" if rec.custodian_de_id else 'Delivery Executive'
                )
            elif ctype == 'customer':
                rec.custodian_display = 'Customer'
            elif ctype == 'seller':
                rec.custodian_display = 'Seller'
            else:
                rec.custodian_display = False

    def _lock_route(self):
        self.filtered(lambda s: not s.route_locked).write({'route_locked': True})

    def _create_custody_event(self, event_type, to_custodian=None, hub=None, actor_de=None,
                              scanned_code=None, note=None, leg=None):
        """Create a custody event for each shipment in self."""
        Event = self.env['logistics.shipment.event']
        for shipment in self:
            Event.create({
                'shipment_id': shipment.id,
                'event_type': event_type,
                'event_time': fields.Datetime.now(),
                'actor_user_id': self.env.user.id,
                'actor_de_id': actor_de.id if actor_de else False,
                'hub_id': hub.id if hub else (shipment.current_hub_id.id if shipment.current_hub_id else False),
                'leg_id': leg.id if leg else (shipment.active_leg_id.id if shipment.active_leg_id else False),
                'from_custodian_type': shipment.custodian_type,
                'to_custodian_type': to_custodian or shipment.custodian_type,
                'scanned_code': scanned_code,
                'note': note,
            })

    # -------------------------------------------------------------------------
    # Public / portal tracking helpers
    # -------------------------------------------------------------------------
    _TRACKING_PROGRESS_STEPS = [
        ('order_placed', 'Order Placed'),
        ('picked_up', 'Picked Up'),
        ('at_hub', 'At Hub'),
        ('in_transit', 'In Transit'),
        ('out_for_delivery', 'Out for Delivery'),
        ('delivered', 'Delivered'),
    ]

    # Map shipment.state → progress step index (0-based). -1 = terminal non-delivery.
    _STATE_TO_PROGRESS_INDEX = {
        'order_added': 0,
        'pickup_requested': 0,
        'picked': 1,
        'at_source_hub': 2,
        'at_central_hub': 2,
        'at_destination_hub': 2,
        'in_transit': 3,
        'out_for_delivery': 4,
        'delivery_failed': 4,
        'delivered': 5,
        'cancelled': -1,
        # Return journey reuses hub progress steps after pickup
        'return_requested': 0,
        'return_picked': 1,
        'returned': 5,
    }

    _ACTIVITY_TYPE_TODO = 'mail.mail_activity_data_todo'

    is_return_journey = fields.Boolean(
        string='Return Journey',
        default=False,
        copy=False,
        tracking=True,
        help='When set, the package is on a reverse path: '
             'customer pickup → hubs → seller.',
    )

    # Customer-facing timeline labels (avoid internal ops / billing jargon).
    _PUBLIC_TIMELINE_LABELS = {
        'order_added': 'Order Placed',
        'pickup_requested': 'Pickup Requested',
        'pickup_scan': 'Picked Up',
        'dropped_at_hub': 'Dropped at Hub',
        'hub_receive': 'Received at Hub',
        'hub_dispatch': 'Dispatched from Hub',
        'depart_hub': 'Departed Hub',
        'de_self_assign': 'Assigned for Delivery',
        'leg_assign': 'Assigned',
        'de_accept_assignment': 'Accepted by Delivery Executive',
        'de_reject_assignment': 'Assignment Rejected',
        'central_pass_through': 'Passed via Hub',
        'skip_hub_local': 'Out for Local Delivery',
        'out_for_delivery': 'Out for Delivery',
        'delivery_failed': 'Delivery failed',
        'delivered': 'Delivered',
        'return_requested': 'Return requested',
        'returned': 'Returned to sender',
        'cancelled': 'Cancelled',
        'status_override': 'Status Updated',
        'note': 'Update',
        # India Post scans. Deliberately carrier-neutral wording: the customer
        # does not need to know which network moved the parcel.
        'indiapost_pickup_scheduled': 'Pickup Scheduled',
        'indiapost_booked': 'Shipment Booked',
        'indiapost_transit_scan': 'In Transit',
    }
    _PUBLIC_RETURN_TIMELINE_LABELS = {
        'pickup_scan': 'Picked up for return',
        'out_for_delivery': 'Out for delivery to sender',
        'returned': 'Returned to sender',
        'return_requested': 'Return requested',
    }
    _PUBLIC_STATUS_LABELS = {
        'order_added': 'Order Placed',
        'pickup_requested': 'Pickup Requested',
        'picked': 'Picked Up',
        'in_transit': 'In Transit',
        'at_source_hub': 'At Source Hub',
        'at_central_hub': 'At Central Hub',
        'at_destination_hub': 'At Destination Hub',
        'out_for_delivery': 'Out for Delivery',
        'delivery_failed': 'Delivery Failed',
        'delivered': 'Delivered',
        'cancelled': 'Cancelled',
        'return_requested': 'Return requested',
        'return_picked': 'Picked up for return',
        'returned': 'Returned to sender',
    }

    def _format_tracking_datetime(self, value):
        """Format a datetime (or date) for public tracking display."""
        self.ensure_one()
        if not value:
            return ''
        if isinstance(value, str):
            value = fields.Datetime.from_string(value)
        # Date-only (no time) — format without time
        if not hasattr(value, 'hour'):
            return value.strftime('%d %b %Y')
        local_dt = fields.Datetime.context_timestamp(self, value)
        return local_dt.strftime('%d %b %Y, %I:%M %p')

    def get_tracking_status_label(self):
        """Customer-facing status badge/panel label for /track."""
        self.ensure_one()
        label = self._PUBLIC_STATUS_LABELS.get(self.state)
        if label:
            if self.is_return_journey and self.state == 'out_for_delivery':
                return _('Out for delivery to sender')
            return _(label)
        return dict(self._fields['state'].selection).get(self.state, self.state)

    def _public_timeline_label(self, event_type, is_return=None):
        """Neutral customer-facing label for a timeline event type."""
        if is_return is None:
            is_return = self.is_return_journey
        if is_return and event_type in self._PUBLIC_RETURN_TIMELINE_LABELS:
            return _(self._PUBLIC_RETURN_TIMELINE_LABELS[event_type])
        if event_type in self._PUBLIC_TIMELINE_LABELS:
            return _(self._PUBLIC_TIMELINE_LABELS[event_type])
        labels = dict(self.env['logistics.shipment.event']._fields['event_type'].selection)
        return labels.get(event_type, event_type)

    def _sanitize_public_timeline_detail(self, detail):
        """Strip billing jargon, actor names, and internal ops copy from /track details.

        Rewrites or drops legacy notes that mention wallet / free-return billing,
        "by <Name>" actor segments, or DE/QR claim jargon so customers only see
        hub names, status-safe notes, and COD facts without who collected.
        """
        if not detail:
            return ''
        text = detail.strip()
        if not text:
            return ''

        def _clean_fragment(part):
            part = (part or '').strip()
            if not part:
                return ''

            # Soften / drop known internal ops phrases (label already covers self-assign).
            part = re.sub(
                r'(?i)^DE self-assigned via QR/?claim\.?$',
                '',
                part,
            )
            part = re.sub(
                r'(?i)^Assigned to\s+.+?\s+for\s+.+?\s+leg\.?$',
                '',
                part,
            )
            part = re.sub(
                r'(?i)^Local same-district delivery\s*[—\-]\s*hub inventory skipped\.?$',
                '',
                part,
            )
            part = re.sub(
                r'(?i)^Physical pass-through at\s+(.+?)\s+recorded\.?$',
                r'\1',
                part,
            )
            part = re.sub(
                r'(?i)^Cancelled by\s+[^.]+\.?$',
                '',
                part,
            )
            part = part.strip()
            if not part:
                return ''

            # "by Ashik - cash collected" / "by Ashik — cash collected" → keep fact only
            if re.match(r'(?i)^by\s+.+?\s*[-–—]\s*cash collected$', part):
                return 'Cash collected'
            if re.match(r'(?i)^cash collected$', part):
                return 'Cash collected'

            # Drop pure "by <Name>" actor fragments (and trailing dash variants)
            if re.match(r'(?i)^by\s+\S', part):
                # Keep non-name remainder after "by Name - "
                remainder = re.sub(
                    r'(?i)^by\s+[^·•\n-]+?\s*[-–—]\s*',
                    '',
                    part,
                ).strip()
                if remainder and remainder.lower() != part.lower():
                    if remainder.lower() == 'cash collected':
                        return 'Cash collected'
                    return remainder
                return ''

            # Inline " … by Name" (legacy notes without · separators)
            part = re.sub(
                r'(?i)\s+by\s+[A-Za-z][A-Za-z .\'-]{0,60}$',
                '',
                part,
            ).strip()
            return part

        fragments = [
            _clean_fragment(p)
            for p in re.split(r'\s*[·•]\s*', text)
        ]
        fragments = [f for f in fragments if f]

        billing_markers = (
            'wallet',
            'no charge',
            'free —',
            'free -',
            'free return',
            '(free',
            'no wallet',
            'seller-initiated',
            'hub custody',
        )
        kept = []
        for part in fragments:
            part_lower = part.lower()
            if any(marker in part_lower for marker in billing_markers):
                continue
            kept.append(part)
        return ' · '.join(kept)

    def get_tracking_origin_label(self):
        """Human-readable origin: district/state, else source hub, else pincode."""
        self.ensure_one()
        parts = []
        if self.shipping_from_district_id:
            parts.append(self.shipping_from_district_id.name)
        elif self.source_hub_id:
            parts.append(self.source_hub_id.name)
        if self.shipping_from_state_id:
            parts.append(self.shipping_from_state_id.name)
        if parts:
            return ', '.join(parts)
        return self.shipping_from_zip or _('—')

    def get_tracking_destination_label(self):
        """Human-readable destination: district/state, else dest hub, else pincode."""
        self.ensure_one()
        parts = []
        if self.shipping_to_district_id:
            parts.append(self.shipping_to_district_id.name)
        elif self.destination_hub_id:
            parts.append(self.destination_hub_id.name)
        if self.shipping_to_state_id:
            parts.append(self.shipping_to_state_id.name)
        if parts:
            return ', '.join(parts)
        return self.shipping_to_zip or _('—')

    def get_tracking_delivery_display(self):
        """Label + value for the delivery date panel (actual vs estimated)."""
        self.ensure_one()
        delivered_at = self.delivered_on or self.actual_delivery_date

        if self.state == 'returned':
            return {
                'label': _('Returned on'),
                'value': self._format_tracking_datetime(delivered_at) if delivered_at else _('Returned'),
                'is_delivered': True,
            }

        # Mid return journey: do not show the original outbound "Delivered on".
        if self.is_return_journey and self.state not in ('delivered', 'returned'):
            if self.estimated_delivery_date:
                return {
                    'label': _('Estimated return'),
                    'value': self.estimated_delivery_date.strftime('%d %b %Y'),
                    'is_delivered': False,
                }
            return {
                'label': _('Return in progress'),
                'value': False,
                'is_delivered': False,
            }

        if self.state == 'delivered' or delivered_at:
            return {
                'label': _('Delivered on'),
                'value': self._format_tracking_datetime(delivered_at) if delivered_at else _('Delivered'),
                'is_delivered': True,
            }
        if self.estimated_delivery_date:
            return {
                'label': _('Estimated Delivery'),
                'value': self.estimated_delivery_date.strftime('%d %b %Y'),
                'is_delivered': False,
            }
        return {
            'label': _('Estimated Delivery'),
            'value': False,  # omit "Pending" in UI
            'is_delivered': False,
        }

    def get_tracking_progress_steps(self):
        """Vertical journey steps with done / current / pending status."""
        self.ensure_one()
        current_idx = self._STATE_TO_PROGRESS_INDEX.get(self.state, 0)
        steps = []
        for idx, (_key, label) in enumerate(self._TRACKING_PROGRESS_STEPS):
            if self.state == 'delivered':
                status = 'done'
            elif current_idx < 0:
                # Cancelled / return: mark early steps done when we know pickup happened
                if idx == 0:
                    status = 'done'
                elif idx == 1 and (self.picked_on or self.state in ('return_picked', 'returned')):
                    status = 'done'
                else:
                    status = 'pending'
            elif idx < current_idx:
                status = 'done'
            elif idx == current_idx:
                status = 'current'
            else:
                status = 'pending'
            steps.append({
                'key': _key,
                'label': label,
                'status': status,
            })
        return steps

    def _synthesize_tracking_timeline(self, public=False):
        """Minimal timeline from known dates/state when no custody events exist.

        Only include steps we can back with real timestamps (or current state),
        so delivered packages never show an empty history.
        When public=True, omit DE names from synthesized detail lines.
        """
        self.ensure_one()
        entries = []
        order_dt = self.create_date
        if not order_dt and self.order_date:
            order_dt = fields.Datetime.to_datetime(self.order_date)
        if order_dt:
            entries.append({
                'label': _('Order Placed'),
                'time': order_dt,
                'time_display': self._format_tracking_datetime(order_dt),
                'detail': '',
                'event_type': 'order_added',
            })

        if self.pickup_requested_on:
            entries.append({
                'label': _('Pickup Requested'),
                'time': self.pickup_requested_on,
                'time_display': self._format_tracking_datetime(self.pickup_requested_on),
                'detail': '',
                'event_type': 'pickup_requested',
            })

        past_pickup_states = (
            'picked', 'in_transit', 'at_source_hub', 'at_central_hub',
            'at_destination_hub', 'out_for_delivery', 'delivered',
            'return_picked', 'returned',
        )
        if self.picked_on or self.state in past_pickup_states:
            picked_dt = self.picked_on or order_dt or self.write_date
            detail = self.source_hub_id.name if self.source_hub_id else ''
            entries.append({
                'label': _('Picked Up'),
                'time': picked_dt,
                'time_display': self._format_tracking_datetime(picked_dt),
                'detail': detail,
                'event_type': 'pickup_scan',
            })

        # Current hub / in-transit status (only when not yet delivered)
        if self.state in ('at_source_hub', 'at_central_hub', 'at_destination_hub', 'in_transit'):
            hub = self.current_hub_id
            if self.state == 'at_source_hub':
                hub_label = _('At Source Hub')
                hub = hub or self.source_hub_id
            elif self.state == 'at_central_hub':
                hub_label = _('At Central Hub')
            elif self.state == 'at_destination_hub':
                hub_label = _('At Destination Hub')
                hub = hub or self.destination_hub_id
            else:
                hub_label = _('In Transit')
            hub_dt = self.write_date or self.picked_on or order_dt
            entries.append({
                'label': hub_label,
                'time': hub_dt,
                'time_display': self._format_tracking_datetime(hub_dt),
                'detail': hub.name if hub else '',
                'event_type': 'hub_receive' if self.state != 'in_transit' else 'depart_hub',
            })

        if self.state == 'out_for_delivery':
            de_name = self.delivery_executive_id.name if self.delivery_executive_id else ''
            ofd_dt = self.write_date or self.picked_on or order_dt
            ofd_detail = ''
            if de_name and not public:
                ofd_detail = _('by %s') % de_name
            entries.append({
                'label': _('Out for Delivery'),
                'time': ofd_dt,
                'time_display': self._format_tracking_datetime(ofd_dt),
                'detail': ofd_detail,
                'event_type': 'out_for_delivery',
            })

        delivered_at = self.delivered_on or self.actual_delivery_date
        if self.state == 'returned':
            entries.append({
                'label': _('Returned to sender'),
                'time': delivered_at or self.write_date,
                'time_display': self._format_tracking_datetime(delivered_at or self.write_date),
                'detail': '',
                'event_type': 'returned',
            })
        elif self.state == 'delivered' or (delivered_at and not self.is_return_journey):
            entries.append({
                'label': _('Delivered'),
                'time': delivered_at or self.write_date,
                'time_display': self._format_tracking_datetime(delivered_at or self.write_date),
                'detail': '',
                'event_type': 'delivered',
            })

        if self.state == 'cancelled':
            entries.append({
                'label': _('Cancelled'),
                'time': self.write_date,
                'time_display': self._format_tracking_datetime(self.write_date),
                'detail': '',
                'event_type': 'cancelled',
            })

        return entries

    # Advancement rank for collapsing same-minute clusters (higher = more advanced).
    _TIMELINE_EVENT_RANK = {
        'order_added': 10,
        'pickup_requested': 20,
        'pickup_scan': 30,
        'dropped_at_hub': 40,
        'hub_receive': 50,
        'central_pass_through': 55,
        'hub_dispatch': 60,
        'depart_hub': 65,
        'leg_assign': 70,
        'de_accept_assignment': 72,
        'de_reject_assignment': 71,
        'de_self_assign': 75,
        'out_for_delivery': 80,
        'delivery_failed': 85,
        'delivered': 90,
        'return_requested': 92,
        'returned': 96,
        'cancelled': 95,
        'status_override': 50,
        'note': 5,
        'skip_hub_local': 78,
    }

    def _timeline_minute_key(self, value):
        """Local (year, month, day, hour, minute) for same-minute clustering."""
        if not value:
            return None
        if isinstance(value, str):
            value = fields.Datetime.from_string(value)
        if not hasattr(value, 'hour'):
            return (value.year, value.month, value.day, 0, 0)
        local_dt = fields.Datetime.context_timestamp(self, value)
        return (local_dt.year, local_dt.month, local_dt.day, local_dt.hour, local_dt.minute)

    def _merge_timeline_cluster(self, cluster):
        """Collapse a same-minute cluster into one entry.

        Title = most advanced status; earlier labels + hub/actor notes go in detail.
        """
        if len(cluster) == 1:
            return cluster[0]

        def _rank(entry):
            return self._TIMELINE_EVENT_RANK.get(entry.get('event_type'), 50)

        def _time_sort_key(entry):
            return entry.get('time') or fields.Datetime.from_string('1970-01-01 00:00:00')

        primary = max(cluster, key=lambda e: (_rank(e), _time_sort_key(e)))
        earlier_labels = [
            e.get('label') for e in cluster
            if e is not primary and e.get('label')
        ]
        detail_parts = []
        if earlier_labels:
            detail_parts.append(' · '.join(earlier_labels))
        for e in cluster:
            detail = (e.get('detail') or '').strip()
            if detail and detail not in detail_parts:
                detail_parts.append(detail)

        merged = dict(primary)
        merged['detail'] = ' · '.join(detail_parts) if detail_parts else ''
        # Prefer the latest timestamp in the cluster for display consistency
        latest = max(cluster, key=_time_sort_key)
        if latest.get('time'):
            merged['time'] = latest['time']
            merged['time_display'] = self._format_tracking_datetime(latest['time'])
        return merged

    def _collapse_same_minute_timeline(self, entries):
        """Merge consecutive timeline items that share the same local minute."""
        if not entries or len(entries) < 2:
            return entries

        collapsed = []
        cluster = [entries[0]]
        for entry in entries[1:]:
            prev_key = self._timeline_minute_key(cluster[-1].get('time'))
            curr_key = self._timeline_minute_key(entry.get('time'))
            if prev_key is not None and curr_key is not None and prev_key == curr_key:
                cluster.append(entry)
            else:
                collapsed.append(self._merge_timeline_cluster(cluster))
                cluster = [entry]
        collapsed.append(self._merge_timeline_cluster(cluster))
        return collapsed

    def get_tracking_timeline(self, newest_first=False, public=False):
        """Timeline entries for public track / DE portal.

        Prefer real custody events; otherwise synthesize from known dates/state.
        Default order is chronological (oldest → newest).
        Consecutive same-minute items are collapsed into one history entry.

        When public=True (/track only): customer-facing labels, no actor names,
        and sanitized notes (billing / "by Name" / QR-claim jargon stripped).
        Portal callers should leave public=False so DE/hub names remain visible.
        """
        self.ensure_one()
        if self.event_ids:
            type_labels = dict(
                self.env['logistics.shipment.event']._fields['event_type'].selection
            )
            events = self.event_ids.sorted(
                key=lambda e: (e.event_time, e.id),
            )
            return_start = False
            return_req = self.event_ids.filtered(
                lambda e: e.event_type == 'return_requested'
            ).sorted(lambda e: (e.event_time, e.id))[:1]
            if return_req:
                return_start = return_req.event_time
            entries = []
            for event in events:
                is_return_event = bool(
                    event.event_type in ('return_requested', 'returned')
                    or (return_start and event.event_time >= return_start)
                    or (
                        self.is_return_journey
                        and not return_start
                        and event.event_type in (
                            'pickup_scan', 'out_for_delivery', 'hub_receive',
                            'hub_dispatch', 'depart_hub', 'dropped_at_hub',
                            'de_self_assign', 'skip_hub_local',
                        )
                    )
                )
                detail = event.get_timeline_detail(public=public) or ''
                if public:
                    label = self._public_timeline_label(
                        event.event_type, is_return=is_return_event
                    )
                    detail = self._sanitize_public_timeline_detail(detail)
                else:
                    label = type_labels.get(event.event_type, event.event_type)
                entries.append({
                    'label': label,
                    'time': event.event_time,
                    'time_display': self._format_tracking_datetime(event.event_time),
                    'detail': detail,
                    'event_type': event.event_type,
                })
        else:
            entries = self._synthesize_tracking_timeline(public=public)
            if public:
                for entry in entries:
                    entry['label'] = self._public_timeline_label(
                        entry.get('event_type'),
                        is_return=self.is_return_journey and entry.get('event_type') in (
                            'return_requested', 'returned', 'pickup_scan', 'out_for_delivery',
                        ),
                    )
                    entry['detail'] = self._sanitize_public_timeline_detail(
                        entry.get('detail') or ''
                    )

        entries = self._collapse_same_minute_timeline(entries)
        if public:
            for entry in entries:
                entry['detail'] = self._sanitize_public_timeline_detail(
                    entry.get('detail') or ''
                )

        if newest_first:
            entries = list(reversed(entries))
        return entries

    # -------------------------------------------------------------------------
    # Route leg helpers (Phase 2)
    # -------------------------------------------------------------------------
    def _get_next_actionable_leg(self):
        """First leg still in planned / assigned / in_progress."""
        self.ensure_one()
        return self.estimated_route_ids.sorted('sequence').filtered(
            lambda l: l.state in ('planned', 'assigned', 'in_progress')
        )[:1]

    def _get_claimable_leg(self, de=None):
        """Active/next leg that can be claimed at a hub (unassigned, or assigned to this DE)."""
        self.ensure_one()
        leg = self.active_leg_id
        if not leg or leg.state in ('done', 'skipped'):
            leg = self._get_next_actionable_leg()
        # A delivery or hub transfer can be marked in progress while the
        # parcel is still on the hub shelf. That is still waiting to be taken.
        hub_held = self.custodian_type == 'hub' and bool(self.current_hub_id)
        claimable = ('planned', 'assigned')
        if hub_held and leg and leg.operation_type in ('delivery', 'hub_transfer'):
            claimable = ('planned', 'assigned', 'in_progress')
        if not leg or leg.state not in claimable:
            return self.env['logistics.shipment.estimated.route']
        if not leg.assigned_de_id:
            return leg
        if de and leg.assigned_de_id == de:
            return leg
        # The previous rider never took the parcel out of the hub.
        if hub_held and leg.operation_type in ('delivery', 'hub_transfer'):
            return leg
        return self.env['logistics.shipment.estimated.route']

    def _kx_close_legs_already_at_hub(self):
        """Close inbound legs the parcel has already finished.

        Pickup stays the active leg until the hub scans the AWB. Receiving
        at the destination hub used to complete only that pickup, then
        leave the hub-transfer planned even though the parcel was already
        there. The destination hub then tried to assign a driver, and the
        delivery executive had no Take Custody action.
        """
        for shipment in self:
            if shipment.custodian_type != 'hub' or not shipment.current_hub_id:
                continue
            hub = shipment.current_hub_id
            for leg in shipment.estimated_route_ids.sorted('sequence'):
                if leg.state not in ('planned', 'assigned', 'in_progress'):
                    continue
                arrived = leg.operation_type == 'pickup' or (
                    leg.operation_type == 'hub_transfer' and leg.to_hub_id == hub
                )
                if not arrived:
                    break
                leg.write({
                    'state': 'done',
                    'completed_at': leg.completed_at or fields.Datetime.now(),
                })

    def _sync_active_leg(self):
        """Point active_leg_id at the next actionable leg (or False)."""
        self._kx_close_legs_already_at_hub()
        for shipment in self:
            next_leg = shipment._get_next_actionable_leg()
            if shipment.active_leg_id != next_leg:
                shipment.active_leg_id = next_leg.id if next_leg else False

    @api.model
    def _de_eligible_for_operation(self, de, operation_type):
        """Role check: if any role flag is set, enforce; if none set, allow all."""
        if not de:
            return False
        has_any_role = de.is_pickup or de.is_driver or de.is_delivery or de.is_manager
        if not has_any_role:
            return True
        if operation_type == 'pickup':
            return bool(de.is_pickup)
        if operation_type == 'hub_transfer':
            # A hub often has no separate driver. Its delivery riders carry
            # the parcel to the next hub.
            return bool(de.is_driver or de.is_delivery)
        if operation_type == 'delivery':
            return bool(de.is_delivery)
        return False

    def _de_eligible_for_leg(self, de, leg):
        self.ensure_one()
        if not de or not leg:
            return False
        return self._de_eligible_for_operation(de, leg.operation_type)

    def _needs_keralaxpress_pickup(self):
        """The subset of ``self`` whose first pickup is a KeralaXpress job.

        India Post collects outbound articles from the seller's own premises,
        so those must never reach a KeralaXpress pickup executive — a phantom
        pickup task in a DE's queue for a parcel the postman is coming for.
        A return journey is the exception: the article is already with the
        customer and only a KeralaXpress executive can collect it, whatever
        carrier took it out. Hub-network shipments are unaffected.
        """
        return self.filtered(
            lambda s: s.fulfilment_method != 'indiapost' or s.is_return_journey
        )

    def _auto_assign_pickup_executive(self):
        """Assign pickup DE from origin pincode; set pickup leg assigned_de_id when possible.

        Does not block create when no matching DE exists. Never overwrites an
        already-set pickup_executive_id. Distinct from delivery_executive_id (last-mile).
        India Post shipments are skipped: see :meth:`_needs_keralaxpress_pickup`.
        """
        DE = self.env['logistics.delivery.executive']
        for shipment in self._needs_keralaxpress_pickup():
            if shipment.pickup_executive_id:
                de = shipment.pickup_executive_id
            else:
                pickup_zip = (
                    shipment.shipping_to_zip
                    if shipment.is_return_journey
                    else shipment.shipping_from_zip
                )
                if not pickup_zip:
                    continue
                de = DE.get_assigned_executive_for_pincode(pickup_zip, 'pickup')
                if not de:
                    continue
                shipment.pickup_executive_id = de.id

            pickup_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'pickup' and l.state != 'done'
            )[:1]
            if (
                pickup_leg
                and de
                and not pickup_leg.assigned_de_id
                and shipment._de_eligible_for_leg(de, pickup_leg)
            ):
                # Soft assign (planned → assigned); do not raise on create/bulk.
                pickup_leg.write({
                    'assigned_de_id': de.id,
                    'state': 'assigned' if pickup_leg.state == 'planned' else pickup_leg.state,
                })
        return True

    def _pickup_origin_zip(self):
        """Pincode where first pickup happens (seller outbound, consignee on return)."""
        self.ensure_one()
        return (
            self.shipping_to_zip
            if self.is_return_journey
            else self.shipping_from_zip
        )

    def _get_eligible_pickup_executives(self):
        """Pickup-capable DEs for this shipment's origin, with hub/district fallback.

        Prefer DEs covering the seller/origin pincode via assigned_pickup_pincodes.
        Fall back to active pickup DEs whose pincodes overlap the source hub's
        pincodes, then the hub district, then all active pickup-eligible DEs.
        """
        self.ensure_one()
        DE = self.env['logistics.delivery.executive']
        all_pickup = DE.search([('active', '=', True)]).filtered(
            lambda d: self._de_eligible_for_operation(d, 'pickup')
        )
        if not all_pickup:
            return DE.browse()

        pickup_zip = self._pickup_origin_zip()
        if pickup_zip:
            pin = self.env['logistics.pincode'].search([('name', '=', pickup_zip)], limit=1)
            if pin:
                by_pin = all_pickup.filtered(lambda d: pin in d.assigned_pickup_pincodes)
                if by_pin:
                    return by_pin

        hub = self.source_hub_id
        if hub and hub.pincode_ids:
            hub_pins = hub.pincode_ids
            by_hub = all_pickup.filtered(
                lambda d: bool(d.assigned_pickup_pincodes & hub_pins)
            )
            if by_hub:
                return by_hub

        if hub and hub.district_id:
            # logistics.pincode.district_id is a non-stored compute — never search on it.
            # Match stored district_name (CSV), including Kasargod/Kasaragod aliases.
            name_keys = hub._district_name_match_keys(hub.district_id.name)
            name_domain = []
            for key in sorted(name_keys):
                if name_domain:
                    name_domain = ['|'] + name_domain
                name_domain.append(('district_name', '=ilike', key))
            district_pins = (
                self.env['logistics.pincode'].search(name_domain)
                if name_domain else self.env['logistics.pincode']
            )
            if district_pins:
                by_district = all_pickup.filtered(
                    lambda d: bool(d.assigned_pickup_pincodes & district_pins)
                )
                if by_district:
                    return by_district

        return all_pickup

    def action_assign_pickup_executive(self, delivery_executive, note=None):
        """Hub manager / ops: assign (or re-assign) pickup DE before first pickup.

        Sets pickup_executive_id and soft-assigns the pickup leg (planned/assigned).
        Re-assignment is allowed while shipment is still awaiting pickup.
        """
        if not delivery_executive:
            raise UserError(_("A delivery executive is required for pickup assignment."))
        if not delivery_executive.active:
            raise UserError(_("Delivery executive %s is inactive.") % delivery_executive.name)

        for shipment in self:
            if not shipment._needs_keralaxpress_pickup():
                raise UserError(
                    _("Shipment %s travels by India Post, which collects "
                      "directly from the seller, so there is no KeralaXpress "
                      "pickup to assign. Divert it to the hub network first if "
                      "a KeralaXpress executive really has to collect it.")
                    % shipment.name
                )
            outbound_ok = shipment.state in ('pickup_requested', 'order_added')
            return_ok = shipment.state == 'return_requested' and shipment.is_return_journey
            if not (outbound_ok or return_ok):
                raise UserError(
                    _("Shipment %s cannot assign pickup from state '%s'.")
                    % (shipment.name, shipment.state)
                )
            if not shipment._de_eligible_for_operation(delivery_executive, 'pickup'):
                raise UserError(
                    _("Delivery executive %s is not eligible for pickup.")
                    % delivery_executive.name
                )

            shipment._sync_active_leg()
            pickup_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'pickup' and l.state != 'done'
            )[:1]
            if not pickup_leg and shipment.active_leg_id and shipment.active_leg_id.operation_type == 'pickup':
                pickup_leg = shipment.active_leg_id

            if pickup_leg:
                if pickup_leg.state == 'done':
                    raise UserError(
                        _("Pickup leg on shipment %s is already completed.")
                        % shipment.name
                    )
                # Soft assign / reassign (not yet picked at shipment level)
                leg_vals = {
                    'assigned_de_id': delivery_executive.id,
                    'state': 'assigned',
                }
                if pickup_leg.state == 'in_progress':
                    # Not yet marked picked — reset start so the new DE owns the leg
                    leg_vals['started_at'] = False
                pickup_leg.write(leg_vals)
                shipment.active_leg_id = pickup_leg.id

            shipment.pickup_executive_id = delivery_executive.id
            shipment._create_custody_event(
                'leg_assign',
                to_custodian=shipment.custodian_type,
                actor_de=delivery_executive,
                note=note or _(
                    "Pickup assigned to %s."
                ) % delivery_executive.name,
                leg=pickup_leg,
            )
        return True

    def _assign_leg_de(self, leg, de, start=False):
        """Assign DE to a leg and optionally start it.

        Soft reassignment is allowed while the leg is still planned/assigned
        (pending accept). Once in_progress, another DE cannot take over here.
        """
        self.ensure_one()
        if not leg or not de:
            raise UserError(_("Leg and delivery executive are required for assignment."))
        if not self._de_eligible_for_leg(de, leg):
            raise UserError(
                _("Delivery executive %s is not eligible for %s legs.")
                % (de.name, leg.operation_type)
            )
        hub_still_holds = self.custodian_type == 'hub' and bool(self.current_hub_id)
        waiting_at_hub = (
            hub_still_holds
            and leg.state == 'in_progress'
            and leg.operation_type in ('delivery', 'hub_transfer')
        )
        if (
            leg.assigned_de_id
            and leg.assigned_de_id != de
            and leg.state not in ('planned', 'assigned')
            and not waiting_at_hub
        ):
            raise UserError(
                _("Leg '%s' is already assigned to %s.")
                % (leg.name, leg.assigned_de_id.name)
            )
        vals = {
            'assigned_de_id': de.id,
            'state': 'in_progress' if start else 'assigned',
        }
        if start:
            vals['started_at'] = fields.Datetime.now()
        else:
            vals['started_at'] = False
        leg.write(vals)
        self.active_leg_id = leg.id
        return leg

    def _start_leg(self, leg, de=None):
        self.ensure_one()
        if not leg:
            return
        vals = {
            'state': 'in_progress',
            'started_at': leg.started_at or fields.Datetime.now(),
        }
        if de:
            vals['assigned_de_id'] = de.id
        leg.write(vals)
        self.active_leg_id = leg.id

    def _complete_leg(self, leg=None):
        """Mark leg done and advance active_leg_id."""
        self.ensure_one()
        leg = leg or self.active_leg_id
        if leg and leg.state != 'done':
            leg.write({
                'state': 'done',
                'completed_at': fields.Datetime.now(),
            })
        self._sync_active_leg()

    def can_de_self_assign(self, de):
        """Whether DE may claim this shipment via QR/self-assign at a hub."""
        self.ensure_one()
        self._sync_active_leg()
        if not de or not de.active:
            return False
        if self.custodian_type != 'hub' or not self.current_hub_id:
            return False
        if self.state in ('delivered', 'cancelled', 'returned'):
            return False
        leg = self._get_claimable_leg(de)
        if not leg:
            return False
        # Only hub_transfer / delivery are claimed from hub inventory
        if leg.operation_type == 'pickup':
            return False
        # Leg from_hub should match current hub when set
        if leg.from_hub_id and leg.from_hub_id != self.current_hub_id:
            return False
        return self._de_eligible_for_leg(de, leg)

    def action_de_self_assign(self, de, scanned_code=None, note=None):
        """DE claims package at hub for the next hop; transfers custody via hub dispatch."""
        if not de:
            raise UserError(_("A delivery executive is required to self-assign."))
        for shipment in self:
            if not shipment.can_de_self_assign(de):
                raise UserError(
                    _("You are not eligible to self-assign shipment %s.")
                    % shipment.name
                )
            leg = shipment._get_claimable_leg(de)
            if not leg:
                raise UserError(_("No claimable route leg on shipment %s.") % shipment.name)

            shipment._assign_leg_de(leg, de, start=True)
            for_delivery = leg.operation_type == 'delivery'
            # Reuse hub dispatch custody transition; log as de_self_assign
            shipment.action_hub_dispatch(
                delivery_executive=de,
                hub=shipment.current_hub_id,
                scanned_code=scanned_code or shipment.name,
                note=note or _("DE self-assigned via QR/claim."),
                for_delivery=for_delivery,
                skip_leg_assign=True,
                event_type_override='de_self_assign',
            )
        return True

    def action_request_return(self):
        """Seller-initiated return: reverse route customer → hubs → seller.

        Starting the return does not move money. A hub-network COD credited
        on pickup is reversed only when the return is delivered back to the
        seller. Rebuilds estimated route with swapped hubs so existing hub
        receive/dispatch/self-assign custody actions apply.

        A delivery failure is not this return. The hub marks Return to seller
        when the parcel will not be tried again, and that is what moves the
        KeralaXpress COD and the delivery charge.
        """
        for shipment in self:
            if shipment.state != 'delivered':
                raise UserError(
                    _("Shipment %s can only request return when Delivered. "
                      "A delivery failure stays with the hub until it marks "
                      "Return to seller. Current state: %s.")
                    % (shipment.name, shipment.state)
                )
            if shipment.is_return_journey:
                raise UserError(
                    _("Shipment %s already has a return journey in progress.")
                    % shipment.name
                )

            # Unlock and rebuild the reverse route. Starting the return
            # does not move money.
            shipment.write({
                'is_return_journey': True,
                'route_locked': False,
            })
            shipment.estimated_route_ids = [(5, 0, 0)]
            shipment.with_context(rebuild_return_route=True)._compute_estimated_route_ids()
            shipment._sync_active_leg()

            pickup_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'pickup'
            )[:1]
            pickup_de = pickup_leg.executive1_id if pickup_leg else False
            if not pickup_de:
                pickup_zip = shipment.shipping_to_zip  # return: pickup from consignee
                pickup_de = self.env['logistics.delivery.executive'].get_assigned_executive_for_pincode(
                    pickup_zip, 'pickup'
                ) if pickup_zip else False
            if pickup_de and pickup_leg:
                shipment._assign_leg_de(pickup_leg, pickup_de, start=False)

            shipment._create_custody_event(
                'return_requested',
                to_custodian='customer',
                note=False,
                leg=pickup_leg,
            )
            shipment._write_with_state({
                'state': 'return_requested',
                'custodian_type': 'customer',
                'custodian_de_id': False,
                'current_hub_id': False,
                'pickup_executive_id': pickup_de.id if pickup_de else False,
                'delivery_executive_id': pickup_de.id if pickup_de else False,
                'active_leg_id': pickup_leg.id if pickup_leg else False,
                'route_locked': True,
            })
        return True

    def action_hub_mark_delivered(self):
        """Hub manager marks the parcel delivered to the customer.

        An accidental seller return that has not been collected is put back
        to Delivered. A parcel that is out for delivery is delivered with
        the usual method. Money is not moved by cancelling the return:
        starting a return never moved any.
        """
        for shipment in self:
            if shipment.state == 'delivered' and not shipment.is_return_journey:
                continue
            if (
                shipment.state == 'return_requested'
                and shipment.is_return_journey
            ):
                shipment._undo_unpicked_seller_return()
                continue
            if shipment.state == 'out_for_delivery' and not shipment.is_return_journey:
                shipment.action_mark_delivered(
                    note=_("Marked delivered by %s.") % (self.env.user.name or ''),
                )
                continue
            raise UserError(_(
                "Shipment %s cannot be marked delivered from status %s."
            ) % (shipment.name, shipment.get_tracking_status_label()))
        return True

    def _undo_unpicked_seller_return(self):
        """Put a delivered parcel back to Delivered after a mistaken return.

        Allowed only while the return is still waiting at the customer.
        A pickup, hub scan, or started return leg has to be finished as a
        return instead.
        """
        self.ensure_one()
        events = self.event_ids.sorted(key=lambda event: (event.event_time, event.id))
        seen_return = False
        delivered_before = False
        pickup_de = self.env['logistics.delivery.executive']
        delivery_de = self.env['logistics.delivery.executive']
        for event in events:
            if event.event_type == 'return_requested':
                seen_return = True
                continue
            if seen_return:
                raise UserError(_(
                    "Shipment %s has already moved on the return. "
                    "It cannot be put back to Delivered."
                ) % (self.name or ''))
            if event.event_type == 'delivered':
                delivered_before = True
                if event.actor_de_id:
                    delivery_de = event.actor_de_id
            elif event.event_type == 'pickup_scan' and event.actor_de_id:
                pickup_de = event.actor_de_id
        if not delivered_before:
            raise UserError(_(
                "Shipment %s was not delivered before the return, "
                "so it cannot be restored."
            ) % (self.name or ''))
        started = self.estimated_route_ids.filtered(
            lambda leg: leg.state in ('in_progress', 'done')
        )
        if started:
            raise UserError(_(
                "Shipment %s has already moved on the return. "
                "It cannot be put back to Delivered."
            ) % (self.name or ''))

        self._write_with_state({
            'is_return_journey': False,
            'route_locked': False,
        })
        # Let the ordinary recompute finish first. It keeps the return route
        # because custody events already exist. The forced recompute below is
        # then the only one that inserts the outbound route.
        self.env.flush_all()
        self.with_context(force_route_recompute=True)._compute_estimated_route_ids()
        self.env.flush_all()
        finished_at = self.delivered_on or fields.Datetime.now()
        for leg in self.estimated_route_ids:
            if leg.state != 'done':
                leg.write({'state': 'done', 'completed_at': finished_at})
        self._sync_active_leg()
        vals = {
            'state': 'delivered',
            'custodian_type': 'customer',
            'custodian_de_id': False,
            'current_hub_id': False,
            'active_leg_id': False,
            'route_locked': True,
        }
        if pickup_de:
            vals['pickup_executive_id'] = pickup_de.id
        else:
            vals['pickup_executive_id'] = False
        if delivery_de:
            vals['delivery_executive_id'] = delivery_de.id
        else:
            vals['delivery_executive_id'] = False
        self._create_custody_event(
            'status_override',
            to_custodian='customer',
            note=_("Accidental return cancelled by %s. Restored to Delivered.")
            % (self.env.user.name or ''),
        )
        self._write_with_state(vals)
        self.message_post(body=_(
            "Accidental seller return cancelled. The shipment is Delivered again."
        ))
        return True

    def action_mark_picked(self, actor_de=None, scanned_code=None, note=None):
        """DE confirms pickup from seller (outbound) or customer (return). Custody → DE."""
        for shipment in self:
            outbound_ok = shipment.state in ('pickup_requested', 'order_added')
            return_ok = shipment.state == 'return_requested' and shipment.is_return_journey
            if not (outbound_ok or return_ok):
                raise UserError(
                    _("Shipment %s cannot be marked picked from state '%s'.")
                    % (shipment.name, shipment.state)
                )
            de = (
                actor_de
                or shipment.pickup_executive_id
                or shipment.delivery_executive_id
                or shipment.custodian_de_id
            )
            shipment._sync_active_leg()
            pickup_leg = shipment.active_leg_id
            if pickup_leg and pickup_leg.operation_type != 'pickup':
                pickup_leg = shipment.estimated_route_ids.filtered(
                    lambda l: l.operation_type == 'pickup' and l.state != 'done'
                )[:1]
            if de and pickup_leg:
                if pickup_leg.assigned_de_id and pickup_leg.assigned_de_id != de:
                    raise UserError(
                        _("Pickup leg is assigned to %s.")
                        % pickup_leg.assigned_de_id.name
                    )
                if not shipment._de_eligible_for_leg(de, pickup_leg):
                    raise UserError(
                        _("Delivery executive %s is not eligible for pickup.")
                        % de.name
                    )
                shipment._assign_leg_de(pickup_leg, de, start=True)
            elif pickup_leg and de:
                shipment._start_leg(pickup_leg, de=de)

            pickup_note = note
            if return_ok and not pickup_note:
                pickup_note = False
            shipment._create_custody_event(
                'pickup_scan',
                to_custodian='de',
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=pickup_note,
                leg=pickup_leg,
            )
            vals = {
                'state': 'return_picked' if return_ok else 'picked',
                'picked_on': fields.Datetime.now(),
                'custodian_type': 'de',
                'custodian_de_id': de.id if de else False,
                'current_hub_id': False,
                'estimated_delivery_date': fields.Date.today(),
            }
            if de and not shipment.pickup_executive_id:
                vals['pickup_executive_id'] = de.id
            if de and not shipment.delivery_executive_id:
                vals['delivery_executive_id'] = de.id
            if pickup_leg:
                vals['active_leg_id'] = pickup_leg.id
            shipment._write_with_state(vals)
            shipment._lock_route()
            if not return_ok:
                shipment._kx_settle_own_network_cod_on_pickup()
        return True

    def _kx_validate_pickup_scan(self, executive):
        """Whether this AWB may sit on a pickup scan sheet. Does not pick it up.

        ``action_mark_picked`` is what credits COD, so a scan must only be
        checked here. India Post articles,
        including returns, are refused.
        """
        self.ensure_one()
        if not executive:
            return _("Sign in as a pickup agent to scan.")
        if self.fulfilment_method == 'indiapost':
            return _(
                "%s is an India Post shipment and cannot be picked up on this sheet."
            ) % (self.name or '')
        awaiting = self.state in ('order_added', 'pickup_requested') or (
            self.is_return_journey and self.state == 'return_requested'
        )
        if not awaiting:
            return _(
                "%(awb)s is not awaiting pickup (status: %(state)s)."
            ) % {'awb': self.name or '', 'state': self.state or ''}
        if self.pickup_executive_id != executive:
            assigned = self.pickup_executive_id.name if self.pickup_executive_id else _("nobody")
            return _(
                "%(awb)s is assigned to %(who)s, not you."
            ) % {'awb': self.name or '', 'who': assigned}
        return False

    def _is_north_south_cross_zone(self):
        """True when seller and customer districts are opposite Kerala zones (north↔south)."""
        self.ensure_one()
        from_district = self.shipping_from_district_id
        to_district = self.shipping_to_district_id
        if not from_district or not to_district:
            return False
        District = self.env['logistics.district']
        from_zone = District.get_district_zone(from_district)
        to_zone = District.get_district_zone(to_district)
        return {from_zone, to_zone} == {'north', 'south'}

    def get_portal_drop_hub_ids(self):
        """Hubs allowed in portal drop/receive selectors for this shipment.

        Always includes pickup (source) and drop (destination) hubs when set,
        plus the active transfer leg's from/to hubs. Includes the main hub
        (Thrissur) only when origin/destination districts are north↔south.
        """
        self.ensure_one()
        Hub = self.env['logistics.hub']
        hubs = Hub.browse()
        if self.source_hub_id:
            hubs |= self.source_hub_id
        if self.destination_hub_id:
            hubs |= self.destination_hub_id
        leg = self.active_leg_id
        if leg:
            if leg.from_hub_id:
                hubs |= leg.from_hub_id
            if leg.to_hub_id:
                hubs |= leg.to_hub_id
        if self._is_north_south_cross_zone():
            main_hub = Hub.get_main_hub()
            if main_hub:
                hubs |= main_hub
        return hubs.filtered(lambda h: h.active)

    def get_preferred_portal_drop_hub(self):
        """Expected next drop hub: active leg to_hub, else source (pickup) hub.

        Failed / OFD last-mile returns prefer the destination hub.
        """
        self.ensure_one()
        if self.state in ('out_for_delivery', 'delivery_failed'):
            return self.destination_hub_id or self.current_hub_id or self.source_hub_id or False
        leg = self.active_leg_id
        if leg and leg.operation_type in ('hub_transfer', 'pickup') and leg.to_hub_id:
            return leg.to_hub_id
        return self.source_hub_id or False

    def action_drop_at_hub(self, hub=None, actor_de=None, scanned_code=None, note=None):
        """DE marks package dropped at a hub.

        Custody remains with the DE until hub_receive — hub manager scan is
        the source of truth that transfers custodian_type to hub.

        Seller/return pickup legs cannot drop at hub: take the package to the
        hub and let the hub manager Receive AWB. Hub-transfer drivers may still
        drop at the destination hub.
        """
        for shipment in self:
            if shipment.is_pickup_drop_blocked():
                raise UserError(
                    _("Shipment %s is on a pickup leg. Do not drop at hub — "
                      "bring the package to the hub; the hub manager will scan "
                      "the AWB to receive it into hub custody.")
                    % shipment.name
                )
            if shipment.custodian_type != 'de':
                raise UserError(
                    _("Shipment %s must be in DE custody to drop at hub (current: %s).")
                    % (shipment.name, shipment.custodian_type)
                )
            if shipment.state not in (
                'picked', 'return_picked', 'in_transit',
                'at_source_hub', 'at_central_hub', 'at_destination_hub',
                'delivery_failed',
            ):
                raise UserError(
                    _("Shipment %s cannot be dropped at hub from state '%s'.")
                    % (shipment.name, shipment.state)
                )
            leg = shipment.active_leg_id
            if hub:
                target_hub = hub
            elif shipment.state == 'delivery_failed' and shipment.destination_hub_id:
                target_hub = shipment.destination_hub_id
            elif leg and leg.operation_type == 'hub_transfer' and leg.to_hub_id:
                target_hub = leg.to_hub_id
            elif leg and leg.operation_type == 'pickup' and leg.to_hub_id:
                target_hub = leg.to_hub_id
            else:
                target_hub = shipment.source_hub_id or shipment.current_hub_id or shipment.destination_hub_id
            if not target_hub:
                raise UserError(_("No hub specified for drop of shipment %s.") % shipment.name)
            allowed = shipment.get_portal_drop_hub_ids()
            if target_hub not in allowed:
                raise UserError(
                    _("Hub '%s' is not a valid drop location for shipment %s. "
                      "Allowed: %s.")
                    % (
                        target_hub.name,
                        shipment.name,
                        ', '.join(allowed.mapped('name')) or _('none'),
                    )
                )
            de = actor_de or shipment.custodian_de_id or shipment.delivery_executive_id
            shipment._create_custody_event(
                'dropped_at_hub',
                to_custodian='de',
                hub=target_hub,
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=note or _("Dropped at hub; awaiting hub receive scan."),
            )
            # Stay in DE custody; optionally move toward in_transit if leaving pickup area
            vals = {
                'current_hub_id': target_hub.id,
            }
            if shipment.state in ('picked', 'return_picked'):
                vals['state'] = 'in_transit'
            shipment._write_with_state(vals)
            shipment._lock_route()
        return True

    def action_hub_receive(self, hub=None, scanned_code=None, note=None):
        """Hub manager receive scan — source of truth for hub custody."""
        for shipment in self:
            target_hub = hub or shipment.current_hub_id or shipment.source_hub_id
            if not target_hub:
                raise UserError(_("Hub is required to receive shipment %s.") % shipment.name)
            if shipment.state in ('delivered', 'cancelled', 'returned'):
                raise UserError(
                    _("Shipment %s cannot be received at hub in state '%s'.")
                    % (shipment.name, shipment.state)
                )
            # Any hub on the route may take the scan. A parcel whose next
            # stop is Ernakulam can still be received at Malappuram when
            # that is where the package actually is. A hub that is not on
            # the route is still refused below.
            prior_state = shipment.state
            allowed = shipment.get_portal_drop_hub_ids()
            if shipment.current_hub_id:
                allowed |= shipment.current_hub_id
            if target_hub not in allowed:
                raise UserError(
                    _("Hub '%s' is not a valid receive location for shipment %s. "
                      "Allowed: %s.")
                    % (
                        target_hub.name,
                        shipment.name,
                        ', '.join(allowed.mapped('name')) or _('none'),
                    )
                )

            # Failed last-mile return: keep delivery_failed and reset delivery leg for retry
            if shipment.state == 'delivery_failed':
                new_state = 'delivery_failed'
                delivery_leg = shipment.estimated_route_ids.filtered(
                    lambda l: l.operation_type == 'delivery' and l.state != 'skipped'
                )[:1]
                if delivery_leg:
                    delivery_leg.write({
                        'state': 'planned',
                        'assigned_de_id': False,
                        'started_at': False,
                        'completed_at': False,
                    })
                    shipment.active_leg_id = delivery_leg.id
                else:
                    shipment._sync_active_leg()
                receive_note = note or _(
                    "Received failed delivery into hub inventory (attempt #%s)."
                ) % (shipment.delivery_fail_count or 1)
                shipment._create_custody_event(
                    'hub_receive',
                    to_custodian='hub',
                    hub=target_hub,
                    scanned_code=scanned_code or shipment.name,
                    note=receive_note,
                )
                shipment._write_with_state({
                    'state': new_state,
                    'custodian_type': 'hub',
                    'custodian_de_id': False,
                    'current_hub_id': target_hub.id,
                    'delivery_executive_id': False,
                })
                shipment._sync_active_leg()
                shipment._lock_route()
                continue

            # Determine hub-stop state from planned route hubs
            if target_hub == shipment.source_hub_id and target_hub == shipment.destination_hub_id:
                new_state = 'at_source_hub'
            elif target_hub == shipment.source_hub_id:
                new_state = 'at_source_hub'
            elif target_hub == shipment.destination_hub_id:
                new_state = 'at_destination_hub'
            elif target_hub.hub_type == 'main':
                # Optional physical pass-through at Thrissur — log presence without forcing route
                new_state = 'at_central_hub'
            else:
                new_state = 'at_source_hub'

            # After reverse transfer of a failed delivery, keep Delivery Failed at hub
            if (
                (shipment.delivery_fail_count or 0) >= 1
                and not shipment.is_return_journey
                and shipment.state == 'in_transit'
            ):
                new_state = 'delivery_failed'

            # Complete the inbound leg (pickup arriving at source, or hub_transfer arriving at dest)
            inbound_leg = shipment.active_leg_id
            if inbound_leg and inbound_leg.operation_type in ('pickup', 'hub_transfer'):
                if inbound_leg.to_hub_id and inbound_leg.to_hub_id != target_hub:
                    # Arriving at unexpected hub — still complete if in progress
                    pass
                if inbound_leg.state in ('planned', 'assigned', 'in_progress'):
                    shipment._complete_leg(inbound_leg)
            else:
                shipment._sync_active_leg()

            shipment._create_custody_event(
                'hub_receive',
                to_custodian='hub',
                hub=target_hub,
                scanned_code=scanned_code or shipment.name,
                note=note,
            )
            receive_vals = {
                'state': new_state,
                'custodian_type': 'hub',
                'custodian_de_id': False,
                'current_hub_id': target_hub.id,
                'delivery_executive_id': False,  # clear assigned DE until redispatch
            }
            if prior_state in ('order_added', 'pickup_requested') and not shipment.picked_on:
                receive_vals['picked_on'] = fields.Datetime.now()
            shipment._write_with_state(receive_vals)
            shipment._sync_active_leg()
            shipment._lock_route()
            shipment._kx_credit_cod_on_hub_receive(prior_state)
        return True

    def action_hub_dispatch(self, delivery_executive, hub=None, scanned_code=None, note=None,
                            for_delivery=True, skip_leg_assign=False, event_type_override=None):
        """Release hub custody to a DE (after accept / self-claim).

        Prefer ``action_assign_delivery_executive`` for hub-manager soft assign
        (no custody change). This method transfers custody and moves state to
        ``out_for_delivery`` or ``in_transit``.
        """
        if not delivery_executive:
            raise UserError(_("A delivery executive is required to dispatch."))
        for shipment in self:
            if shipment.custodian_type != 'hub':
                raise UserError(
                    _("Shipment %s must be in hub custody to dispatch (current: %s).")
                    % (shipment.name, shipment.custodian_type)
                )
            target_hub = hub or shipment.current_hub_id
            if not target_hub:
                raise UserError(_("Current hub is missing on shipment %s.") % shipment.name)

            shipment._sync_active_leg()
            leg = shipment.active_leg_id
            if leg and leg.operation_type == 'pickup':
                # Should not dispatch pickup from hub; advance if stale
                shipment._sync_active_leg()
                leg = shipment.active_leg_id

            if not skip_leg_assign and leg:
                if leg.assigned_de_id and leg.assigned_de_id != delivery_executive:
                    raise UserError(
                        _("Leg '%s' is already assigned to %s. Clear assignee first.")
                        % (leg.name, leg.assigned_de_id.name)
                    )
                if not shipment._de_eligible_for_leg(delivery_executive, leg):
                    raise UserError(
                        _("Delivery executive %s is not eligible for %s legs.")
                        % (delivery_executive.name, leg.operation_type)
                    )
                shipment._assign_leg_de(leg, delivery_executive, start=True)
                for_delivery = leg.operation_type == 'delivery'
            elif not skip_leg_assign and not leg:
                # No planned legs — fall back to for_delivery flag
                pass
            elif skip_leg_assign and leg:
                for_delivery = leg.operation_type == 'delivery'

            # Same-district last mile or dest-hub last mile → out_for_delivery;
            # otherwise in_transit for hub-to-hub movement.
            if for_delivery or (leg and leg.operation_type == 'delivery') or (
                not leg and target_hub == shipment.destination_hub_id
            ):
                new_state = 'out_for_delivery'
                event_type = 'out_for_delivery'
            else:
                new_state = 'in_transit'
                event_type = 'hub_dispatch'

            if event_type_override:
                event_type = event_type_override

            shipment._create_custody_event(
                event_type,
                to_custodian='de',
                hub=target_hub,
                actor_de=delivery_executive,
                scanned_code=scanned_code or shipment.name,
                note=note,
                leg=leg,
            )
            shipment._write_with_state({
                'state': new_state,
                'custodian_type': 'de',
                'custodian_de_id': delivery_executive.id,
                'delivery_executive_id': delivery_executive.id,
                'current_hub_id': target_hub.id if new_state == 'in_transit' else False,
                'active_leg_id': leg.id if leg else (shipment.active_leg_id.id if shipment.active_leg_id else False),
            })
            shipment._lock_route()
        return True

    def action_assign_delivery_executive(self, delivery_executive, note=None, for_delivery=None):
        """Hub soft-assign DE for delivery / hub_transfer — no custody change.

        Package stays in hub inventory (``custodian_type='hub'``) until the DE
        accepts (``action_de_accept_assignment``) or claims via QR
        (``action_de_self_assign``, which accepts immediately).
        """
        if not delivery_executive:
            raise UserError(_("A delivery executive is required for assignment."))
        if not delivery_executive.active:
            raise UserError(_("Delivery executive %s is inactive.") % delivery_executive.name)

        for shipment in self:
            if shipment.custodian_type != 'hub':
                raise UserError(
                    _("Shipment %s must be in hub custody to assign a DE (current: %s).")
                    % (shipment.name, shipment.custodian_type)
                )
            if not shipment.current_hub_id:
                raise UserError(_("Current hub is missing on shipment %s.") % shipment.name)
            if shipment.state in ('delivered', 'cancelled', 'returned'):
                raise UserError(
                    _("Shipment %s cannot be assigned from state '%s'.")
                    % (shipment.name, shipment.state)
                )

            shipment._sync_active_leg()
            leg = shipment.active_leg_id or shipment._get_next_actionable_leg()
            if leg and leg.operation_type == 'pickup':
                shipment._sync_active_leg()
                leg = shipment.active_leg_id

            if not leg:
                raise UserError(
                    _("No actionable delivery/transfer leg on shipment %s.")
                    % shipment.name
                )
            if leg.operation_type == 'pickup':
                raise UserError(
                    _("Use pickup assignment for shipment %s (pickup leg still active).")
                    % shipment.name
                )
            if leg.state in ('done', 'skipped', 'in_progress'):
                raise UserError(
                    _("Leg '%s' on shipment %s cannot be reassigned in state '%s'.")
                    % (leg.name, shipment.name, leg.state)
                )
            if not shipment._de_eligible_for_leg(delivery_executive, leg):
                raise UserError(
                    _("Delivery executive %s is not eligible for %s legs.")
                    % (delivery_executive.name, leg.operation_type)
                )

            # Soft assign / reassign while still pending accept (assigned, not started)
            previous = leg.assigned_de_id
            shipment._assign_leg_de(leg, delivery_executive, start=False)
            shipment.delivery_executive_id = delivery_executive.id

            op_note = note
            if not op_note:
                if previous and previous != delivery_executive:
                    op_note = _(
                        "Reassigned to %s (pending accept). Previously: %s."
                    ) % (delivery_executive.name, previous.name)
                else:
                    op_note = _(
                        "Assigned to %s for %s — pending DE accept. Hub keeps custody."
                    ) % (delivery_executive.name, leg.operation_type)

            shipment._create_custody_event(
                'leg_assign',
                to_custodian='hub',
                hub=shipment.current_hub_id,
                actor_de=delivery_executive,
                note=op_note,
                leg=leg,
            )
        return True

    def is_pending_de_acceptance(self, de=None):
        """True when hub holds custody and a DE is soft-assigned awaiting accept."""
        self.ensure_one()
        if self.custodian_type != 'hub' or not self.current_hub_id:
            return False
        if self.state in ('delivered', 'cancelled', 'returned'):
            return False
        leg = self.active_leg_id
        if not leg or leg.state != 'assigned' or not leg.assigned_de_id:
            return False
        if leg.operation_type == 'pickup':
            return False
        if de and leg.assigned_de_id != de:
            return False
        return True

    def action_de_accept_assignment(self, de, scanned_code=None, note=None):
        """DE accepts hub soft-assign → start leg and take custody (dispatch)."""
        if not de:
            raise UserError(_("A delivery executive is required to accept assignment."))
        for shipment in self:
            if not shipment.is_pending_de_acceptance(de):
                raise UserError(
                    _("No pending assignment for you on shipment %s.")
                    % shipment.name
                )
            leg = shipment.active_leg_id
            for_delivery = leg.operation_type == 'delivery'
            shipment._start_leg(leg, de=de)
            shipment._create_custody_event(
                'de_accept_assignment',
                to_custodian='hub',
                hub=shipment.current_hub_id,
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=note or _("Assignment accepted by %s.") % de.name,
                leg=leg,
            )
            shipment.action_hub_dispatch(
                delivery_executive=de,
                hub=shipment.current_hub_id,
                scanned_code=scanned_code or shipment.name,
                note=note or _("Assignment accepted — custody transferred to %s.") % de.name,
                for_delivery=for_delivery,
                skip_leg_assign=True,
            )
        return True

    def action_de_reject_assignment(self, de, note=None):
        """DE rejects hub soft-assign — clear assignee; hub keeps custody."""
        if not de:
            raise UserError(_("A delivery executive is required to reject assignment."))
        for shipment in self:
            if not shipment.is_pending_de_acceptance(de):
                raise UserError(
                    _("No pending assignment for you on shipment %s.")
                    % shipment.name
                )
            leg = shipment.active_leg_id
            shipment._create_custody_event(
                'de_reject_assignment',
                to_custodian='hub',
                hub=shipment.current_hub_id,
                actor_de=de,
                note=note or _("Assignment rejected by %s. Hub keeps custody.") % de.name,
                leg=leg,
            )
            leg.write({
                'assigned_de_id': False,
                'state': 'planned',
                'started_at': False,
            })
            if shipment.delivery_executive_id == de:
                shipment.delivery_executive_id = False
            # Custody unchanged: hub
        return True

    def is_pickup_drop_blocked(self):
        """True when DE must not use Drop at Hub (seller/return pickup → hub receive).

        Hub-transfer legs may still drop at the destination hub.
        """
        self.ensure_one()
        leg = self.active_leg_id
        if leg and leg.operation_type == 'hub_transfer':
            return False
        if leg and leg.operation_type == 'pickup':
            return True
        # After mark picked, before hub receive completes the pickup leg
        if self.state in ('picked', 'return_picked'):
            return True
        return False

    def is_pickup_address_context(self, de=None):
        """True when DE portal should show seller/pickup address (not customer).

        Forward pickup leg / early pickup states / assigned pickup executive.
        Return journeys still pick up from the customer (shipping_to_*).
        Delivery / OFD / last-mile always use customer address.
        """
        self.ensure_one()
        if self.is_return_journey:
            return False
        if self.state in ('out_for_delivery', 'delivery_failed', 'delivered', 'returned'):
            return False
        leg = self.active_leg_id
        if leg and leg.operation_type == 'delivery':
            return False
        if leg and leg.operation_type == 'pickup':
            return True
        if self.state in ('pickup_requested', 'order_added'):
            return True
        if de and self.pickup_executive_id == de and (
            not leg or leg.operation_type == 'pickup'
            or self.state in ('pickup_requested', 'order_added')
        ):
            return True
        return False

    def get_active_leg_label(self):
        """Human-readable active leg label for portal / My Tasks."""
        self.ensure_one()
        leg = self.active_leg_id
        if not leg:
            return False
        if leg.operation_type == 'hub_transfer':
            from_hub = leg.from_hub_id
            to_hub = leg.to_hub_id
            from_label = (from_hub.code or from_hub.name) if from_hub else (leg.source_location_name or '?')
            to_label = (to_hub.code or to_hub.name) if to_hub else (leg.destination_location_name or '?')
            return _("Hub transfer: %s → %s") % (from_label, to_label)
        if leg.operation_type == 'pickup':
            return _("Pickup → %s") % (
                (leg.to_hub_id.code or leg.to_hub_id.name) if leg.to_hub_id else (leg.destination_location_name or 'Hub')
            )
        if leg.operation_type == 'delivery':
            return _("Last mile delivery")
        return leg.name or False

    def can_depart_from_hub(self, de=None):
        """DE still at source hub on an in-progress hub_transfer leg."""
        self.ensure_one()
        if self.custodian_type != 'de' or self.state != 'in_transit':
            return False
        if de and self.custodian_de_id and self.custodian_de_id != de:
            return False
        leg = self.active_leg_id
        if not leg or leg.operation_type != 'hub_transfer' or leg.state not in ('assigned', 'in_progress'):
            return False
        from_hub = leg.from_hub_id or self.source_hub_id
        return bool(self.current_hub_id and from_hub and self.current_hub_id == from_hub)

    def action_depart_from_hub(self, actor_de=None, note=None):
        """DE confirms leaving the source hub on a hub_transfer (stays in_transit)."""
        for shipment in self:
            de = actor_de or shipment.custodian_de_id or shipment.delivery_executive_id
            if not shipment.can_depart_from_hub(de):
                raise UserError(
                    _("Shipment %s cannot record hub departure in its current state.")
                    % shipment.name
                )
            left_hub = shipment.current_hub_id
            shipment._create_custody_event(
                'depart_hub',
                to_custodian='de',
                hub=left_hub,
                actor_de=de,
                scanned_code=shipment.name,
                note=note or _("Departed %s for hub transfer.") % (left_hub.name if left_hub else _('hub')),
                leg=shipment.active_leg_id,
            )
            shipment._write_with_state({
                'state': 'in_transit',
                'current_hub_id': False,
            })
            shipment._lock_route()
        return True

    def can_record_central_pass_through(self, de=None):
        """Optional Thrissur pass-through while DE holds a mid hub-transfer package.

        When ``de`` is None (admin/backend), allow any non-terminal shipment.
        """
        self.ensure_one()
        if self.state in ('delivered', 'cancelled', 'returned'):
            return False
        if de is None:
            return True
        if self.custodian_type != 'de':
            return False
        if self.custodian_de_id and self.custodian_de_id != de:
            return False
        if self.state not in ('in_transit', 'picked', 'at_central_hub'):
            return False
        leg = self.active_leg_id
        if leg and leg.operation_type == 'hub_transfer' and leg.state in ('assigned', 'in_progress'):
            return True
        return self.state == 'in_transit'

    def action_central_pass_through(self, hub=None, scanned_code=None, note=None, actor_de=None):
        """Optional Thrissur pass-through: keep in_transit + event + note location at main hub.

        Does not insert Thrissur into the planned route. Physical scan/event only.
        """
        main_hub = hub or self.env['logistics.hub'].get_main_hub()
        if not main_hub:
            raise UserError(_("No Main Hub (Thrissur) is configured."))
        if main_hub.hub_type != 'main':
            raise UserError(_("Pass-through must be recorded at the Main Hub (Thrissur)."))
        for shipment in self:
            if shipment.state in ('delivered', 'cancelled', 'returned'):
                raise UserError(
                    _("Shipment %s cannot record pass-through in state '%s'.")
                    % (shipment.name, shipment.state)
                )
            de = actor_de or shipment.custodian_de_id
            if actor_de is not None and not shipment.can_record_central_pass_through(actor_de):
                raise UserError(
                    _("Shipment %s is not eligible for Thrissur pass-through right now.")
                    % shipment.name
                )

            shipment._create_custody_event(
                'central_pass_through',
                to_custodian=shipment.custodian_type,
                hub=main_hub,
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=note or _("Physical pass-through at %s recorded.") % main_hub.name,
                leg=shipment.active_leg_id,
            )
            # Keep in_transit; location is on the event (hub_id), not as hub inventory presence
            if shipment.state != 'in_transit' and shipment.custodian_type == 'de':
                shipment._write_with_state({'state': 'in_transit'})
            shipment._lock_route()
        return True

    def portal_draft_cancel_allowed(self):
        """Seller portal: Cancel while still Order Added (pre-Request Pickup)."""
        self.ensure_one()
        return self.state == 'order_added'

    def portal_draft_edit_allowed(self):
        """Seller portal: Edit only while still Order Added."""
        self.ensure_one()
        return self.state == 'order_added'

    def action_cancel_order_added(self):
        """Cancel a draft (Order Added) shipment before Request Pickup.

        Wallet is not normally debited yet. If a shipping debit exists, credit
        that amount once with ``IP-CANCEL:{id}``. The quoted charge is never
        credited on its own. A reserved ARN is voided (not returned to the
        pool). Does not call India Post.
        Idempotent on retry. Own-network drafts use the same path.
        """
        for record in self:
            if record.state == 'cancelled':
                continue
            if record.state != 'order_added':
                raise UserError(_(
                    "Shipment %s can only be cancelled as a draft while "
                    "status is Order Added (current status: %s)."
                ) % (record.name, record.state))

            self.env.cr.execute(
                'SELECT id FROM logistics_shipment WHERE id = %s FOR UPDATE',
                (record.id,),
            )
            record.invalidate_recordset()
            if record.state == 'cancelled':
                continue
            if record.state != 'order_added':
                raise UserError(_(
                    "Shipment %s can only be cancelled as a draft while "
                    "status is Order Added (current status: %s)."
                ) % (record.name, record.state))

            # Unexpected debit only — never invent a credit from the quote.
            if record.wallet_transaction_id:
                record._ip_credit_cancel_wallet()

            if record.indiapost_article_number or record.indiapost_barcode_id:
                record._ip_release_arn_on_cancel()

            record._create_custody_event(
                'status_override',
                to_custodian=record.custodian_type,
                note=_("Draft cancelled by %s before Request Pickup.")
                % self.env.user.name,
            )
            record._write_with_state({'state': 'cancelled'})
        return True

    def action_cancel_shipment(self):
        """Admin cancel — preferred over free statusbar clicks.

        Draft (Order Added) cancels void any reserved ARN and credit an
        unexpected wallet debit. India Post shipments awaiting the pickup
        scan use the pre-scan path (wallet credit + ARN void). A KeralaXpress
        cancel returns the delivery charge still held and takes back a COD
        advance. Post-scan India Post cancels do not.
        """
        for shipment in self:
            if shipment.state in ('delivered', 'returned'):
                raise UserError(
                    _("Shipment %s cannot be cancelled from state '%s'.")
                    % (shipment.name, shipment.state)
                )
            if shipment.state == 'cancelled':
                continue
            if shipment.state == 'order_added':
                shipment.action_cancel_order_added()
                continue
            if (shipment.fulfilment_method == 'indiapost'
                    and shipment._ip_can_cancel_pre_scan()):
                shipment.action_indiapost_cancel_pre_scan()
                continue
            shipment._create_custody_event(
                'status_override',
                to_custodian=shipment.custodian_type,
                note=_("Cancelled by %s.") % self.env.user.name,
            )
            shipment._write_with_state({
                'state': 'cancelled',
            })
            # A hub-network COD credited at pickup has to come back when the
            # shipment is actually cancelled. India Post and prepaid no-op
            # inside the reverse. Delivery-failed is a retry and does not
            # reach this method.
            if shipment.fulfilment_method != 'indiapost':
                shipment._kx_reverse_customer_cancel()
        return True

    def action_mark_delivered(self, actor_de=None, scanned_code=None, note=None, delivery_remarks=None):
        """DE marks delivered (outbound → customer) or returned (return → seller).

        Only allowed from out_for_delivery. A hub-network COD that was
        credited on pickup is reversed when the return is delivered back to
        the seller. The delivery charge taken at booking stays. Starting
        the return does not move money.
        """
        for shipment in self:
            if shipment.state != 'out_for_delivery':
                raise UserError(
                    _("Shipment %s can only be marked delivered when Out for Delivery "
                      "(current state: %s).")
                    % (shipment.name, shipment.state)
                )
            de = actor_de or shipment.custodian_de_id or shipment.delivery_executive_id
            delivery_leg = shipment.active_leg_id
            if delivery_leg and delivery_leg.operation_type != 'delivery':
                delivery_leg = shipment.estimated_route_ids.filtered(
                    lambda l: l.operation_type == 'delivery' and l.state != 'done'
                )[:1]
            is_return = shipment.is_return_journey
            event_note = note or delivery_remarks
            if is_return and not event_note:
                event_note = False
            shipment._create_custody_event(
                'returned' if is_return else 'delivered',
                to_custodian='seller' if is_return else 'customer',
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=event_note,
                leg=delivery_leg,
            )
            if delivery_leg:
                shipment._complete_leg(delivery_leg)
            vals = {
                'state': 'returned' if is_return else 'delivered',
                'custodian_type': 'seller' if is_return else 'customer',
                'custodian_de_id': False,
                'current_hub_id': False,
                'actual_delivery_date': fields.Datetime.now(),
                'delivered_on': fields.Datetime.now(),
                'active_leg_id': False,
            }
            if delivery_remarks is not None:
                vals['delivery_remarks'] = delivery_remarks
            shipment._write_with_state(vals)
            if is_return:
                shipment._kx_reverse_own_network_cod_on_return()
            elif (shipment.delivery_fail_count or 0) >= 1:
                shipment._kx_reinstate_after_retry_delivery()
        return True

    def action_mark_delivery_failed(self, actor_de=None, scanned_code=None,
                                    delivery_remarks=None, note=None):
        """DE: customer did not accept — delivery failed; keep DE custody until hub receive.

        Remarks are mandatory. Package stays with the DE and must be scanned
        back into hub inventory (Receive AWB) while remaining ``delivery_failed``.
        This is a temporary miss. It does not debit COD or refund the
        delivery charge. The hub's Return to seller does that.
        """
        remarks = (delivery_remarks or note or '').strip()
        if not remarks:
            raise UserError(_(
                "Delivery remarks are required when the customer does not accept the order."
            ))
        for shipment in self:
            if shipment.state != 'out_for_delivery':
                raise UserError(
                    _("Shipment %s can only be marked delivery-failed when Out for Delivery "
                      "(current state: %s).")
                    % (shipment.name, shipment.state)
                )
            if shipment.is_return_journey:
                raise UserError(
                    _("Shipment %s is on a return journey — use Mark Returned instead.")
                    % shipment.name
                )
            de = actor_de or shipment.custodian_de_id or shipment.delivery_executive_id
            delivery_leg = shipment.active_leg_id
            if delivery_leg and delivery_leg.operation_type != 'delivery':
                delivery_leg = shipment.estimated_route_ids.filtered(
                    lambda l: l.operation_type == 'delivery' and l.state != 'skipped'
                )[:1]
            # Reset delivery leg so hub can soft-assign / DE can claim for retry
            if delivery_leg:
                delivery_leg.write({
                    'state': 'planned',
                    'assigned_de_id': False,
                    'started_at': False,
                    'completed_at': False,
                })
            hub_hint = shipment.destination_hub_id or shipment.current_hub_id
            shipment._create_custody_event(
                'delivery_failed',
                to_custodian='de',
                hub=hub_hint,
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=remarks,
                leg=delivery_leg,
            )
            shipment._write_with_state({
                'state': 'delivery_failed',
                'custodian_type': 'de',
                'custodian_de_id': de.id if de else False,
                'delivery_executive_id': de.id if de else shipment.delivery_executive_id.id,
                'current_hub_id': hub_hint.id if hub_hint else False,
                'delivery_fail_count': (shipment.delivery_fail_count or 0) + 1,
                'delivery_remarks': remarks,
                'active_leg_id': delivery_leg.id if delivery_leg else False,
            })
            shipment._notify_delivery_failed()
        return True

    def _get_logistics_admin_users(self):
        """Internal users in logistics admin group (excludes portal/public/system)."""
        admin_group = self.env.ref(
            'keralariders_logistics.group_logistics_admin', raise_if_not_found=False
        )
        if not admin_group:
            return self.env['res.users']
        root_user = self.env.ref('base.user_root', raise_if_not_found=False)
        return admin_group.sudo().user_ids.filtered(
            lambda u: u.active and not u.share and (not root_user or u != root_user)
        )

    def _notify_delivery_failed(self):
        """To-Do for admins plus queued KeralaXpress mail (seller/hub/ops)."""
        try:
            admin_users = self._get_logistics_admin_users()
        except AccessError:
            _logger.warning(
                "Could not resolve logistics admin users for delivery-failed notify "
                "(insufficient rights for %s); continuing without admin activities.",
                self.env.user.login,
                exc_info=True,
            )
            admin_users = self.env['res.users']

        for shipment in self:
            remarks = (shipment.delivery_remarks or '').strip()
            de_name = (
                shipment.custodian_de_id.name
                or shipment.delivery_executive_id.name
                or _('Unknown DE')
            )
            hub = shipment.current_hub_id or shipment.destination_hub_id
            subject = _('Delivery failed — %s') % (shipment.name or '')
            body = _(
                "<p>Customer did not accept the order / delivery failed.</p>"
                "<ul>"
                "<li><strong>AWB:</strong> %(awb)s</li>"
                "<li><strong>Seller:</strong> %(seller)s</li>"
                "<li><strong>Customer:</strong> %(customer)s</li>"
                "<li><strong>DE:</strong> %(de)s</li>"
                "<li><strong>Fail count:</strong> %(count)s</li>"
                "<li><strong>Hub:</strong> %(hub)s</li>"
                "<li><strong>Remarks:</strong> %(remarks)s</li>"
                "</ul>"
                "<p>Package remains with the DE until hub Receive AWB. "
                "Status stays Delivery Failed.</p>",
                awb=shipment.name or '',
                seller=shipment.seller_id.display_name or '',
                customer=shipment.shipping_to_name or '',
                de=de_name,
                count=shipment.delivery_fail_count or 0,
                hub=hub.name if hub else _('—'),
                remarks=remarks or _('—'),
            )
            note = _(
                "AWB: %(awb)s<br/>Seller: %(seller)s<br/>Customer: %(customer)s<br/>"
                "DE: %(de)s<br/>Fail count: %(count)s<br/>Remarks: %(remarks)s",
                awb=shipment.name or '',
                seller=shipment.seller_id.display_name or '',
                customer=shipment.shipping_to_name or '',
                de=de_name,
                count=shipment.delivery_fail_count or 0,
                remarks=remarks or _('—'),
            )

            partners = self.env['res.partner']
            for user in admin_users:
                partners |= user.partner_id
                try:
                    shipment.sudo().activity_schedule(
                        self._ACTIVITY_TYPE_TODO,
                        summary=_('Delivery failed — %s') % (shipment.name or ''),
                        note=note,
                        user_id=user.id,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to schedule delivery-failed activity for user %s on %s",
                        user.login, shipment.name, exc_info=True,
                    )

            seller_partner = shipment.seller_id.partner_id if shipment.seller_id else False
            if seller_partner:
                partners |= seller_partner

            notify_hubs = self.env['logistics.hub']
            if shipment.destination_hub_id:
                notify_hubs |= shipment.destination_hub_id
            if shipment.current_hub_id:
                notify_hubs |= shipment.current_hub_id
            for hub_rec in notify_hubs:
                for manager in hub_rec.manager_ids.filtered(lambda u: u.active):
                    partners |= manager.partner_id

            partners = partners.filtered(lambda p: p.email)
            if partners:
                try:
                    Mail = self.env['logistics.mail.notify'].sudo()
                    email_to = Mail._kx_emails_from_partners(partners)
                    if email_to:
                        Mail._kx_queue_mail(
                            email_to=email_to,
                            subject=subject,
                            body_html=Mail._kx_wrap_body(
                                _('Delivery failed'), Markup(body)),
                            reply_to=Mail._kx_support_email() or False,
                            res_model=self._name,
                            res_id=shipment.id,
                        )
                except Exception:
                    _logger.warning(
                        "Failed to queue delivery-failed notify for %s",
                        shipment.name, exc_info=True,
                    )

    def _assert_hub_failed_returnable(self):
        """delivery_failed at hub with at least one failure — ready for return options."""
        self.ensure_one()
        if self.state != 'delivery_failed' or self.custodian_type != 'hub':
            raise UserError(
                _("Shipment %s must be Delivery Failed in hub custody "
                  "(current: %s / %s).")
                % (self.name, self.state, self.custodian_type)
            )
        if (self.delivery_fail_count or 0) < 1:
            raise UserError(
                _("Shipment %s has no recorded delivery failures yet.")
                % self.name
            )
        if self.is_return_journey:
            raise UserError(
                _("Shipment %s already has a return journey in progress.")
                % self.name
            )

    def action_hub_return_to_previous_hub(self, note=None):
        """Hub: after ≥1 failure, open reverse hub-transfer back to source hub."""
        Route = self.env['logistics.shipment.estimated.route']
        for shipment in self:
            shipment._assert_hub_failed_returnable()
            source = shipment.source_hub_id
            current = shipment.current_hub_id
            if not source or not current:
                raise UserError(
                    _("Source and current hub are required on shipment %s.")
                    % shipment.name
                )
            if source == current:
                raise UserError(
                    _("Shipment %s is already at the source hub (%s).")
                    % (shipment.name, source.name)
                )
            # Close open delivery legs — inventory moves back via hub transfer
            for leg in shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'delivery' and l.state not in ('done', 'skipped')
            ):
                leg.write({
                    'state': 'skipped',
                    'completed_at': fields.Datetime.now(),
                    'assigned_de_id': False,
                    'started_at': False,
                })
            max_seq = max(shipment.estimated_route_ids.mapped('sequence') or [0])
            transfer = Route.create({
                'shipment_id': shipment.id,
                'sequence': max_seq + 1,
                'name': _('%s → %s (return to source hub)') % (current.name, source.name),
                'source_location_name': current.name,
                'destination_location_name': source.name,
                'from_hub_id': current.id,
                'to_hub_id': source.id,
                'operation_type': 'hub_transfer',
                'state': 'planned',
            })
            shipment.active_leg_id = transfer.id
            shipment._create_custody_event(
                'note',
                to_custodian='hub',
                hub=current,
                note=note or _(
                    "Hub initiated return to previous hub %s after delivery failure #%s."
                ) % (source.name, shipment.delivery_fail_count),
                leg=transfer,
            )
            shipment._lock_route()
        return True

    def action_hub_return_to_seller(self, note=None):
        """Hub: after ≥1 failure, start the return to the seller (package already at hub).

        For a KeralaXpress parcel this is the final return: pending COD is
        debited once and the delivery charge still held is credited back to
        the recharge wallet once. India Post is not settled here. Rebuilds
        the reverse route, skips customer pickup, and keeps hub custody.
        """
        for shipment in self:
            shipment._assert_hub_failed_returnable()
            current = shipment.current_hub_id
            if not current:
                raise UserError(_("Current hub is missing on shipment %s.") % shipment.name)

            shipment.write({
                'is_return_journey': True,
                'route_locked': False,
            })
            shipment.estimated_route_ids = [(5, 0, 0)]
            shipment.with_context(rebuild_return_route=True)._compute_estimated_route_ids()

            # Skip customer pickup — package is already in logistics / hub custody
            pickup_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'pickup'
            )[:1]
            if pickup_leg:
                pickup_leg.write({
                    'state': 'skipped',
                    'completed_at': fields.Datetime.now(),
                })
            shipment._sync_active_leg()

            if current == shipment.source_hub_id and current == shipment.destination_hub_id:
                new_state = 'at_source_hub'
            elif current == shipment.source_hub_id:
                new_state = 'at_source_hub'
            elif current == shipment.destination_hub_id:
                new_state = 'at_destination_hub'
            else:
                new_state = 'at_source_hub'

            shipment._create_custody_event(
                'return_requested',
                to_custodian='hub',
                hub=current,
                note=note or _(
                    "Hub started free return to seller after delivery failure #%s "
                    "(customer pickup skipped — package already at hub)."
                ) % shipment.delivery_fail_count,
                leg=shipment.active_leg_id,
            )
            shipment._write_with_state({
                'state': new_state,
                'custodian_type': 'hub',
                'custodian_de_id': False,
                'current_hub_id': current.id,
                'delivery_executive_id': False,
                'is_return_journey': True,
                'route_locked': True,
            })
            shipment._sync_active_leg()
            if shipment.fulfilment_method != 'indiapost':
                shipment._kx_reverse_customer_cancel()
        return True

    def can_skip_hub_local_delivery(self, de=None):
        """Same-district (same source/dest hub) packages can go OFD after pickup without hub inventory."""
        self.ensure_one()
        if self.state not in ('picked', 'return_picked') or self.custodian_type != 'de':
            return False
        if de and self.custodian_de_id and self.custodian_de_id != de:
            return False
        source = self.source_hub_id
        dest = self.destination_hub_id
        if not source or not dest or source != dest:
            return False
        # Cross-district always requires hubs
        if self.shipping_from_district_id and self.shipping_to_district_id:
            if self.shipping_from_district_id != self.shipping_to_district_id:
                return False
        return True

    def action_skip_hub_local_delivery(self, actor_de=None, scanned_code=None, note=None):
        """Same-district shortcut: after pickup, go directly out for delivery (skip hub inventory).

        Completes the pickup leg, marks any non-delivery leftover legs as skipped,
        starts the delivery leg, and sets custody/state to out_for_delivery.
        """
        for shipment in self:
            de = actor_de or shipment.custodian_de_id or shipment.delivery_executive_id
            if not shipment.can_skip_hub_local_delivery(de):
                raise UserError(
                    _("Shipment %s is not eligible for local delivery skip-hub "
                      "(requires same-district / same hub, picked/return_picked, DE custody).")
                    % shipment.name
                )
            shipment._sync_active_leg()
            pickup_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'pickup' and l.state != 'done'
            )[:1]
            delivery_leg = shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type == 'delivery' and l.state not in ('done', 'skipped')
            )[:1]
            if pickup_leg:
                if pickup_leg.state in ('planned', 'assigned', 'in_progress'):
                    shipment._complete_leg(pickup_leg)
            # Skip any non-delivery legs still open (should be none on same-hub routes)
            for leg in shipment.estimated_route_ids.filtered(
                lambda l: l.operation_type != 'delivery' and l.state not in ('done', 'skipped')
            ):
                leg.write({
                    'state': 'skipped',
                    'completed_at': fields.Datetime.now(),
                })
            if delivery_leg:
                shipment._assign_leg_de(delivery_leg, de, start=True)
            shipment._create_custody_event(
                'skip_hub_local',
                to_custodian='de',
                hub=shipment.source_hub_id,
                actor_de=de,
                scanned_code=scanned_code or shipment.name,
                note=note or _("Local same-district delivery — hub inventory skipped."),
                leg=delivery_leg,
            )
            shipment._write_with_state({
                'state': 'out_for_delivery',
                'custodian_type': 'de',
                'custodian_de_id': de.id if de else False,
                'delivery_executive_id': de.id if de else shipment.delivery_executive_id.id,
                'current_hub_id': False,
                'active_leg_id': delivery_leg.id if delivery_leg else False,
            })
            shipment._lock_route()
        return True

    company_id = fields.Many2one('res.company', string='Company', required=True, default=lambda self: self.env.company)

    seller_id = fields.Many2one('logistics.seller', string='Seller', required=True)
    sale_point_id = fields.Many2one(
        'logistics.seller.location', string='Sale point', ondelete='restrict',
        help='Extra pickup address used for this shipment. Empty means the seller address.',
    )
    order_id = fields.Many2one('logistics.order', string='Order', ondelete='cascade')
    delivery_executive_id = fields.Many2one(
        'logistics.delivery.executive',
        string='Delivery Executive',
        help='Current / last-mile delivery executive.',
    )
    pickup_executive_id = fields.Many2one(
        'logistics.delivery.executive',
        string='Pickup Executive',
        tracking=True,
        help='Pickup executive auto-assigned from seller origin pincode (or set manually).',
    )
    order_date = fields.Date(string='Order Date', required=True, default=fields.Date.context_today)

    @api.depends('seller_id')
    def _compute_shippping_from(self):
        for shipment in self:
            if shipment.seller_id:
                shipment.shipping_from_name = shipment.seller_id.name
                shipment.shipping_from_address = '\n'.join([shipment.seller_id.street or '', shipment.seller_id.street2 or '']) if shipment.seller_id.street or shipment.seller_id.street2 else ''
                shipment.shipping_from_zip = shipment.seller_id.zip
                shipment.shipping_from_district_id = shipment.seller_id.district_id
                shipment.shipping_from_state_id = shipment.seller_id.state_id
                shipment.shipping_from_country_id = shipment.seller_id.country_id

    # Shipping From Address
    shipping_from_name = fields.Char(string='Shipping From Name', compute='_compute_shippping_from', store=True, readonly=False)
    shipping_from_phone = fields.Char(string='Shipping From Phone')
    shipping_from_address = fields.Text(string='Shipping From Address', compute='_compute_shippping_from', store=True, readonly=False)
    shipping_from_zip = fields.Char(string='Shipping From Pincode', compute='_compute_shippping_from', store=True, readonly=False, required=True)
    @api.onchange('shipping_from_zip')
    def _onchange_shipping_from_zip(self):
        if self.shipping_from_zip:
            pincode_info = self.env['logistics.district'].get_district_from_pincode(self.shipping_from_zip)
            self.shipping_from_district_id = pincode_info['district_id'].id if pincode_info['district_id'] else False
            self.shipping_from_state_id = pincode_info['district_id'].state_id.id if pincode_info['district_id'] else False
    
    shipping_from_district_id = fields.Many2one('logistics.district', string='Shipping From District', compute='_compute_shippping_from', store=True, readonly=False)
    shipping_from_state_id = fields.Many2one('res.country.state', string='Shipping From State', compute='_compute_shippping_from', store=True, readonly=False)
    shipping_from_country_id = fields.Many2one('res.country', string='Shipping From Country', compute='_compute_shippping_from', store=True, readonly=False)

    # Shipping To Address
    shipping_to_name = fields.Char(string='Shipping To Name',)
    shipping_to_address = fields.Text(string='Shipping To Address', required=True)
    shipping_to_zip = fields.Char(string='Shipping To Pincode', required=True)
    @api.onchange('shipping_to_zip')
    def _onchange_shipping_to_zip(self):
        if self.shipping_to_zip:
            pincode_info = self.env['logistics.district'].get_district_from_pincode(self.shipping_to_zip)
            self.shipping_to_district_id = pincode_info['district_id'].id if pincode_info['district_id'] else False
            self.shipping_to_state_id = pincode_info['district_id'].state_id.id if pincode_info['district_id'] else False

    shipping_to_district_id = fields.Many2one('logistics.district', string='Shipping To District')
    shipping_to_state_id = fields.Many2one('res.country.state', string='Shipping To State', default=lambda self: self.env.company.state_id.id)
    shipping_to_country_id = fields.Many2one('res.country', string='Shipping To Country', default=lambda self: self.env.company.partner_id.country_id.id) 
    shipping_to_mobile = fields.Char(string='Shipping To Mobile Number', required=True)
    shipping_to_email = fields.Char(string='Shipping To Email')

    @api.constrains('shipping_to_mobile', 'shipping_to_address', 'shipping_to_zip')
    def _check_customer_contact_required(self):
        for rec in self:
            if not (rec.shipping_to_mobile or '').strip():
                raise ValidationError(_('Customer phone (Shipping To Mobile) is required.'))
            if not (rec.shipping_to_address or '').strip():
                raise ValidationError(_('Customer address (Shipping To Address) is required.'))
            if not (rec.shipping_to_zip or '').strip():
                raise ValidationError(_('Customer pincode (Shipping To Pincode) is required.'))

    # Billing Address
    billing_same_as_shipping = fields.Boolean(string='Same as Shipping', default=True)
    billing_name = fields.Char(string='Billing Name',)
    billing_address = fields.Text(string='Billing Address')
    billing_zip = fields.Char(string='Billing Pincode')
    @api.onchange('billing_zip')
    def _onchange_billing_zip(self):
        if self.billing_zip:
            pincode_info = self.env['logistics.district'].get_district_from_pincode(self.billing_zip)
            self.billing_district_id = pincode_info['district_id'].id if pincode_info['district_id'] else False
            self.billing_state_id = pincode_info['district_id'].state_id.id if pincode_info['district_id'] else False

    billing_district_id = fields.Many2one('logistics.district', string='Billing District')
    billing_state_id = fields.Many2one('res.country.state', string='Billing State', default=lambda self: self.env.company.state_id.id)
    billing_country_id = fields.Many2one('res.country', string='Billing Country', default=lambda self: self.env.company.partner_id.country_id.id)

    @api.onchange('shipping_to_name', 'shipping_to_address', 'shipping_to_zip', 'shipping_to_district_id', 'shipping_to_state_id', 'shipping_to_country_id')
    def _onchange_shipping_to_address(self):
        if self.billing_same_as_shipping:
            self.billing_name = self.shipping_to_name
            self.billing_address = self.shipping_to_address
            self.billing_zip = self.shipping_to_zip
            self.billing_district_id = self.shipping_to_district_id
            self.billing_state_id = self.shipping_to_state_id
            self.billing_country_id = self.shipping_to_country_id

    estimated_delivery_date = fields.Date(string='Estimated Delivery Date')
    actual_delivery_date = fields.Datetime(string='Actual Delivery Date')
    delivery_remarks = fields.Text(string="Delivery Remarks")
    delivery_fail_count = fields.Integer(
        string='Delivery Fail Count',
        default=0,
        copy=False,
        tracking=True,
        help='How many times last-mile delivery failed (customer not accepted).',
    )

    order_payment_type = fields.Selection([('prepaid', 'Prepaid'), ('cod', 'COD'), ('na', 'Not Applicable')], string='Order Payment Type', required=True, default='prepaid')
    cod_payment_method = fields.Selection([('cash', 'Cash'), ('upi', 'UPI')], string='COD Payment Method')

    delivery_charges_subtotal = fields.Monetary(string='Delivery Charges (Subtotal)', currency_field='currency_id', compute='_compute_delivery_charges', store=True, readonly=False)
    @api.depends('total_weight', 'shipping_from_district_id', 'shipping_to_district_id', 'tax_percentage')
    def _compute_delivery_charges(self):
        for record in self:
            if record.total_weight:
                same_district = (record.shipping_from_district_id == record.shipping_to_district_id)
                package_id = record.seller_id.delivery_package_id.id if record.seller_id.delivery_package_id else None
                record.delivery_charges_subtotal = self.env['logistics.delivery.charges'].sudo().calculate_delivery_charge(
                    record.total_weight, same_district, package_id=package_id)
            record.delivery_charges_total = record.delivery_charges_subtotal * (1 + record.tax_percentage) if record.tax_percentage else record.delivery_charges_subtotal

    @api.model
    def _kx_recompute_open_network_charges(self):
        """Reprice open hub-network shipments after the rate card changes.

        Only drafts and pickups that were not priced by hand. India Post
        quotes and anything already moving stay on the price they were booked at.
        """
        if 'fulfilment_method' not in self._fields:
            return True
        shipments = self.search([
            ('fulfilment_method', '=', 'own_network'),
            ('state', 'in', ('order_added', 'pickup_requested')),
            ('delivery_charge_override_signature', '=', False),
        ])
        if shipments:
            shipments.modified(['total_weight'])
            shipments.flush_recordset([
                'delivery_charges_subtotal', 'delivery_charges_total',
            ])
        return True

    delivery_charges_total = fields.Monetary(string='Delivery Charges (Incl. Tax)', currency_field='currency_id', compute='_compute_delivery_charges', store=True)
    tax_percentage = fields.Float(string='Tax Percentage', default=0)
    total_weight = fields.Float(string='Total Weight (Kg)', digits=(16, 3), default=0.0)
    currency_id = fields.Many2one('res.currency', string='Currency', default=lambda self: self.env.company.currency_id.id)

    # -------------------------------------------------------------------------
    # Delivery charge integrity
    #
    # The delivery charge is a payment instruction: action_add_wallet_transaction
    # debits the seller's wallet with it. Portal sellers hold read/write/create
    # on logistics.shipment because they raise their own consignments and
    # declare the weight and the two addresses, so the charge cannot be defended
    # with access rights alone — every field that decides the number has to be
    # guarded in the model. Two independent layers:
    #
    #   1. :meth:`_check_delivery_charge_write` refuses a write to the charge
    #      fields unless the *real* user is a Logistics Administrator. Every
    #      portal controller runs sudo() and sudo() leaves env.user as the real
    #      user, so the check still fires there. Trusted server code opts in
    #      with ``allow_delivery_charge_write``, the same convention ``state``
    #      and ``logistics.seller.fulfilment_method`` already use.
    #   2. :meth:`_delivery_charge_to_bill` prices the shipment again from the
    #      seller's declarations at the moment of the debit and bills *that*,
    #      never the stored column. This is what holds if a write path is ever
    #      missed by layer 1.
    #
    # Layer 2 would destroy the manual price ops legitimately sets on the
    # backend form (the fields are readonly=False precisely so they can), so an
    # administrator's edit is recorded as an override: the amount, who set it,
    # and a fingerprint of the inputs it was priced against. At debit time the
    # override wins while its fingerprint still describes the shipment. That is
    # the whole distinction between an override and tampering — provenance, not
    # the value in the column. A tampered column has no stamp (layer 1 refuses
    # the write that would create one) so it is recomputed away, and a stamped
    # price stops applying the moment the shipment it was quoted for changes.
    # -------------------------------------------------------------------------
    delivery_charge_override_amount = fields.Monetary(
        string='Manual Delivery Charge', currency_field='currency_id',
        readonly=True, copy=False, tracking=True,
        help='Price set by hand by a Logistics Administrator. Held separately '
             'from the calculated charge so the wallet debit can tell an '
             'approved override from a tampered value.',
    )
    delivery_charge_override_signature = fields.Char(
        string='Manual Charge Inputs', readonly=True, copy=False,
        help='Fingerprint of the shipment as it stood when the manual charge '
             'was set. Kept as readable text rather than a hash so a lapsed '
             'override can be diagnosed by eye. The override applies while it '
             'still matches; once the weight, route or tax moves, the rate '
             'card takes over again.',
    )
    delivery_charge_override_uid = fields.Many2one(
        'res.users', string='Charge Overridden By', readonly=True, copy=False,
        tracking=True,
    )
    delivery_charge_override_on = fields.Datetime(
        string='Charge Overridden On', readonly=True, copy=False,
    )

    def _can_write_delivery_charge(self):
        """Whether the current user may set what a seller is billed.

        Checks the *real* user rather than the superuser flag, so a ``sudo()``
        made while serving a portal request is still refused.
        """
        if self.env.context.get('allow_delivery_charge_write'):
            return True
        return self.env.user.has_group(DELIVERY_CHARGE_ADMIN_GROUP)

    def _delivery_charge_guarded_fields(self):
        """The fields only logistics staff may write.

        A method rather than a bare constant so a carrier that prices from
        somewhere other than the rate card can add its own inputs to the same
        guard instead of growing a second one.
        """
        return DELIVERY_CHARGE_FIELDS

    def _check_delivery_charge_write(self, vals):
        attempted = [name for name in self._delivery_charge_guarded_fields()
                     if name in vals]
        if attempted and not self._can_write_delivery_charge():
            raise AccessError(_(
                "The delivery charge is calculated by KeralaXpress from the "
                "rate card and cannot be set by hand (%(fields)s). Declare the "
                "weight and the pickup and delivery addresses and the charge "
                "follows; contact KeralaXpress support if a price looks wrong.",
                fields=', '.join(attempted),
            ))

    def _round_charge(self, amount):
        currency = self.currency_id
        return currency.round(amount) if currency \
            else float_round(amount, precision_digits=2)

    def _charge_rounding(self):
        return self.currency_id.rounding or 0.01

    def _delivery_charge_signature_parts(self):
        """Every input the delivery charge is priced from, in a fixed order.

        Deliberately exhaustive rather than clever: a new pricing input is
        added here and a manual override starts lapsing on it automatically,
        rather than needing a matching comparison remembered elsewhere.
        """
        self.ensure_one()
        return [
            CHARGE_SIGNATURE_VERSION,
            # Grams, so a rounding difference cannot hide a real change.
            'w%d' % round((self.total_weight or 0.0) * 1000),
            'from%d' % (self.shipping_from_district_id.id or 0),
            'to%d' % (self.shipping_to_district_id.id or 0),
            'tax%d' % round((self.tax_percentage or 0.0) * 10000),
            'pkg%d' % (self.seller_id.delivery_package_id.id or 0),
        ]

    def _delivery_charge_signature(self):
        self.ensure_one()
        return '|'.join(self._delivery_charge_signature_parts())

    def _authoritative_delivery_charge(self):
        """Price this shipment from inputs the seller cannot fake.

        The seller declares the weight and the two addresses; the rate card,
        the seller's package and the tax rate are ours. Nothing here reads the
        stored charge columns, which is the entire point — those are what a
        tampering seller controls.

        :return: ``(subtotal, total including tax)``, rounded to the currency.
        """
        self.ensure_one()
        subtotal = self.env['logistics.delivery.charges'].sudo().calculate_delivery_charge(
            self.total_weight,
            self.shipping_from_district_id == self.shipping_to_district_id,
            package_id=self.seller_id.delivery_package_id.id or None,
        )
        total = subtotal * (1 + self.tax_percentage) if self.tax_percentage \
            else subtotal
        return self._round_charge(subtotal), self._round_charge(total)

    def _sync_delivery_charge_override(self):
        """Record whether the stored charge is a manual price, after a staff write.

        Only reached once :meth:`_check_delivery_charge_write` has passed, so
        anything stamped here was set by an administrator or by trusted server
        code. A charge that merely agrees with the rate card is not an
        override: the backend form re-sends these fields on every save
        (``force_save="1"``) and an ops edit to the weight legitimately moves
        them, and neither is a deliberate deviation from the calculated price.
        """
        for record in self:
            _subtotal, computed = record._authoritative_delivery_charge()
            deviates = float_compare(
                record.delivery_charges_total, computed,
                precision_rounding=record._charge_rounding(),
            ) != 0
            if deviates:
                # Stamped by trusted code, hence the context key: the stamp is
                # what the debit believes, so the fields carrying it are
                # guarded just as tightly as the charge itself.
                record.with_context(allow_delivery_charge_write=True).write({
                    'delivery_charge_override_amount': record.delivery_charges_total,
                    'delivery_charge_override_signature': record._delivery_charge_signature(),
                    'delivery_charge_override_uid': self.env.user.id,
                    'delivery_charge_override_on': fields.Datetime.now(),
                })
            elif record.delivery_charge_override_signature:
                record._clear_delivery_charge_override()

    def _clear_delivery_charge_override(self):
        """Drop a manual price that no longer applies.

        Written rather than left behind so the record cannot come back to life
        if the shipment is later edited back to the inputs it was quoted for.
        """
        self.with_context(allow_delivery_charge_write=True).write({
            'delivery_charge_override_amount': 0.0,
            'delivery_charge_override_signature': False,
            'delivery_charge_override_uid': False,
            'delivery_charge_override_on': False,
        })

    def _delivery_charge_override_applies(self):
        """Whether a manual price still describes the shipment it was set for."""
        self.ensure_one()
        stamped = self.delivery_charge_override_signature
        return bool(stamped) and stamped == self._delivery_charge_signature()

    def _log_delivery_charge_note(self, message):
        """Leave an internal note an administrator can find.

        Also logged to the server log: a chatter failure must not swallow the
        only record that a shipment was priced against a tampered column.
        """
        self.ensure_one()
        _logger.warning('Shipment %s: %s', self.name, message)
        try:
            self.sudo().message_post(
                body=Markup('<p>%s</p>') % message,
                subtype_xmlid='mail.mt_note',
            )
        except Exception:  # noqa: BLE001 - never block a debit on chatter
            _logger.exception(
                'Could not post the delivery charge note on shipment %s',
                self.name,
            )

    def _delivery_charge_to_bill(self):
        """The amount to debit, priced afresh at the moment money moves.

        Authoritative by construction: the return value is either the rate card
        price recomputed here, or an override an administrator stamped and that
        still applies. The stored ``delivery_charges_total`` is never billed,
        and is corrected to match when it disagrees.
        """
        self.ensure_one()
        currency = self.currency_id
        as_money = currency.format if currency else lambda amount: '%.2f' % amount

        if self._delivery_charge_override_applies():
            amount = self._round_charge(self.delivery_charge_override_amount)
            self._log_delivery_charge_note(_(
                "Wallet debited at the manual delivery charge of %(amount)s "
                "set by %(user)s. The rate card is not applied while this "
                "override stands.",
                amount=as_money(amount),
                user=self.delivery_charge_override_uid.display_name or _('an administrator'),
            ))
            return amount

        subtotal, computed = self._authoritative_delivery_charge()
        if not self.total_weight:
            # Pricing a weightless parcel gives 0.00, which would ship it for
            # free. Refuse instead: there is nothing to price it from.
            raise UserError(_(
                "Shipment %(awb)s has no weight, so its delivery charge cannot "
                "be calculated. Enter the parcel weight before requesting "
                "pickup.",
                awb=self.name,
            ))

        if self.delivery_charge_override_signature:
            self._log_delivery_charge_note(_(
                "The manual delivery charge of %(manual)s set by %(user)s no "
                "longer applies: the shipment changed after it was set. The "
                "rate card price of %(computed)s has been charged instead.",
                manual=as_money(self._round_charge(self.delivery_charge_override_amount)),
                user=self.delivery_charge_override_uid.display_name or _('an administrator'),
                computed=as_money(computed),
            ))
            self._clear_delivery_charge_override()
        elif float_compare(self.delivery_charges_total, computed,
                           precision_rounding=self._charge_rounding()) != 0:
            self._log_delivery_charge_note(_(
                "The stored delivery charge of %(stored)s did not match the "
                "rate card, which prices %(weight).3f kg on this route at "
                "%(computed)s. The wallet has been debited %(computed)s and "
                "the shipment corrected. A stored charge that disagrees with "
                "the rate card was written outside the backend form — please "
                "check how it was changed.",
                stored=as_money(self.delivery_charges_total),
                weight=self.total_weight,
                computed=as_money(computed),
            ))

        if float_compare(self.delivery_charges_total, computed,
                         precision_rounding=self._charge_rounding()) != 0 \
                or float_compare(self.delivery_charges_subtotal, subtotal,
                                 precision_rounding=self._charge_rounding()) != 0:
            self.with_context(allow_delivery_charge_write=True).write({
                'delivery_charges_subtotal': subtotal,
                'delivery_charges_total': computed,
            })
        return computed

    item_description = fields.Text(string='Item Description')
    total_order_value = fields.Monetary(string='Total Order Amount', currency_field='currency_id', default=0.0)
    cod_amount = fields.Monetary(string='COD Amount', currency_field='currency_id', default=0.0)
    @api.onchange('order_payment_type')
    def _onchange_order_payment_type(self):
        if self.order_payment_type == 'prepaid':
            if self.cod_payment_transfer_ids:
                raise UserError("Payment method cannot be changed for orders with existing COD Payment Transfers. Please delete all the related Transfers before changing payment type.")
            self.cod_amount = 0.0
        elif self.order_payment_type == 'cod':
            self.cod_amount = self.total_order_value
        else:
            self.cod_amount = 0.0
    seller_notes = fields.Text(string='Seller Notes')

    pickup_requested_on = fields.Datetime(string='Pickup Requested On')
    picked_on = fields.Datetime(string='Picked On')
    delivered_on = fields.Datetime(string='Delivered On')
    delivery_duration_hours = fields.Float(
        string='Delivery Duration (Hours)',
        compute='_compute_delivery_duration',
        store=True,
        help='Hours from pickup to customer delivery (outbound delivered only).',
    )
    delivery_duration_display = fields.Char(
        string='Time to Deliver',
        compute='_compute_delivery_duration',
        store=True,
        help='Human-readable pickup → delivery duration, e.g. "5h 20m" or "2d 3h".',
    )

    @api.depends('picked_on', 'delivered_on', 'actual_delivery_date', 'state', 'is_return_journey')
    def _compute_delivery_duration(self):
        for rec in self:
            rec.delivery_duration_hours = 0.0
            rec.delivery_duration_display = False
            if rec.is_return_journey or rec.state != 'delivered':
                continue
            picked = rec.picked_on
            delivered = rec.delivered_on or rec.actual_delivery_date
            if not picked or not delivered:
                continue
            delta = delivered - picked
            total_seconds = int(delta.total_seconds())
            if total_seconds < 0:
                continue
            rec.delivery_duration_hours = total_seconds / 3600.0
            rec.delivery_duration_display = rec._format_delivery_duration(total_seconds)

    @staticmethod
    def _format_delivery_duration(total_seconds):
        """Format seconds as '5h 20m' (<1 day) or '2d 3h' (≥1 day)."""
        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60
        if days:
            return f"{days}d {hours}h"
        if hours:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"

    state = fields.Selection(delivery_states, string='Delivery Status', default='order_added', tracking=True)

    @api.model
    def _domain_not_unbooked(self):
        """Booked shipments only. ``order_added`` is the draft/unbooked equivalent,
        and a shipment that exists only because its order is still draft is omitted
        from seller badges even if state was written ahead of the order.
        """
        return [
            ('state', '!=', 'order_added'),
            '|',
            ('order_id', '=', False),
            ('order_id.state', '!=', 'draft'),
        ]

    def _portal_awb_print_state_one(self):
        self.ensure_one()
        if self.state in ('order_added', 'cancelled'):
            return False
        if self.fulfilment_method == 'indiapost' and not self.portal_indiapost_arn():
            # Booking runs after Request Pickup; the label would fall back to
            # the KX AWB barcode, which India Post cannot scan.
            if self.indiapost_booking_state == 'error' \
                    and not self.indiapost_booking_in_progress:
                return 'failed'
            return 'pending'
        return 'ready'

    def portal_awb_print_state(self):
        """Seller portal Print control state for this set of shipments.

        ``'ready'``: every AWB can print. ``'pending'``: an India Post booking
        has not stored its article number yet (poll). ``'failed'``: the last
        India Post booking attempt errored (stop polling). ``False``: draft or
        cancelled, never printable.
        """
        if not self:
            return False
        states = {shipment._portal_awb_print_state_one() for shipment in self}
        if False in states:
            return False
        for state in ('pending', 'failed'):
            if state in states:
                return state
        return 'ready'

    def portal_awb_printable(self):
        """Seller portal may print AWBs only after pickup, never for drafts/cancelled,
        and India Post only once the article number (ARN) is stored."""
        return self.portal_awb_print_state() == 'ready'

    wallet_transaction_id = fields.Many2one("logistics.wallet.transaction", string="Wallet Transaction (Legacy)")

    def _kx_may_post_wallet_debit(self):
        """Who may press Deduct from Wallet.

        Request Pickup, the seller API and India Post autobook do not use
        this. They debit through :meth:`_kx_post_delivery_charge_debit`, which
        ``action_request_pickup`` calls directly. That method is not an RPC
        entry point, and this check does not honour a context flag, so office
        staff cannot opt in by passing one on ``action_add_wallet_transaction``.
        Portal sellers are not office staff; a staff login that also has the
        portal group does not inherit that exception.
        """
        user = self.env.user
        if user.has_group(DELIVERY_CHARGE_ADMIN_GROUP):
            return True
        if user.has_group('keralariders_logistics.group_staff_wallet'):
            return True
        if user.has_group('keralariders_logistics.group_logistics_hub_manager'):
            return True
        if user.has_group('keralariders_logistics.group_logistics_executive'):
            return True
        if user.has_group('base.group_portal') and not user.has_group(
                'keralariders_logistics.group_staff_base'):
            return True
        return False

    def _kx_may_post_cod(self):
        return self.env.user.has_group(DELIVERY_CHARGE_ADMIN_GROUP)

    def action_add_wallet_transaction(self):
        """Manual Deduct from Wallet button and its RPC.

        Booking does not come through here. ``action_request_pickup`` calls
        :meth:`_kx_post_delivery_charge_debit` so the seller's own pickup can
        debit when the caller is the public API user or a portal seller.
        """
        if not self._kx_may_post_wallet_debit():
            raise AccessError(_(
                "Only KeralaXpress wallet staff or a Logistics Administrator "
                "can deduct a delivery charge from a seller wallet."
            ))
        return self._kx_post_delivery_charge_debit()

    def _kx_prepare_delivery_charge_debit(self):
        """Refresh anything the debit is about to bill. Does not move money."""
        return True

    def _kx_post_delivery_charge_debit(self):
        """Debit this shipment's delivery charge from the seller wallet.

        Idempotent: a shipment that already has ``wallet_transaction_id`` is
        left alone, so pickup and a later manual deduct cannot charge twice.
        Not exposed over RPC (leading underscore).
        """
        if not self.seller_id:
            raise UserError(f'Seller must be set before adding Wallet Transaction!')
        if not self.seller_id.wallet_ids:
            raise UserError(f'No Wallets found for this Seller!')
        if not self.wallet_transaction_id:
            wallet = self.seller_id.wallet_ids[0]
            # Priced again from the seller's declarations here, immediately
            # before the money moves, so a stored charge that was tampered with
            # (or left stale) cannot decide either the balance check or the
            # debit. See "Delivery charge integrity" above.
            charge = self._delivery_charge_to_bill()
            # Check wallet balance
            if wallet.balance < charge:
                raise UserError(f'Insufficient balance available in your Wallet. Current balance is {wallet.currency_id.format(wallet.balance)}. Please recharge before proceeding')

            transaction = self.env['logistics.wallet.transaction'].sudo().create({
                'wallet_id': wallet.id,
                'amount': -charge,
                'transaction_date': fields.Date.context_today(self),
                'shipment_id': self.id,
                'reference': self.display_name,
            })
            # Guarded field: the link is what records that this shipment has
            # been paid for, so only trusted code may set it.
            self.with_context(allow_delivery_charge_write=True).write({
                'wallet_transaction_id': transaction.id,
            })

    def _kx_is_hub_network_cod(self):
        """Own-network shipment whose COD is advanced on pickup."""
        self.ensure_one()
        return (
            self.fulfilment_method == 'own_network'
            and self.order_payment_type == 'cod'
            and (self.cod_amount or 0.0) > 0.0
        )

    def _kx_delivery_refund_reference(self):
        self.ensure_one()
        return 'KX-DLV-REFUND:%s' % self.id

    def _kx_delivery_restore_reference(self):
        self.ensure_one()
        return 'KX-DLV-RESTORE:%s' % self.id

    def _kx_wallet_line(self, reference):
        self.ensure_one()
        return self.env['logistics.wallet.transaction'].sudo().search([
            ('shipment_id', '=', self.id),
            ('reference', '=', reference),
        ], limit=1)

    def _kx_credit_cod_on_hub_receive(self, prior_state):
        """Credit COD when the hub takes an outbound parcel that pickup missed.

        A rider pickup already credits KeralaXpress COD. The hub manager can
        also take the parcel straight from the seller, or receive it at a
        hub that is not the next stop. That receive is still the pickup for
        the seller's COD, and it must not credit a second time. Returns and
        India Post are left alone.
        """
        self.ensure_one()
        if self.is_return_journey:
            return
        if prior_state not in ('order_added', 'pickup_requested', 'picked', 'in_transit'):
            return
        self._kx_settle_own_network_cod_on_pickup()

    def _kx_settle_own_network_cod_on_pickup(self):
        """Credit pending COD. The delivery charge taken at booking stays.

        Outbound hub-network COD only. A return pickup, a prepaid parcel,
        and a second scan do not post again. India Post is left to its
        delivery credit. Pickup must not credit the shipping fee back:
        that fee is KeralaXpress's charge for carrying the parcel.
        """
        Transfer = self.env['logistics.account.transfer']
        for shipment in self:
            if not shipment._kx_is_hub_network_cod():
                continue
            Transfer.action_create_own_network_cod_pickup(shipment)

    def _kx_refund_delivery_charge_on_cod_pickup(self):
        """Do not return the delivery charge when a parcel is picked up.

        Older pickups posted ``KX-DLV-REFUND`` lines. Those stay on the
        ledger so a later return can still put that money back. New
        pickups leave the booking debit where it is.
        """
        return

    def _kx_shipment_wallet_lines(self):
        self.ensure_one()
        return self.env['logistics.wallet.transaction'].sudo().search([
            ('shipment_id', '=', self.id),
        ])

    def _kx_outstanding_delivery_charge(self):
        """Delivery charge still taken from the recharge wallet."""
        self.ensure_one()
        held = -sum(self._kx_shipment_wallet_lines().mapped('amount'))
        return self._round_charge(max(held, 0.0))

    def _kx_refund_outstanding_delivery_charge(self):
        """Credit the recharge wallet for the delivery charge still held.

        A second call finds nothing left to return. A later successful
        delivery debits it again.
        """
        self.ensure_one()
        amount = self._kx_outstanding_delivery_charge()
        if amount <= 0.0:
            return
        wallet = (
            self.seller_id.wallet_ids[:1]
            or (self.wallet_transaction_id.wallet_id
                if self.wallet_transaction_id else False)
        )
        if not wallet:
            return
        self.env['logistics.wallet.transaction'].sudo().create({
            'wallet_id': wallet.id,
            'amount': amount,
            'transaction_date': fields.Date.context_today(self),
            'shipment_id': self.id,
            'order_id': self.order_id.id if self.order_id else False,
            'reference': 'KX-CANCEL-CHARGE:%s' % self.id,
            'description': _(
                'Delivery charge returned on cancel of %s'
            ) % (self.name or ''),
        })
        self.env['logistics.wallet'].browse(wallet.id).invalidate_recordset()

    def _kx_reverse_premature_failure_refund(self):
        """Take back a delivery-charge refund that a temporary failure posted.

        Uses the same reference as a later successful delivery, so a retry
        that is then delivered does not debit the charge a second time.
        """
        self.ensure_one()
        lines = self._kx_shipment_wallet_lines()
        refunded = 0.0
        recharged = 0.0
        for line in lines:
            ref = line.reference or ''
            if ref.startswith('KX-CANCEL-CHARGE:'):
                refunded += line.amount or 0.0
            elif ref.startswith('KX-CANCEL-RECHARGE:'):
                recharged += line.amount or 0.0
        amount = self._round_charge(refunded + recharged)
        if amount <= 0.0:
            return
        wallet = lines[:1].wallet_id or self.seller_id.wallet_ids[:1]
        if not wallet:
            return
        self.env['logistics.wallet.transaction'].sudo().create({
            'wallet_id': wallet.id,
            'amount': -amount,
            'transaction_date': fields.Date.context_today(self),
            'shipment_id': self.id,
            'order_id': self.order_id.id if self.order_id else False,
            'reference': 'KX-CANCEL-RECHARGE:%s' % self.id,
            'description': _(
                'Delivery charge refund reversed on %s. Delivery failed is '
                'not a final return.'
            ) % (self.name or ''),
        })
        self.env['logistics.wallet'].browse(wallet.id).invalidate_recordset()

    def _kx_correct_premature_delivery_failed_money(self):
        """Undo KeralaXpress money posted while a parcel is still delivery-failed.

        Those returns and delivery-charge refunds belong on the hub's final
        Return to seller. India Post transfers are not in this set. Womyt's
        pending COD is then brought to the agreed balance.
        """
        Transfer = self.env['logistics.account.transfer'].sudo()
        returns = Transfer.search([
            ('transfer_type', '=', 'cod_return'),
            ('state', '=', 'posted'),
            ('shipment_id.fulfilment_method', '=', 'own_network'),
            ('shipment_id.state', '=', 'delivery_failed'),
            ('shipment_id.is_return_journey', '=', False),
        ])
        shipments = returns.shipment_id
        if returns:
            returns.write({'state': 'cancelled'})
        for shipment in shipments:
            shipment._kx_reverse_premature_failure_refund()
        Transfer._kx_post_womyt_cod_balance_target()

    def _kx_recharge_refunded_delivery_charge(self):
        """Take the cancel refund back when a failed delivery is then delivered."""
        self.ensure_one()
        lines = self._kx_shipment_wallet_lines()
        refunded = 0.0
        recharged = 0.0
        for line in lines:
            ref = line.reference or ''
            if ref.startswith('KX-CANCEL-CHARGE:'):
                refunded += line.amount or 0.0
            elif ref.startswith('KX-CANCEL-RECHARGE:'):
                recharged += line.amount or 0.0
        amount = self._round_charge(refunded + recharged)
        if amount <= 0.0:
            return
        wallet = lines[:1].wallet_id or self.seller_id.wallet_ids[:1]
        if not wallet:
            return
        self.env['logistics.wallet.transaction'].sudo().create({
            'wallet_id': wallet.id,
            'amount': -amount,
            'transaction_date': fields.Date.context_today(self),
            'shipment_id': self.id,
            'order_id': self.order_id.id if self.order_id else False,
            'reference': 'KX-CANCEL-RECHARGE:%s' % self.id,
            'description': _(
                'Delivery charge taken again on delivery of %s'
            ) % (self.name or ''),
        })
        self.env['logistics.wallet'].browse(wallet.id).invalidate_recordset()

    def _kx_reverse_customer_cancel(self):
        """Debit the COD advance and return the delivery charge.

        Used when a shipment is cancelled, and when the hub marks a failed
        KeralaXpress parcel Return to seller. A temporary delivery failure
        does not call this. India Post is not handled here. A repeat does
        not move the money twice.
        """
        self.ensure_one()
        if self.fulfilment_method == 'indiapost':
            return
        if self._kx_is_hub_network_cod():
            self.env['logistics.account.transfer'].action_create_own_network_cod_return(
                self,
                reason=_('COD reversed because %s was cancelled.') % (self.name or ''),
            )
        self._kx_refund_outstanding_delivery_charge()

    def _kx_reinstate_after_retry_delivery(self):
        """Put the COD advance and the delivery charge back after a failed attempt is delivered."""
        self.ensure_one()
        if self.fulfilment_method == 'indiapost' or self.is_return_journey:
            return
        returns = self.env['logistics.account.transfer'].sudo().search([
            ('shipment_id', '=', self.id),
            ('transfer_type', '=', 'cod_return'),
            ('state', '=', 'posted'),
        ])
        if returns:
            returns.write({'state': 'cancelled'})
        self._kx_recharge_refunded_delivery_charge()

    def _kx_reverse_own_network_cod_on_return(self):
        """Debit the pickup COD. The booking delivery charge is left as it is.

        A delivery charge that an older pickup had refunded is taken back,
        because that refund should not have been given. Repeating the
        return does not move money again.
        """
        Transfer = self.env['logistics.account.transfer']
        for shipment in self:
            if not shipment._kx_is_hub_network_cod():
                continue
            Transfer.action_create_own_network_cod_return(shipment)
            shipment._kx_restore_delivery_charge_on_cod_return()

    def _kx_restore_delivery_charge_on_cod_return(self):
        """Debit the wallet for the delivery charge refunded at pickup, once."""
        self.ensure_one()
        reference = self._kx_delivery_restore_reference()
        if self._kx_wallet_line(reference):
            return
        refund = self._kx_wallet_line(self._kx_delivery_refund_reference())
        if not refund or not refund.wallet_id or (refund.amount or 0.0) <= 0.0:
            return
        amount = self._round_charge(refund.amount)
        if amount <= 0.0:
            return
        self.env['logistics.wallet.transaction'].sudo().create({
            'wallet_id': refund.wallet_id.id,
            'amount': -amount,
            'transaction_date': fields.Date.context_today(self),
            'shipment_id': self.id,
            'order_id': self.order_id.id if self.order_id else False,
            'reference': reference,
            'description': _(
                'Delivery charge restored on return of COD %s'
            ) % (self.name or ''),
        })

    def delete_wallet_transaction(self):
        # The money-out mirror of approving a recharge: this hands the seller
        # back the delivery charge they were debited. Public, and reachable
        # over RPC on a seller's own shipment — directly, or through
        # logistics.order.action_cancel_order, which calls it per shipment. Its
        # only previous defence was portal lacking unlink rights on
        # logistics.wallet.transaction, which is one ir.model.access.csv digit
        # away from being no defence at all. Reversing a debit is the same
        # trust decision as pricing one, so it asks the same question.
        if not self._can_write_delivery_charge():
            raise AccessError(_(
                "Only a Logistics Administrator can remove the wallet "
                "transaction for a shipment. Contact KeralaXpress support if "
                "a shipment was charged in error."
            ))
        if not self.wallet_transaction_id:
            raise UserError(_('No transaction linked to this Shipment'))
        self.wallet_transaction_id.unlink()

    def action_view_wallet_transaction(self):
        if self.wallet_transaction_id:
            return {
                'name': 'Wallet Transaction',
                'type': 'ir.actions.act_window',
                'res_model': 'logistics.wallet.transaction',
                'view_mode': 'list',
                'domain': [('id', '=', self.wallet_transaction_id.id)],
                'context': {'default_wallet_id': self.wallet_transaction_id.wallet_id.id},
            }

    cod_payment_transfer_ids = fields.Many2many("logistics.account.transfer", string="COD Payment Transfers")
    cod_paid_amount = fields.Monetary(string="COD Paid Amount", compute="_compute_cod_paid_balance_amount", store=True)
    cod_balance_amount = fields.Monetary(string="COD Balance Amount", compute="_compute_cod_paid_balance_amount", store=True)

    @api.depends('cod_payment_transfer_ids', 'cod_payment_transfer_ids.amount', 'cod_amount')
    def _compute_cod_paid_balance_amount(self):
        for rec in self:
            rec.cod_paid_amount = sum(rec.cod_payment_transfer_ids.mapped('amount'))
            rec.cod_balance_amount = rec.cod_amount - rec.cod_paid_amount

    def action_add_cod_payment_transfer(self):
        self.ensure_one()
        if not self._kx_may_post_cod():
            raise AccessError(_(
                "Only a Logistics Administrator can record a COD payment."
            ))
        from_account = self.env['logistics.account'].search([('account_type', 'in', ('cod_customer'))], limit=1)
        if not from_account:
            raise UserError(f'No COD Customer Account found! Please create atleast on account of type COD Customer Account before proceeding.')
        to_account = self.env['logistics.account'].search([('account_type', 'in', ('bank', 'cash'))], limit=1)
        if not to_account:
            raise UserError(f'No Bank or Cash account found! Please create atleast one Bank or Cash account before proceeding.')
        from_account = from_account[0]
        to_account = to_account[0]
        return {
            'name': 'COD Payment Wizard',
            'type': 'ir.actions.act_window',
            'res_model': 'logistics.cod.payment.wizard',
            'view_mode': 'form',
            'context': {
                'default_shipment_id': self.id,
                'default_amount': self.cod_balance_amount,
                'default_from_account_id': from_account.id,
                'default_to_account_id': to_account.id,
                'default_reference':  f'COD Payment for {self.name}',
                'default_seller_id': self.seller_id.id,

            },
            'target': 'new',
        }

    def action_view_cod_payment_transfers(self):
        self.ensure_one()
        if self.cod_payment_transfer_ids:
            return {
                'name': 'COD Account Transfers',
                'type': 'ir.actions.act_window',
                'res_model': 'logistics.account.transfer',
                'view_mode': 'list,form',
                'domain': [('id', 'in', self.cod_payment_transfer_ids.ids)],
                'context': {"create": 0, "no_create": 1},
            }

    def action_create_payment_cod_from_portal(self, payment_method: str):
        for rec in self:
            if rec.order_payment_type == 'cod' and rec.cod_balance_amount > 0:
                if payment_method == 'upi':
                    from_account_id = self.env['logistics.account'].search([('account_type', '=', 'cod_customer'), ('name', 'ilike', 'upi')], limit=1)
                elif payment_method == 'cash':
                    from_account_id = self.env['logistics.account'].search([('account_type', '=', 'cod_customer'), ('name', 'ilike', 'cash')], limit=1)

                cod_payment_wizard = self.env['logistics.cod.payment.wizard'].create({
                    'from_account_id': from_account_id.id,
                    'to_account_id': from_account_id.id, #dummy to_account
                    'shipment_id': rec.id,
                    'amount': self.cod_balance_amount,
                    'reference':  f'COD Payment for {self.name}',
                    'seller_id': self.seller_id.id,
                })
                cod_payment_wizard.from_account_id = from_account_id.id
                # Compute new to_account from from_account
                cod_payment_wizard._compute_to_account()
                cod_payment_wizard.action_create_transfer()