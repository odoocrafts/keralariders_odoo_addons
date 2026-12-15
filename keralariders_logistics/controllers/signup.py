from odoo import http
from odoo.http import request
from odoo.exceptions import UserError
import re
import time
import werkzeug

# 10-digit Indian mobile, optional +91 / 91 / 0 prefix, after spaces and dashes
# are removed.
_INDIAN_MOBILE_RE = re.compile(r'^(\+91|91|0)?[6-9]\d{9}$')
# Serviceable Kerala pincodes are six digits and do not start with 0.
_PINCODE_RE = re.compile(r'^[1-9]\d{5}$')
_SIGNUP_MIN_SECONDS = 6
_SIGNUP_STARTED_KEY = 'seller_signup_started'


class SellerSignup(http.Controller):

    @http.route('/seller/signup', type='http', auth="public", website=True, sitemap=False)
    def seller_signup_form(self, **kw):
        if not request.env.user._is_public():
            return request.redirect('/my/home')

        request.session[_SIGNUP_STARTED_KEY] = time.time()
        values = {
            'error': request.session.pop('error', None),
            'success': request.session.pop('success', None),
        }
        return request.render("keralariders_logistics.seller_signup_page", values)

    @http.route('/seller/signup/success', type='http', auth="public", website=True, sitemap=False)
    def seller_signup_success(self, **kw):
        return request.render("keralariders_logistics.seller_signup_success_page")

    @http.route('/seller/signup/submit', type='http', auth="public", website=True, methods=['POST'], csrf=True)
    def seller_signup_submit(self, **post):
        try:
            # A filled honeypot is a bot. Pretend the signup worked and
            # write nothing, so the script cannot tell the field is a trap.
            if (post.get('company_url') or '').strip():
                request.session.pop(_SIGNUP_STARTED_KEY, None)
                return request.redirect('/seller/signup/success')

            started = request.session.get(_SIGNUP_STARTED_KEY)
            try:
                started = float(started)
            except (TypeError, ValueError):
                started = None
            if started is None or (time.time() - started) < _SIGNUP_MIN_SECONDS:
                raise UserError("Please wait a moment and submit the form again.")

            name = post.get('name')
            email = post.get('email')
            phone = post.get('phone')
            password = post.get('password')
            confirm_password = post.get('confirm_password')
            agreement = post.get('agreement')
            street = post.get('street')
            street2 = post.get('street2')
            city = post.get('city')
            zip_code = (post.get('zip') or '').strip()
            tax_id = post.get('tax_id')
            bank_account_name = post.get('bank_account_name')
            bank_account_number = post.get('bank_account_number')
            bank_ifsc = post.get('bank_ifsc')
            bank_name = post.get('bank_name')
            bank_branch = post.get('bank_branch')
            avatar_base64 = post.get('avatar_base64')

            if not all([name, email, phone, password, confirm_password, street, city, zip_code]):
                raise UserError("All required fields must be filled.")

            if password != confirm_password:
                raise UserError("Passwords do not match.")

            if not agreement:
                raise UserError("You must agree to the Seller Terms & Conditions.")

            phone_digits = re.sub(r'[\s-]', '', phone)
            if not _INDIAN_MOBILE_RE.match(phone_digits):
                raise UserError("Enter a valid 10-digit Indian mobile number.")

            if not _PINCODE_RE.match(zip_code):
                raise UserError("Enter a 6-digit pincode.")

            # Check if user already exists
            existing_user = request.env['res.users'].sudo().search([('login', '=', email)], limit=1)
            if existing_user:
                raise UserError("Another user is already registered using this email address.")

            # Process avatar if provided
            image_1920 = False
            if avatar_base64:
                try:
                    # avatar_base64 format: "data:image/jpeg;base64,/9j/4AAQSkZJR..."
                    header, data = avatar_base64.split(',', 1)
                    image_1920 = data
                except Exception:
                    pass

            pincode_info = request.env['logistics.district'].sudo().get_district_from_pincode(zip_code)
            district = pincode_info.get('district_id') if pincode_info else False
            if not district:
                raise UserError("This pincode is not in our service area.")
            district_id = district.id
            state_id = district.state_id.id

            # Create user
            portal_group = request.env.ref('base.group_portal')
            user_vals = {
                'name': name,
                'login': email,
                'password': password,
                'group_ids': [(4, portal_group.id)]
            }
            if image_1920:
                user_vals['image_1920'] = image_1920

            user = request.env['res.users'].sudo().create(user_vals)

            # Create seller linked to the user's partner
            seller_vals = {
                'name': name,
                'email': email,
                'phone': phone_digits,
                'street': street,
                'street2': street2,
                'city': city,
                'zip': zip_code,
                'tax_id': tax_id,
                'bank_account_name': bank_account_name,
                'bank_account_number': bank_account_number,
                'bank_ifsc': bank_ifsc,
                'bank_name': bank_name,
                'bank_branch': bank_branch,
                'district_id': district_id,
                'state_id': state_id,
                'partner_id': user.partner_id.id
            }
            if image_1920:
                seller_vals['image_1920'] = image_1920

            request.env['logistics.seller'].sudo().create(seller_vals)

            request.session.pop(_SIGNUP_STARTED_KEY, None)
            return request.redirect('/seller/signup/success')

        except Exception as exc:
            # A caught error would otherwise commit a half-created user.
            request.env.cr.rollback()
            message = exc.args[0] if isinstance(exc, UserError) and exc.args else str(exc)
            request.session['error'] = message
            return request.redirect('/seller/signup')
