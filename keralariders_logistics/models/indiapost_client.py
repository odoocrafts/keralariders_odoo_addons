"""Transport layer for the India Post (Department of Posts) bulk customer API.

Everything that talks HTTP goes through :meth:`IndiapostClient.call`, which owns
timeouts, retries, credential redaction, logging and the translation of API
errors into Odoo user-facing errors. No other model should import ``requests``.
"""

from odoo import api, fields, models, modules, _
from odoo.exceptions import UserError

import json
import logging
import threading
import time

import requests

from . import indiapost_common as ipc

_logger = logging.getLogger(__name__)

# Per-worker memo so a cache write that loses a race does not force every
# following page on that worker to probe India Post again.
_AVAILABILITY_MEMO = {}

# Hosts from the Department of Posts integration documents. Paths are the same
# in both environments; only the host changes. Sandbox stays the install
# default so a fresh copy cannot accidentally hit production.
SANDBOX_BASE_URL = 'https://test.cept.gov.in/beextcustomer'
PRODUCTION_BASE_URL = 'https://app.indiapost.gov.in/beextcustomer'
DEFAULT_BASE_URL = SANDBOX_BASE_URL
BASE_URL_BY_ENVIRONMENT = {
    'sandbox': SANDBOX_BASE_URL,
    'production': PRODUCTION_BASE_URL,
}
KNOWN_BASE_URLS = frozenset(BASE_URL_BY_ENVIRONMENT.values())
LOGIN_PATH = '/v1/access/login'


def resolve_indiapost_base_url(environment, stored=''):
    """The host that belongs to ``environment``, unless a custom URL is set.

    Switching Environment in Settings must not keep pointing at the other
    environment's host. A URL that is empty or is one of the two documented
    India Post hosts is replaced with the host for the selected environment.
    Anything else (a proxy, a pinned revision) is left alone.
    """
    env_url = BASE_URL_BY_ENVIRONMENT.get(environment) or SANDBOX_BASE_URL
    current = str(stored or '').strip().rstrip('/')
    if not current or current in KNOWN_BASE_URLS:
        return env_url
    return current

# Tokens are Keycloak JWTs valid for 900 seconds. Renew with a minute to spare
# so a long booking batch cannot expire mid-flight.
TOKEN_REFRESH_MARGIN_S = 60
TOKEN_FALLBACK_TTL_S = 900

CONNECT_TIMEOUT_S = 8
DEFAULT_READ_TIMEOUT_S = 25
MAX_READ_TIMEOUT_S = 30

MAX_ATTEMPTS = 2
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRY_BACKOFF_S = (0.5, 1.5)

CONFIG_PREFIX = 'keralariders_logistics.'

# Public website outage and booking-API outage are separate events. The
# seller gate treats either one as India Post being unavailable.
PUBLIC_SITE_URL = 'https://www.indiapost.gov.in/'
AVAILABILITY_TTL_S = 60
AVAILABILITY_PROBE_TIMEOUT = (5, 8)
API_DOWN_STATUSES = frozenset({0, 502, 503, 504})
AVAILABILITY_PARAM_DOWN = CONFIG_PREFIX + 'indiapost_availability_down'
AVAILABILITY_PARAM_REASON = CONFIG_PREFIX + 'indiapost_availability_reason'
AVAILABILITY_PARAM_CHECKED = CONFIG_PREFIX + 'indiapost_availability_checked_at'
AVAILABILITY_PARAM_PUBLIC = CONFIG_PREFIX + 'indiapost_availability_public_down'
AVAILABILITY_PARAM_API = CONFIG_PREFIX + 'indiapost_availability_api_down'
IP_OUTAGE_MESSAGE = (
    'India Post’s booking system is unavailable right now. Your order is still '
    'a draft and your wallet has not been charged. You can save drafts, and '
    'confirm pickup once India Post is back.'
)
IP_OUTAGE_BOOK_MESSAGE = (
    'India Post’s booking system is unavailable right now. Booking will resume '
    'once India Post is back. Your wallet has not been charged again.'
)

