"""Run the India Post pickup booking cron every 5 minutes instead of 2.

The cron record lives in a noupdate block, so upgrading the module does not
rewrite its interval. Runs were hitting the 120 s cron limit on the small
production server; each run is now also capped at about 60 s of work.
"""


def migrate(cr, version):
    if not version:
        return
    cr.execute("""
        UPDATE ir_cron
           SET interval_number = 5,
               interval_type = 'minutes'
         WHERE id IN (
            SELECT res_id FROM ir_model_data
             WHERE module = 'keralariders_logistics'
               AND name = 'cron_indiapost_autobook'
               AND model = 'ir.cron'
         )
    """)
