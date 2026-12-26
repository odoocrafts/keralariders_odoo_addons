"""Optional seller survey: one response per seller, collected from the portal."""

import re

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

MONTHLY_ORDER_SLABS = [
    ('1_50', '1–50'),
    ('51_100', '51–100'),
    ('101_200', '101–200'),
    ('201_500', '201–500'),
    ('501_1000', '501–1,000'),
    ('1000_plus', 'More than 1,000'),
]

HAS_WEBSITE = [
    ('yes', 'Yes'),
    ('no', 'No'),
]

# Domain-like URL, with or without a scheme. Rejects spaces and javascript:.
_WEB_URL_RE = re.compile(
    r'^(https?://)?'
    r'([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}'
    r'(:\d+)?'
    r'(/[^\s]*)?$',
    re.IGNORECASE,
)
_INSTAGRAM_HANDLE_RE = re.compile(r'^[A-Za-z0-9._]{1,30}$')
_INSTAGRAM_URL_RE = re.compile(
    r'^(https?://)?(www\.)?instagram\.com/[A-Za-z0-9._]+/?(\?[^\s]*)?$',
    re.IGNORECASE,
)
_ISSUES_MAX_LEN = 4000


def _normalize_web_url(value, label):
    """Accept a URL with or without https://. Empty stays empty."""
    raw = (value or '').strip()
    if not raw:
        return False
    if ' ' in raw or raw.lower().startswith('javascript:'):
        raise UserError(_('%s is not a valid URL.') % label)
    if not _WEB_URL_RE.match(raw):
        raise UserError(_('%s is not a valid URL.') % label)
    if not re.match(r'^https?://', raw, re.IGNORECASE):
        raw = 'https://' + raw
    return raw


def _normalize_instagram(value, label):
    """Accept an Instagram handle or a full profile URL."""
    raw = (value or '').strip()
    if not raw:
        return False
    if raw.startswith('@'):
        raw = raw[1:].strip()
    if _INSTAGRAM_HANDLE_RE.match(raw):
        return 'https://instagram.com/%s' % raw
    if not _INSTAGRAM_URL_RE.match(raw):
        raise UserError(_('%s must be an Instagram handle or profile URL.') % label)
    if not re.match(r'^https?://', raw, re.IGNORECASE):
        raw = 'https://' + raw.lstrip('/')
    return raw


class SellerSurvey(models.Model):
    _name = 'logistics.seller.survey'
    _description = 'Seller Survey'
    _order = 'submitted_on desc, id desc'
    _rec_name = 'seller_id'

    seller_id = fields.Many2one(
        'logistics.seller',
        string='Seller',
        required=True,
        ondelete='cascade',
        index=True,
    )
    monthly_order_slab = fields.Selection(
        MONTHLY_ORDER_SLABS,
        string='Monthly order volume',
        required=True,
    )
    has_website = fields.Selection(
        HAS_WEBSITE,
        string='Has website',
        required=True,
    )
    website_url = fields.Char(string='Website URL')
    store_url = fields.Char(string='Store URL')
    instagram_personal = fields.Char(string='Personal Instagram')
    instagram_store = fields.Char(string='Business Instagram')
    operations_issues = fields.Text(string='Day-to-day operations issues')
    submitted_on = fields.Datetime(string='Submitted on', readonly=True)

    _sql_constraints = [
        (
            'seller_survey_seller_uniq',
            'unique(seller_id)',
            'Each seller can have only one survey.',
        ),
    ]

    @api.constrains('has_website', 'website_url')
    def _check_website_url(self):
        for rec in self:
            if rec.has_website == 'yes' and not (rec.website_url or '').strip():
                raise ValidationError(_('Website URL is required when you have a website.'))

    @api.constrains('instagram_personal', 'instagram_store')
    def _check_instagram(self):
        for rec in self:
            if not (rec.instagram_personal or '').strip():
                raise ValidationError(_('Personal Instagram is required.'))
            if not (rec.instagram_store or '').strip():
                raise ValidationError(_('Business Instagram is required.'))

    @api.model
    def prepare_portal_vals(self, post):
        """Validate and normalise a portal survey POST into write values."""
        slab = (post.get('monthly_order_slab') or '').strip()
        valid_slabs = {key for key, _label in MONTHLY_ORDER_SLABS}
        if slab not in valid_slabs:
            raise UserError(_('Please choose your monthly order volume.'))

        has_website = (post.get('has_website') or '').strip().lower()
        if has_website not in ('yes', 'no'):
            raise UserError(_('Please say whether you have a website.'))

        website_url = _normalize_web_url(post.get('website_url'), _('Website URL'))
        if has_website == 'yes' and not website_url:
            raise UserError(_('Website URL is required when you have a website.'))
        if has_website == 'no':
            website_url = False

        store_url = _normalize_web_url(post.get('store_url'), _('Store URL'))
        instagram_personal = _normalize_instagram(
            post.get('instagram_personal'), _('Personal Instagram')
        )
        instagram_store = _normalize_instagram(
            post.get('instagram_store'), _('Business Instagram')
        )
        if not instagram_personal:
            raise UserError(_('Personal Instagram is required.'))
        if not instagram_store:
            raise UserError(_('Business Instagram is required.'))

        issues = (post.get('operations_issues') or '').strip()
        if len(issues) > _ISSUES_MAX_LEN:
            raise UserError(
                _('Day-to-day operations issues must be %s characters or fewer.')
                % _ISSUES_MAX_LEN
            )

        return {
            'monthly_order_slab': slab,
            'has_website': has_website,
            'website_url': website_url,
            'store_url': store_url,
            'instagram_personal': instagram_personal,
            'instagram_store': instagram_store,
            'operations_issues': issues or False,
        }

    @api.model
    def save_for_seller(self, seller, post):
        """Create or update the one survey that belongs to this seller."""
        if not seller:
            raise UserError(_('Only a seller can submit this survey.'))
        vals = self.prepare_portal_vals(post)
        vals['submitted_on'] = fields.Datetime.now()
        survey = self.sudo().search([('seller_id', '=', seller.id)], limit=1)
        if survey:
            survey.write(vals)
            return survey
        vals['seller_id'] = seller.id
        return self.sudo().create(vals)
