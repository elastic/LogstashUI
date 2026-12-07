#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Tests for SNMP template filters."""

import pytest

from SNMP.templatetags.snmp_extras import vendor_logo


@pytest.mark.parametrize(
    ('vendor', 'product', 'expected'),
    [
        ('Cisco', None, 'images/cisco.png'),
        ('Arista Networks', '', 'images/arista.png'),
        ('Dell EMC', 'Isilon', 'images/dell.png'),
        ('Geist', None, 'images/vertiv.png'),
        ('Huawei', None, 'images/hauwei.png'),
        ('Any', 'Linux', 'images/linux.png'),
        ('Any', None, 'images/unknown.png'),
        (None, None, 'images/unknown.png'),
    ],
)
def test_vendor_logo(vendor, product, expected):
    assert vendor_logo(vendor, product) == expected
