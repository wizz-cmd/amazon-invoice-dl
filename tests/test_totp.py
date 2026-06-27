"""Tests for the TOTP/2FA code generation helper.

These are deterministic and run without a browser: they compare ``_totp_code``
against a reference ``pyotp`` computation for the same 30-second time step.
"""

import pyotp

from amazon_invoice_dl.cli import _totp_code

# A well-known base32 test seed.
BASE32_SEED = "JBSWY3DPEHPK3PXP"


def test_empty_secret_returns_none():
    assert _totp_code("") is None
    assert _totp_code(None) is None


def test_base32_seed_matches_pyotp():
    expected = pyotp.TOTP(BASE32_SEED).now()
    assert _totp_code(BASE32_SEED) == expected


def test_seed_whitespace_is_stripped():
    expected = pyotp.TOTP(BASE32_SEED).now()
    assert _totp_code(f"  {BASE32_SEED}  ") == expected


def test_otpauth_uri_matches_pyotp():
    uri = f"otpauth://totp/Amazon:user@example.com?secret={BASE32_SEED}&issuer=Amazon"
    expected = pyotp.TOTP(BASE32_SEED).now()
    assert _totp_code(uri) == expected