# Settings and their defaults. Read through _ip_settings so every consumer sees
# the same normalised dictionary.
SETTING_DEFAULTS = {
    'indiapost_enabled': False,
    'indiapost_environment': 'sandbox',
    'indiapost_base_url': DEFAULT_BASE_URL,
    'indiapost_username': '',
    'indiapost_password': '',
    'indiapost_customer_id': '',
    'indiapost_sp_contract_id': '',
    'indiapost_bp_contract_id': '',
    'indiapost_sender_name': '',
    'indiapost_sender_company': '',
    'indiapost_sender_address': '',
    'indiapost_sender_city': '',
    'indiapost_sender_state': '',
    'indiapost_sender_pincode': '',
    'indiapost_sender_mobile': '',
    'indiapost_sender_email': '',
    'indiapost_sender_gstin': '',
    'indiapost_booking_office_name': '',
    'indiapost_booking_office_pin': '',
    'indiapost_label_size': 'A6',
    'indiapost_transmission_mode': 'S',
    'indiapost_tariff_cache_minutes': '30',
    'indiapost_office_cache_days': '30',
    'indiapost_request_timeout': str(DEFAULT_READ_TIMEOUT_S),
    'indiapost_pickup_lead_days': '1',
    'indiapost_default_pod': False,
    'indiapost_webhooks_enabled': True,
    'indiapost_quote_markup_percent': '0',
}


