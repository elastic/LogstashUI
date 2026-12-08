#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Template filters for SNMP display names and vendor logos."""

from django import template

from Common.formatters import format_display_name as _format_display_name

register = template.Library()

# Keep in sync with getVendorLogoFilename() in static/js/snmp_devices_modal.js.
_VENDOR_LOGOS = {
    'cisco': 'cisco.png',
    'dell': 'dell.png',
    'dell emc': 'dell.png',
    'brocade': 'brocade.png',
    'hpe': 'hpe.png',
    'hpe nimble': 'hpe.png',
    'epson': 'epson.png',
    'ubiquiti': 'ubiquiti.png',
    'hp': 'hp.png',
    'mellanox': 'mellanox.png',
    'palo alto': 'paloalto.png',
    'apc': 'apc.png',
    'd-link': 'dlink.png',
    'eaton': 'eaton.png',
    'versa networks': 'versa.png',
    'arista': 'arista.png',
    'arista networks': 'arista.png',
    'aruba': 'aruba.png',
    'juniper networks': 'hpe.png',
    'vertiv': 'vertiv.png',
    'geist': 'vertiv.png',
    'emerson': 'vertiv.png',
    'netapp': 'netapp.png',
    'eastpower': 'east.png',
    'ingrasys': 'ingrasys.png',
    'huawei': 'hauwei.png',
    'phoenixtec': 'phoenixtec.png',
}


@register.filter(name='display_name')
def display_name(value):
    """Turn a slug such as ``dell_x1026`` into a label such as ``Dell X1026``."""
    return _format_display_name(value)


@register.filter(name='vendor_logo')
def vendor_logo(vendor, product=None):
    """Return the static path of the logo for a vendor/product pair.

    Args:
        vendor: Vendor name, matched case-insensitively.
        product: Optional product name; ``Linux`` overrides the vendor.

    Returns:
        A path under ``images/`` suitable for the ``{% static %}`` tag,
        falling back to ``images/unknown.png``.

    Example:
        ``{% static template.vendor|vendor_logo:template.product %}``

        >>> vendor_logo('Arista Networks')
        'images/arista.png'
        >>> vendor_logo('Any', 'Linux')
        'images/linux.png'
    """
    if (product or '').strip().lower() == 'linux':
        return 'images/linux.png'
    return 'images/' + _VENDOR_LOGOS.get((vendor or '').strip().lower(), 'unknown.png')
