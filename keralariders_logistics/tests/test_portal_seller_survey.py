"""Seller portal survey: own answers only, website URL rule, reminder hide."""

import re

from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, tagged


def _csrf(html):
    match = re.search(r'name="csrf_token"[^>]*\bvalue="([^"]*)"', html)
    return match.group(1) if match else None


@tagged('post_install', '-at_install')
class TestSellerSurveyVals(TransactionCase):

    def test_prepare_portal_vals_requires_slab_and_website_choice(self):
        Survey = self.env['logistics.seller.survey']
        with self.assertRaises(UserError):
            Survey.prepare_portal_vals({
                'monthly_order_slab': '',
                'has_website': 'no',
            })
        with self.assertRaises(UserError):
            Survey.prepare_portal_vals({
                'monthly_order_slab': '1_50',
                'has_website': '',
            })

    def test_website_url_required_when_they_have_a_website(self):
        Survey = self.env['logistics.seller.survey']
        with self.assertRaises(UserError):
            Survey.prepare_portal_vals({
                'monthly_order_slab': '51_100',
                'has_website': 'yes',
                'website_url': '',
                'instagram_personal': '@kerala.shop',
                'instagram_store': '@keralastore',
            })
        vals = Survey.prepare_portal_vals({
            'monthly_order_slab': '51_100',
            'has_website': 'yes',
            'website_url': 'shop.example.com',
            'instagram_personal': '@kerala.shop',
            'instagram_store': '@keralastore',
        })
        self.assertEqual(vals['website_url'], 'https://shop.example.com')

    def test_instagram_accepts_handle_or_url(self):
        Survey = self.env['logistics.seller.survey']
        vals = Survey.prepare_portal_vals({
            'monthly_order_slab': '1_50',
            'has_website': 'no',
            'instagram_personal': '@kerala.shop',
            'instagram_store': 'https://instagram.com/keralastore',
        })
        self.assertEqual(vals['instagram_personal'], 'https://instagram.com/kerala.shop')
        self.assertEqual(vals['instagram_store'], 'https://instagram.com/keralastore')
        self.assertFalse(vals['website_url'])

    def test_instagram_handles_are_required(self):
        Survey = self.env['logistics.seller.survey']
        with self.assertRaises(UserError):
            Survey.prepare_portal_vals({
                'monthly_order_slab': '1_50',
                'has_website': 'no',
                'instagram_personal': '',
                'instagram_store': '@keralastore',
            })
        with self.assertRaises(UserError):
            Survey.prepare_portal_vals({
                'monthly_order_slab': '1_50',
                'has_website': 'no',
                'instagram_personal': '@kerala.shop',
                'instagram_store': '',
            })


