"""Set Womyt's pending COD to -46350.

Cancels the credit that forced the balance up to +46350, then posts one
settlement for the gap. Withdrawals, cancelled returns, the recharge wallet,
and India Post rows are left alone.
"""


def migrate(cr, version):
    if not version:
        return
    from odoo import api, SUPERUSER_ID
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['logistics.account.transfer']._kx_post_womyt_cod_balance_target()