class IndiapostApiError(Exception):
    """An India Post call failed at the transport or envelope level.

    ``field_errors`` carries the per-field list the label endpoint returns on
    HTTP 422 so callers can render something better than a blob of JSON.
    """

    def __init__(self, message, status=None, payload=None, field_errors=None,
                 endpoint=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload
        self.field_errors = field_errors or []
        self.endpoint = endpoint

    def user_message(self):
        parts = [self.message]
        for entry in self.field_errors:
            if isinstance(entry, dict):
                parts.append('  • %s: %s' % (
                    entry.get('field') or _('field'),
                    entry.get('message') or entry.get('value') or '',
                ))
            else:
                parts.append('  • %s' % entry)
        if self.status:
            parts.append(_('(India Post returned HTTP %s)') % self.status)
        return '\n'.join(parts)


class _TokenCache:
    """Per-process access token cache.

    Deliberately not stored in ir.config_parameter: a bearer token is a
    credential and that table is readable by more users than it should be. With
    900 second tokens each Odoo worker logs in a handful of times an hour,
    which is well inside any sane rate limit.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            token, expires_at = entry
            if time.time() >= expires_at - TOKEN_REFRESH_MARGIN_S:
                return None
            return token

    def set(self, key, token, expires_in):
        try:
            ttl = int(expires_in or 0)
        except (TypeError, ValueError):
            ttl = 0
        ttl = ttl if ttl > 0 else TOKEN_FALLBACK_TTL_S
        with self._lock:
            self._entries[key] = (token, time.time() + ttl)

    def clear(self, key=None):
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)


_TOKENS = _TokenCache()


class IndiapostClient(models.AbstractModel):
    _name = 'logistics.indiapost.client'
    _description = 'India Post API Client'

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @api.model
    def _ip_settings(self):
        """All India Post settings as a plain dict, with defaults applied."""
        params = self.env['ir.config_parameter'].sudo()
        settings = {}
        for key, default in SETTING_DEFAULTS.items():
            value = params.get_param(CONFIG_PREFIX + key)
            if value in (None, False, ''):
                value = default
            settings[key] = value
        # Booleans arrive as the strings config parameters store.
        for key in ('indiapost_enabled', 'indiapost_default_pod',
                    'indiapost_webhooks_enabled'):
            settings[key] = str(settings[key]).strip().lower() in (
                '1', 'true', 't', 'yes',
            )
        settings['indiapost_base_url'] = resolve_indiapost_base_url(
            settings['indiapost_environment'],
            settings['indiapost_base_url'],
        )
        for key, fallback in (
            ('indiapost_tariff_cache_minutes', 30),
            ('indiapost_office_cache_days', 30),
            ('indiapost_request_timeout', DEFAULT_READ_TIMEOUT_S),
            ('indiapost_pickup_lead_days', 1),
        ):
            try:
                settings[key] = max(int(float(settings[key])), 0)
            except (TypeError, ValueError):
                settings[key] = fallback
        # A 60s read with retries used to hold an HTTP worker past
        # limit_time_real. Cap so one India Post call cannot freeze a worker
        # for the full 120s kill window.
        settings['indiapost_request_timeout'] = min(
            max(settings['indiapost_request_timeout'] or DEFAULT_READ_TIMEOUT_S, 1),
            MAX_READ_TIMEOUT_S,
        )
        try:
            settings['indiapost_quote_markup_percent'] = max(
                float(settings['indiapost_quote_markup_percent']), 0.0)
        except (TypeError, ValueError):
            settings['indiapost_quote_markup_percent'] = 0.0
        return settings

    @api.model
    def _ip_is_configured(self):
        """True when there are enough credentials to attempt a call."""
        settings = self._ip_settings()
        return bool(
            settings['indiapost_enabled']
            and settings['indiapost_username']
            and settings['indiapost_password']
        )

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------
    @api.model
    def _ip_outage_message(self):
        return _(IP_OUTAGE_MESSAGE)

    @api.model
    def _ip_outage_book_message(self):
        return _(IP_OUTAGE_BOOK_MESSAGE)

    @api.model
    def _ip_availability_probes_enabled(self):
        """Live probes stay off in tests so pickup does not depend on India Post.

        Tests that need an outage mock :meth:`_ip_service_status`.
        """
        return not modules.module.current_test

    @api.model
    def _ip_truthy_param(self, value):
        return str(value or '').strip().lower() in ('1', 'true', 't', 'yes')

    @api.model
    def _ip_read_availability_cache(self, allow_stale=False):
        params = self.env['ir.config_parameter'].sudo()
        try:
            checked_at = float(params.get_param(AVAILABILITY_PARAM_CHECKED) or 0)
        except (TypeError, ValueError):
            checked_at = 0.0
        if not checked_at:
            return None
        if not allow_stale and (time.time() - checked_at) > AVAILABILITY_TTL_S:
            return None
        public_down = self._ip_truthy_param(params.get_param(AVAILABILITY_PARAM_PUBLIC))
        api_down = self._ip_truthy_param(params.get_param(AVAILABILITY_PARAM_API))
        down = self._ip_truthy_param(params.get_param(AVAILABILITY_PARAM_DOWN))
        if not down:
            down = public_down or api_down
        return {
            'down': down,
            'reason': params.get_param(AVAILABILITY_PARAM_REASON) or '',
            'checked_at': checked_at,
            'public_down': public_down,
            'api_down': api_down,
        }

    @api.model
    def _ip_memo_availability(self, status):
        _AVAILABILITY_MEMO[self.env.cr.dbname] = {
            'until': time.time() + AVAILABILITY_TTL_S,
            'status': dict(status),
        }

    @api.model
    def _ip_cached_availability(self):
        memo = _AVAILABILITY_MEMO.get(self.env.cr.dbname)
        if memo and time.time() < memo['until']:
            return dict(memo['status'])
        return None

    @api.model
    def _ip_write_availability(self, public_down, api_down, reason, checked_at):
        down = bool(public_down or api_down)
        result = {
            'down': down,
            'reason': reason or '',
            'checked_at': float(checked_at or 0),
            'public_down': bool(public_down),
            'api_down': bool(api_down),
        }
        try:
            # A lost race must not abort the seller page that triggered the probe.
            with self.env.cr.savepoint():
                params = self.env['ir.config_parameter'].sudo()
                params.set_param(AVAILABILITY_PARAM_DOWN, '1' if down else '0')
                params.set_param(AVAILABILITY_PARAM_PUBLIC, '1' if public_down else '0')
                params.set_param(AVAILABILITY_PARAM_API, '1' if api_down else '0')
                params.set_param(AVAILABILITY_PARAM_REASON, reason or '')
                params.set_param(
                    AVAILABILITY_PARAM_CHECKED, '%.3f' % float(checked_at or 0),
                )
        except Exception as exc:
            if not ipc.ip_db_concurrency_failure(exc):
                raise
            _logger.info(
                'India Post availability cache write skipped after a concurrent update.')
        self._ip_memo_availability(result)
        return result

    @api.model
    def _ip_probe_http(self, url, is_down_status):
        """Return ``(down, reason)``. Reasons never include credentials."""
        try:
            response = requests.get(
                url,
                timeout=AVAILABILITY_PROBE_TIMEOUT,
                allow_redirects=True,
                headers={'User-Agent': 'KeralaXpress-availability-probe'},
            )
        except requests.exceptions.RequestException:
            return True, 'unreachable'
        if is_down_status(response.status_code):
            return True, 'HTTP %s' % response.status_code
        return False, ''

    @api.model
    def _ip_probe_availability(self):
        """Probe the public site and the configured booking API host."""
        public_down, public_reason = self._ip_probe_http(
            PUBLIC_SITE_URL, lambda status: status >= 500,
        )
        settings = self._ip_settings()
        api_url = (settings.get('indiapost_base_url') or DEFAULT_BASE_URL).rstrip('/')
        api_down, api_reason = self._ip_probe_http(
            api_url, lambda status: status in (502, 503, 504),
        )
        reasons = []
        if public_down:
            reasons.append('public site %s' % public_reason)
        if api_down:
            reasons.append('booking API %s' % api_reason)
        reason = '; '.join(reasons)
        if public_down or api_down:
            _logger.warning('India Post marked unavailable: %s', reason)
        else:
            _logger.info('India Post availability probe succeeded.')
        return self._ip_write_availability(
            public_down, api_down, reason, time.time(),
        )

    @api.model
    def _ip_service_status(self):
        """Cached India Post availability. ``down`` is True during an outage."""
        if not self._ip_availability_probes_enabled():
            return {
                'down': False,
                'reason': '',
                'checked_at': 0.0,
                'public_down': False,
                'api_down': False,
            }
        memo = self._ip_cached_availability()
        if memo:
            return memo
        cached = self._ip_read_availability_cache()
        if cached:
            self._ip_memo_availability(cached)
            return cached
        return self._ip_probe_availability()

    @api.model
    def _ip_note_api_status(self, status):
        """Record a real India Post API result without clearing a site outage.

        Status 0 or 502–504 marks the booking API down. Any other HTTP answer,
        including 401 and 404, means the API host responded. A public-site
        outage stays down until the public probe succeeds.
        """
        if not self._ip_availability_probes_enabled():
            return
        try:
            status = int(status or 0)
        except (TypeError, ValueError):
            status = 0
        api_down = status in API_DOWN_STATUSES
        cached = self._ip_read_availability_cache(allow_stale=True) or {}
        public_down = bool(cached.get('public_down'))
        if api_down:
            reason = 'booking API HTTP %s' % status if status else 'booking API unreachable'
            if public_down and cached.get('reason'):
                reason = '%s; %s' % (cached.get('reason'), reason)
            self._ip_write_availability(public_down, True, reason, time.time())
            return
        # Host answered. Keep the previous probe time so a public-site outage
        # is rechecked on the normal cache schedule.
        checked_at = cached.get('checked_at') or 0.0
        reason = cached.get('reason') or ''
        if public_down:
            reason = reason or 'public site unavailable'
        else:
            reason = ''
        self._ip_write_availability(public_down, False, reason, checked_at)

    @api.model
    def _ip_require_available(self):
        status = self._ip_service_status()
        if status.get('down'):
            raise UserError(self._ip_outage_message())
        return status

    @api.model
    def _ip_require_booking_available(self):
        status = self._ip_service_status()
        if status.get('down'):
            raise UserError(self._ip_outage_book_message())
        return status

    @api.model
    def _ip_seller_outage_banner(self):
        """Banner text for the logged-in India Post seller, or False."""
        if self.env.user._is_public():
            return False
        seller = self.env['logistics.seller'].sudo().search([
            ('partner_id', '=', self.env.user.partner_id.id),
        ], limit=1)
        if not seller or not seller._ip_uses_indiapost():
            return False
        status = self.sudo()._ip_service_status()
        if not status.get('down'):
            return False
        return self._ip_outage_message()

    @api.model
    def _ip_require_configured(self):
        settings = self._ip_settings()
        if not settings['indiapost_enabled']:
            raise UserError(_(
                'The India Post integration is switched off. Enable it under '
                'Settings > Logistics > India Post.'
            ))
        if not (settings['indiapost_username'] and settings['indiapost_password']):
            raise UserError(_(
                'India Post credentials are missing. Set the bulk customer '
                'username and password under Settings > Logistics > India Post.'
            ))
        return settings

    @api.model
    def _ip_contract_id(self, settings, article_type):
        """The contract id to book one product against.

        India Post contracts a bulk customer per service, so the Speed Post
        and Business Parcel contracts are two different numbers rather than
        two uses of one. Resolving it here, by product, is what keeps a
        Business Parcel from being booked against the Speed Post contract.

        A missing contract is refused by name: sent empty, India Post answers
        "Article at index 0 is missing bulk_customer_id or contract_id", which
        never says which of the two it wanted.
        """
        key = ipc.CONTRACT_SETTING_BY_ARTICLE_TYPE.get(article_type)
        if not key:
            raise UserError(_(
                '%s is not an India Post product. Articles can only be booked '
                'as Speed Post (SP) or Business Parcel (BP).'
            ) % (article_type or _('(none)')))
        product = ipc.ARTICLE_TYPE_LABELS.get(article_type, article_type)
        contract_id = str(settings.get(key) or '').strip()
        if not contract_id:
            raise UserError(_(
                'No India Post %(product)s contract id is configured, so a '
                '%(product)s article cannot be booked. Add the %(product)s '
                'contract under Settings > Logistics > India Post.'
            ) % {'product': product})
        if not ipc.CONTRACT_ID_RE.match(contract_id):
            raise UserError(_(
                'The India Post %(product)s contract id must be exactly 8 '
                'digits, but it is set to "%(value)s". Correct it under '
                'Settings > Logistics > India Post.'
            ) % {'product': product, 'value': contract_id})
        return contract_id

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    @api.model
    def _ip_token_key(self, settings):
        return (settings['indiapost_base_url'], settings['indiapost_username'])

    @api.model
    def _ip_login(self, settings):
        """Exchange the credentials for a bearer token and cache it."""
        response = self._ip_request(
            'POST', LOGIN_PATH,
            settings=settings,
            body={
                'username': settings['indiapost_username'],
                'password': settings['indiapost_password'],
            },
            token=None,
            operation='login',
        )
        data = (response.payload or {}).get('data') or {}
        token = data.get('access_token')
        if not token:
            raise IndiapostApiError(
                _('India Post rejected the configured credentials.'),
                status=response.status,
                payload=response.payload,
                endpoint=LOGIN_PATH,
            )
        _TOKENS.set(self._ip_token_key(settings), token, data.get('expires_in'))
        # The response also carries a refresh_token valid for 1800 s, but no
        # refresh endpoint is specified anywhere we can verify, so we simply
        # log in again when the access token nears expiry.
        return token

    @api.model
    def _ip_token(self, settings, force_refresh=False):
        key = self._ip_token_key(settings)
        if force_refresh:
            _TOKENS.clear(key)
        else:
            token = _TOKENS.get(key)
            if token:
                return token
        return self._ip_login(settings)

    @api.model
    def _ip_forget_token(self):
        _TOKENS.clear()

    # ------------------------------------------------------------------
    # Request plumbing
    # ------------------------------------------------------------------
    @api.model
    def call(self, method, path, params=None, body=None, operation=None,
             shipment=None, order=None, expect_pdf=False, settings=None):
        """Make an authenticated API call.

        ``path`` is appended to the configured base URL. Note that the bulk
        booking endpoint is ``/process-articles/{id}`` with no ``/v1`` prefix,
        unlike everything else.
        """
        settings = settings or self._ip_require_configured()
        token = self._ip_token(settings)
        try:
            return self._ip_request(
                method, path, settings=settings, params=params, body=body,
                token=token, operation=operation, shipment=shipment,
                order=order, expect_pdf=expect_pdf,
            )
        except IndiapostApiError as error:
            if error.status != 401:
                raise
            # The token was rejected, most likely because it expired between
            # our margin check and the call landing. Get a fresh one once.
            _logger.info('India Post: token rejected, re-authenticating')
            token = self._ip_token(settings, force_refresh=True)
            return self._ip_request(
                method, path, settings=settings, params=params, body=body,
                token=token, operation=operation, shipment=shipment,
                order=order, expect_pdf=expect_pdf,
            )

    @api.model
    def _ip_request(self, method, path, settings, params=None, body=None,
                    token=None, operation=None, shipment=None, order=None,
                    expect_pdf=False):
        url = settings['indiapost_base_url'] + path
        headers = {'Accept': 'application/pdf, application/json' if expect_pdf
                   else 'application/json'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        if token:
            headers['Authorization'] = 'Bearer %s' % token

        timeout = (CONNECT_TIMEOUT_S, settings['indiapost_request_timeout']
                   or DEFAULT_READ_TIMEOUT_S)
        started = time.time()
        last_error = None
        response = None
        attempt = 0

        while attempt < MAX_ATTEMPTS:
            attempt += 1
            try:
                response = requests.request(
                    method, url, params=params,
                    data=json.dumps(body) if body is not None else None,
                    headers=headers, timeout=timeout,
                )
            except requests.exceptions.RequestException as exc:
                last_error = exc
                response = None
                if attempt < MAX_ATTEMPTS:
                    time.sleep(RETRY_BACKOFF_S[min(attempt - 1,
                                                   len(RETRY_BACKOFF_S) - 1)])
                    continue
                break
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                last_error = None
                time.sleep(RETRY_BACKOFF_S[min(attempt - 1,
                                               len(RETRY_BACKOFF_S) - 1)])
                continue
            break

        duration_ms = int((time.time() - started) * 1000)
        log_vals = {
            'endpoint': path,
            'method': method,
            'operation': operation or path,
            'environment': settings['indiapost_environment'],
            'duration_ms': duration_ms,
            'attempts': attempt,
            'request_body': body if body is not None else params,
            'shipment_id': shipment.id if shipment else False,
            'order_id': order.id if order else False,
        }
        Log = self.env['logistics.indiapost.log']

        if response is None:
            message = _(
                'Could not reach India Post at %(url)s after %(attempts)s '
                'attempts. The server may not be whitelisted, or the API may '
                'be down.'
            ) % {'url': settings['indiapost_base_url'], 'attempts': attempt}
            Log.log_call(dict(
                log_vals, success=False, http_status=0,
                error_message='%s: %r' % (message, last_error),
            ))
            self._ip_note_api_status(0)
            raise IndiapostApiError(message, status=0, endpoint=path)

        content = response.content or b''
        content_type = (response.headers.get('Content-Type') or '').lower()
        is_pdf = content[:4] == b'%PDF' or 'application/pdf' in content_type
        payload = None
        if not is_pdf:
            try:
                payload = response.json() if content else None
            except ValueError:
                payload = None

        parsed = _IndiapostResponse(
            status=response.status_code,
            payload=payload,
            content=content,
            headers=dict(response.headers),
            is_pdf=is_pdf,
            attempts=attempt,
        )

        error = self._ip_extract_error(parsed, path)
        Log.log_call(dict(
            log_vals,
            http_status=parsed.status,
            success=not error,
            response_body=content if is_pdf else (payload if payload is not None
                                                  else content),
            error_message=error.message if error else '',
            correlation_id=(payload or {}).get('correlation_id')
            if isinstance(payload, dict) else '',
        ))
        self._ip_note_api_status(parsed.status)
        if error:
            raise error
        return parsed

    @api.model
    def _ip_extract_error(self, response, path):
        """Turn a failed response into an IndiapostApiError, or None if fine.

        Careful: per-article booking failures come back as HTTP 200 with
        ``success: true`` and populated ``error_articles``. Those are *not*
        errors at this layer; the booking model inspects them.
        """
        payload = response.payload
        if response.is_pdf:
            return None if response.status in (200, 201) else IndiapostApiError(
                _('India Post returned HTTP %s for the label request.')
                % response.status,
                status=response.status, endpoint=path,
            )

        if 200 <= response.status < 300:
            if isinstance(payload, dict) and payload.get('success') is False:
                return IndiapostApiError(
                    self._ip_error_text(payload),
                    status=response.status, payload=payload,
                    field_errors=self._ip_field_errors(payload), endpoint=path,
                )
            return None

        if response.status == 401:
            return IndiapostApiError(
                _('India Post rejected the access token.'),
                status=401, payload=payload, endpoint=path,
            )
        return IndiapostApiError(
            self._ip_error_text(payload) or (
                _('India Post returned HTTP %s.') % response.status),
            status=response.status, payload=payload,
            field_errors=self._ip_field_errors(payload), endpoint=path,
        )

    @staticmethod
    def _ip_error_text(payload):
        """Best human-readable sentence out of the several error shapes seen."""
        if not isinstance(payload, dict):
            return ''
        error = payload.get('error')
        if isinstance(error, dict):
            return str(error.get('message') or payload.get('message') or '')
        candidates = [error, payload.get('message'), payload.get('detail')]
        for candidate in candidates:
            if candidate and isinstance(candidate, str):
                return candidate
        return ''

    @staticmethod
    def _ip_field_errors(payload):
        """The label endpoint reports HTTP 422 as error.field_errors[]."""
        if not isinstance(payload, dict):
            return []
        error = payload.get('error')
        if isinstance(error, dict) and isinstance(error.get('field_errors'), list):
            return error['field_errors']
        if isinstance(payload.get('field_errors'), list):
            return payload['field_errors']
        return []

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    @api.model
    def action_ip_test_connection(self):
        """Settings button: log in and resolve one pincode."""
        settings = self._ip_require_configured()
        try:
            self._ip_token(settings, force_refresh=True)
            pincode = ipc.normalize_pincode(
                settings['indiapost_sender_pincode'] or '682001',
                _('Consignor pincode'),
            )
            offices = self.env['logistics.indiapost.office'].sudo()._ip_fetch_offices(
                pincode, settings=settings)
        except ipc.IndiapostDataError as exc:
            raise UserError(str(exc)) from exc
        except IndiapostApiError as exc:
            raise UserError(exc.user_message()) from exc

        bookable = [office for office in offices if ipc.office_is_bookable(office)]
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('India Post connection OK'),
                'message': _(
                    'Authenticated against %(env)s. Pincode %(pin)s resolved '
                    '%(total)s offices, %(bookable)s bookable.'
                ) % {
                    'env': settings['indiapost_environment'],
                    'pin': pincode,
                    'total': len(offices),
                    'bookable': len(bookable),
                },
                'type': 'success',
                'sticky': False,
            },
        }


class _IndiapostResponse:
    """Small value object so callers do not depend on ``requests``."""

    __slots__ = ('status', 'payload', 'content', 'headers', 'is_pdf', 'attempts')

    def __init__(self, status, payload, content, headers, is_pdf, attempts):
        self.status = status
        self.payload = payload
        self.content = content
        self.headers = headers
        self.is_pdf = is_pdf
        self.attempts = attempts

    @property
    def data(self):
        """The ``data`` member of the standard envelope, or the payload itself."""
        if isinstance(self.payload, dict) and 'data' in self.payload:
            return self.payload['data']
        return self.payload
