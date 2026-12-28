{
    'name': 'Kerala Riders Logistics',
    'version': '1.6.132',
    'category': 'Operations/Logistics',
    'summary': 'Last-mile delivery management platform for Kerala Riders',
    'description': """
Kerala Riders Logistics Management
====================================
A web-based logistics management platform for Kerala Riders to manage
last-mile delivery operations for vendors across Kerala.

Features:
- Seller/Vendor management with wallet system and bank details
- Bulk shipment upload via Excel
- Delivery executive management
- Hub custody and district hub network (14 Kerala hubs)
- COD cash path: DE → Hub → Company → Seller, and India Post COD credited to
  the seller automatically on delivery
- Real-time shipment tracking with public tracking URL
- Seller / DE / Hub Manager portals
- Same-district skip-hub local delivery
- Comprehensive reporting
- India Post fulfilment: live Speed Post and Business Parcel tariffs, bulk
  booking, address labels and tracking sync, selectable per seller
- Seller REST API for e-commerce platforms, with hashed keys and portal docs
    """,
    'author': 'Odoocrafts',
    'website': 'https://keralariders.com',
    'depends': ['base', 'mail', 'contacts', 'portal'],
    'data': [
        'security/groups.xml',
        'security/security.xml',
        'security/ir.model.access.csv',
        'data/districts.xml',
        'data/logistics.pincode.csv',
        'data/hubs.xml',
        'data/hub_pincode_assign.xml',
        'data/sequence.xml',
        'data/delivery_charges.xml',
        'data/company_cod_account.xml',
        # Before the views: shipment_views.xml and portal_templates.xml both
        # reference action_report_shipment, which is defined here. With this
        # file loaded last the module could not be installed from scratch.
        'report/shipment_layout.xml',
        'report/shipment_label_100x150.xml',
        'views/seller_views.xml',
        'views/seller_survey_views.xml',
        'views/wallet_views.xml',
        'views/wallet_recharge_views.xml',
        'views/delivery_executive_views.xml',
        'views/shipment_views.xml',
        'views/delivery_package_views.xml',
        'views/delivery_charges_views.xml',
        'views/order_views.xml',
        "views/account_views.xml",
        "wizard/cod_payment_views.xml",
        "wizard/create_hub_manager_wizard_views.xml",
        "wizard/create_staff_user_wizard_views.xml",
        "wizard/awb_print_wizard_views.xml",
        "wizard/seller_api_key_wizard_views.xml",
        "views/hub_views.xml",
        'views/res_config_settings_views.xml',
        'views/tracking_template.xml',
        'views/portal_order_templates.xml',
        'views/portal_templates.xml',
        'views/portal_api_templates.xml',
        'views/wizard_assign_delivery_executive.xml',
        'views/portal_delivery_templates.xml',
        'views/portal_hub_templates.xml',
        'views/brand_overrides.xml',
        'views/indiapost_views.xml',
        'views/indiapost_scan_import_views.xml',
        'views/seller_api_views.xml',
        'views/staff_access_views.xml',
        'data/staff_access_pack_data.xml',
        # Loaded last: the crons reference model_* ids and the office seed
        # calls a method on logistics.indiapost.office.
        'data/indiapost_data.xml',
    ],
    'assets': {
        'web.assets_frontend': [
            'keralariders_logistics/static/src/css/portal.css',
            'keralariders_logistics/static/src/js/portal_submit_once.js',
            'keralariders_logistics/static/src/js/portal_print_ready.js',
            'keralariders_logistics/static/src/js/portal_order_print.js',
            'keralariders_logistics/static/src/js/portal_whatsapp_order.js',
            'keralariders_logistics/static/src/js/portal_survey.js',
        ],
        'web.assets_backend': [
            'keralariders_logistics/static/src/js/backend_book_once.js',
        ],
    },
    'post_init_hook': '_post_init_assign_hub_pincodes',
    'images': ['static/description/icon.png'],
    'installable': True,
    'application': True,
    'license': 'LGPL-3',
}
