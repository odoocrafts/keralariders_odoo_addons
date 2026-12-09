"""Set Womyt's pending COD to -48348.

Resizes the existing balance settlement. Withdrawals, shipment returns, the
recharge wallet, and India Post rows are left alone.
"""


def migrate(cr, version):
    if not version:
        return
    from odoo import api, SUPERUSER_ID
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['logistics.account.transfer']._kx_post_womyt_cod_balance_target()