@tagged('post_install', '-at_install')
class TestPortalSellerSurvey(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seller = cls.env['logistics.seller'].create({
            'name': 'Survey Portal Seller',
            'zip': '682001',
        })
        cls.seller.write({'fulfilment_method': 'own_network'})
        cls.portal_login = 'kx_survey_portal'
        cls.portal_user = cls.env['res.users'].create({
            'name': 'Survey Portal Seller',
            'login': cls.portal_login,
            'password': cls.portal_login,
            'partner_id': cls.seller.partner_id.id,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

        cls.other = cls.env['logistics.seller'].create({
            'name': 'Survey Other Seller',
            'zip': '682001',
        })
        cls.other.write({'fulfilment_method': 'own_network'})
        cls.other_login = 'kx_survey_other'
        cls.other_user = cls.env['res.users'].create({
            'name': 'Survey Other Seller',
            'login': cls.other_login,
            'password': cls.other_login,
            'partner_id': cls.other.partner_id.id,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

        cls.noseller_login = 'kx_survey_noseller'
        cls.env['res.users'].create({
            'name': 'Survey Portal Not Seller',
            'login': cls.noseller_login,
            'password': cls.noseller_login,
            'group_ids': [(6, 0, [cls.env.ref('base.group_portal').id])],
        })

    def setUp(self):
        super().setUp()
        self.env['logistics.seller.survey'].search([
            ('seller_id', 'in', [self.seller.id, self.other.id]),
        ]).unlink()

    def _submit(self, login, extra=None):
        self.authenticate(login, login)
        page = self.url_open('/my/survey')
        token = _csrf(page.text)
        self.assertTrue(token)
        data = {
            'csrf_token': token,
            'monthly_order_slab': '101_200',
            'has_website': 'yes',
            'website_url': 'survey-seller.example.com',
            'store_url': 'store.example.com',
            'instagram_personal': '@surveyseller',
            'instagram_store': 'instagram.com/surveystore',
            'operations_issues': 'Pickup delays in the evening.',
        }
        if extra:
            data.update(extra)
        return self.url_open('/my/survey', data=data)

    def test_seller_can_open_and_submit_survey(self):
        self.authenticate(self.portal_login, self.portal_login)
        home = self.url_open('/my')
        self.assertEqual(home.status_code, 200)
        self.assertIn('/my/survey', home.text)
        self.assertIn('Survey', home.text)
        self.assertIn('id="kx_survey_poster"', home.text)
        self.assertIn('/keralariders_logistics/static/src/img/survey_poster.jpg', home.text)

        page = self.url_open('/my/survey')
        self.assertEqual(page.status_code, 200)
        self.assertIn('action="/my/survey"', page.text)
        self.assertIn('Monthly order volume', page.text)

        saved = self._submit(self.portal_login)
        self.assertEqual(saved.status_code, 200)
        self.assertIn('Survey saved', saved.text)
        self.assertIn('https://survey-seller.example.com', saved.text)
        self.env.invalidate_all()
        survey = self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.seller.id),
        ])
        self.assertEqual(len(survey), 1)
        self.assertEqual(survey.monthly_order_slab, '101_200')
        self.assertEqual(survey.has_website, 'yes')
        self.assertEqual(survey.website_url, 'https://survey-seller.example.com')
        self.assertEqual(survey.instagram_personal, 'https://instagram.com/surveyseller')
        self.assertEqual(survey.operations_issues, 'Pickup delays in the evening.')
        self.assertTrue(survey.submitted_on)

    def test_home_reminder_disappears_after_first_submit(self):
        self.authenticate(self.portal_login, self.portal_login)
        home = self.url_open('/my')
        self.assertIn('id="kx_survey_poster"', home.text)
        self._submit(self.portal_login)
        home = self.url_open('/my')
        self.assertEqual(home.status_code, 200)
        self.assertNotIn('id="kx_survey_poster"', home.text)
        self.assertIn('/my/survey', home.text)
        self.assertIn('Survey', home.text)

    def test_instagram_required_on_portal_submit(self):
        failed = self._submit(self.portal_login, extra={
            'instagram_personal': '',
            'instagram_store': '',
        })
        self.assertEqual(failed.status_code, 200)
        self.assertIn('Personal Instagram is required', failed.text)
        self.env.invalidate_all()
        self.assertFalse(self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.seller.id),
        ]))

    def test_website_url_required_when_they_say_yes(self):
        failed = self._submit(self.portal_login, extra={
            'has_website': 'yes',
            'website_url': '',
        })
        self.assertEqual(failed.status_code, 200)
        self.assertIn('Website URL is required', failed.text)
        self.env.invalidate_all()
        self.assertFalse(self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.seller.id),
        ]))

    def test_another_seller_cannot_read_or_overwrite_response(self):
        self._submit(self.portal_login)
        self.env.invalidate_all()
        survey = self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.seller.id),
        ])
        self.assertTrue(survey)

        with self.assertRaises(AccessError):
            survey.with_user(self.other_user).read(['website_url'])
        with self.assertRaises(AccessError):
            survey.with_user(self.other_user).write({
                'operations_issues': 'Hijacked',
            })

        self.authenticate(self.other_login, self.other_login)
        page = self.url_open('/my/survey')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('survey-seller.example.com', page.text)
        self.assertNotIn('Pickup delays in the evening.', page.text)

        token = _csrf(page.text)
        self.url_open('/my/survey', data={
            'csrf_token': token,
            'seller_id': str(self.seller.id),
            'id': str(survey.id),
            'monthly_order_slab': '1_50',
            'has_website': 'no',
            'instagram_personal': '@otherseller',
            'instagram_store': '@otherstore',
            'operations_issues': 'Other seller notes',
        })
        self.env.invalidate_all()
        survey.invalidate_recordset()
        self.assertEqual(survey.website_url, 'https://survey-seller.example.com')
        self.assertEqual(survey.operations_issues, 'Pickup delays in the evening.')
        other_survey = self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.other.id),
        ])
        self.assertEqual(len(other_survey), 1)
        self.assertEqual(other_survey.operations_issues, 'Other seller notes')

    def test_non_seller_portal_user_cannot_open_survey(self):
        self.authenticate(self.noseller_login, self.noseller_login)
        home = self.url_open('/my')
        self.assertNotIn('id="kx_survey_poster"', home.text)
        self.assertNotIn('Monthly orders, website, store, and operations issues', home.text)
        denied = self.url_open('/my/survey')
        self.assertNotIn('action="/my/survey"', denied.text)
        self.assertNotIn('Save Survey', denied.text)
        token = _csrf(home.text) or _csrf(denied.text)
        if token:
            posted = self.url_open('/my/survey', data={
                'csrf_token': token,
                'monthly_order_slab': '1_50',
                'has_website': 'no',
            })
            self.assertNotIn('Survey saved', posted.text)
        self.env.invalidate_all()
        self.assertFalse(self.env['logistics.seller.survey'].search([
            ('seller_id', '=', self.seller.id),
        ]))
