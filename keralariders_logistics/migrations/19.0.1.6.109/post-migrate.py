"""Undo KeralaXpress money that a temporary delivery failure already posted.

A delivery failure is not the final return. COD taken back and the delivery
charge refunded while the parcel is still Delivery Failed are reversed here,
so the hub's Return to seller can post them once. Womyt's pending COD is
then brought to the agreed balance. India Post rows are not selected.
"""


def migrate(cr, version):
    if not version:
        return
    from odoo import api, SUPERUSER_ID
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['logistics.shipment']._kx_correct_premature_delivery_failed_money()
