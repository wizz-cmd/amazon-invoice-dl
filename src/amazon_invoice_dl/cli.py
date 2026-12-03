#!/usr/bin/env python3
"""
Amazon.de Invoice Downloader
Downloads all invoices from an Amazon.de account as PDF files.

Usage:
    python3 amazon-invoice-dl.py --year=2025
    python3 amazon-invoice-dl.py --date-range=20240101-20241231
    python3 amazon-invoice-dl.py  # defaults to current year

Credentials via env vars or .env file:
    AMAZON_EMAIL=...
    AMAZON_PASSWORD=...

Or pass --email= --password= on command line.

Output: ./downloads/ (or --output-dir=<path>)
"""

import argparse
import os
import re
import sys
import time
import random
import warnings
from pathlib import Path
from datetime import date, datetime

import pyotp
from tqdm import tqdm

from amazon_invoice_dl.period import PeriodParseError, parse_period

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    print(
        "ERROR: playwright not installed. Run: pip install playwright && playwright install chromium"
    )
    sys.exit(1)


def human_delay(min_s=1.5, max_s=4.0):
    """Random delay to mimic human behavior."""
    time.sleep(random.uniform(min_s, max_s))


def _totp_code(secret):
    """Compute the current TOTP/OTP code from a secret.

    Accepts either a raw base32 seed or a full ``otpauth://`` provisioning URI.
    Returns the 6-digit code as a string, or ``None`` if no secret was given.
    """
    if not secret:
        return None
    secret = secret.strip()
    if secret.startswith("otpauth://"):
        sec = pyotp.parse_uri(secret).secret
    else:
        sec = secret
    return pyotp.TOTP(sec).now()


def load_env_file():
    """Load .env file if present."""
    for d in [Path.cwd()] + list(Path.cwd().parents)[:3]:
        env_file = d / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break


def parse_args():
    p = argparse.ArgumentParser(
        description="Amazon.de Invoice Downloader",
        epilog=(
            "Period examples:\n"
            "  --period 2024           full year\n"
            "  --period 2024-11        single month\n"
            "  --period 2024Q3         quarter\n"
            "  --period 2024H1         half year\n"
            "  --period 2023..2025     range of years\n"
            "  --period 2024-06..2024-12  month range\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--email", default=os.environ.get("AMAZON_EMAIL", ""))
    p.add_argument("--password", default=os.environ.get("AMAZON_PASSWORD", ""))
    p.add_argument(
        "--totp-secret",
        dest="totp_secret",
        default=os.environ.get("AMAZON_TOTP_SECRET", ""),
        help=(
            "TOTP seed (base32 or otpauth:// URI) for headless-autonomous 2FA. "
            "Can also be set via AMAZON_TOTP_SECRET."
        ),
    )
    p.add_argument(
        "--period",
        "-p",
        default=None,
        help="Time period to download (e.g. 2024, 2024-11, 2024Q3, 2023..2025)",
    )
    # Deprecated flags — kept for backwards compatibility
    p.add_argument("--year", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--date-range", dest="date_range", default=None, help=argparse.SUPPRESS
    )
    p.add_argument(
        "--start-year",
        dest="start_year",
        type=int,
        default=None,
        help=argparse.SUPPRESS,
    )
    p.add_argument("--output-dir", dest="output_dir", default="./downloads")
    p.add_argument(
        "--headless",
        action="store_true",
        default=False,
        help="Run headless (default: visible browser for 2FA)",
    )
    return p.parse_args()


def resolve_period(args):
    """Resolve period from args, handling deprecated flags.

    Returns a DateRange from the period module.
    """
    # New --period flag takes priority
    if args.period is not None:
        return parse_period(args.period)

    # Deprecated flags with warnings
    if args.start_year is not None:
        warnings.warn(
            "--start-year is deprecated, use --period instead "
            f"(e.g. --period {args.start_year}..{datetime.now().year})",
            DeprecationWarning,
            stacklevel=2,
        )
        return parse_period(f"{args.start_year}..{datetime.now().year}")

    if args.date_range is not None:
        warnings.warn(
            "--date-range is deprecated, use --period instead",
            DeprecationWarning,
            stacklevel=2,
        )
        # Parse YYYYMMDD-YYYYMMDD into year/month ranges
        parts = args.date_range.split("-")
        start_y, start_m = parts[0][:4], parts[0][4:6]
        end_y, end_m = parts[1][:4], parts[1][4:6]
        return parse_period(f"{start_y}-{start_m}..{end_y}-{end_m}")

    if args.year is not None:
        warnings.warn(
            f"--year is deprecated, use --period instead (e.g. --period {args.year})",
            DeprecationWarning,
            stacklevel=2,
        )
        return parse_period(str(args.year))

    # Default: current year
    return parse_period(None)


ORDER_HISTORY_URL = "https://www.amazon.de/gp/css/order-history?ref_=nav_orders_first"


def _log_failed_navigation(request):
    """Print failed main-frame navigations (host and path only, no query).

    The query of Amazon's sign-in redirects can carry account data, so it is
    cut off before printing.
    """
    try:
        if not request.is_navigation_request() or request.frame.parent_frame is not None:
            return  # sub-frame navigations (ads, tracking) are noise
        url = request.url.split("?", 1)[0]
        print(f"  [debug] navigation failed: {url[:120]} ({request.failure})")
    except Exception:
        pass


def login(page, email, password, totp_secret=""):
    """Log into Amazon.de.

    With ``totp_secret`` set, 2FA is solved autonomously by computing the OTP
    code from the seed (enables ``--headless`` operation). Without it, the
    function falls back to waiting for the user to complete the challenge in
    the visible browser window.
    """
    print("→ Navigating to Amazon.de login...")
    page.on("requestfailed", _log_failed_navigation)
    page.goto(ORDER_HISTORY_URL)
    human_delay(2, 4)

    # Check if already logged in
    if "order-history" in page.url and "ap/signin" not in page.url:
        print("✅ Already logged in")
        return True

    # Email
    email_field = page.locator('input[name="email"], input#ap_email')
    if email_field.is_visible():
        print("→ Entering email...")
        email_field.fill(email)
        human_delay(0.5, 1.5)
        cont_btn = page.locator('input#continue, input[type="submit"]').first
        cont_btn.click()
        human_delay(1.5, 3)

    # Passkey-first flow (/ax/claim/auth, since 2026): Amazon offers the passkey
    # first and hides the password behind a link. Switch to the password
    # challenge; the href parameter is stabler than the localized button text.
    pw_switch = page.locator('a[href*="selectedChallengeType=password"]')
    if pw_switch.count() > 0 and pw_switch.first.is_visible():
        print("→ Passkey page — switching to password...")
        pw_switch.first.click()
        human_delay(1.5, 3)

    # Password
    pw_field = page.locator('input[name="password"], input#ap_password')
    if pw_field.is_visible():
        print("→ Entering password...")
        pw_field.fill(password)
        human_delay(0.5, 1)
        sign_in = page.locator('input#signInSubmit, input[type="submit"]').first
        sign_in.click()
        human_delay(2, 4)

    # OTP / 2FA autofill — only when a TOTP seed was provided
    otp_field = page.locator('input[name="otpCode"], input#auth-mfa-otpcode')
    if totp_secret and otp_field.first.is_visible():
        code = _totp_code(totp_secret)
        if code:
            print("→ Entering 2FA code from TOTP seed...")
            human_delay(0.5, 1.5)
            otp_field.first.fill(code)

            # Tick "remember this device" to reduce future 2FA prompts
            remember = page.locator('input[name="rememberDevice"]')
            if remember.count() > 0 and remember.first.is_visible():
                try:
                    remember.first.check()
                except Exception:
                    pass

            human_delay(0.5, 1)
            otp_submit = page.locator(
                "input#auth-signin-button, "
                '#auth-mfa-form input[type="submit"], '
                'input[type="submit"]'
            )
            # no_wait_after: since 2026-12 the navigation after the MFA submit
            # never reaches "finished" for Playwright, and the click itself
            # timed out after 30 s although Amazon had accepted it. Whether the
            # login succeeded is decided by the nav-bar check below, not here.
            for i in range(otp_submit.count()):
                btn = otp_submit.nth(i)
                if btn.is_visible():
                    btn.click(no_wait_after=True)
                    break
            human_delay(2, 4)

    # 2FA / CAPTCHA check — wait for user
    recoveries = 0
    for _ in range(60):  # 5 min max
        try:
            url = page.url
            print(f"  [debug] URL: {url[:80]}")

            # Since 2026-12-03 the redirect after the MFA submit ends on a
            # Chrome network-error page although the code was accepted. The
            # session cookies are set by then, so loading the order history
            # again completes the login. At most twice, then give up.
            if url.startswith("chrome-error://") and recoveries < 2:
                recoveries += 1
                print("→ Error page after 2FA — reloading order history...")
                page.goto(ORDER_HISTORY_URL)
                human_delay(2, 4)
                continue

            # Primary check: look for Amazon nav bar elements that only appear when logged in
            nav = page.locator("#nav-link-accountList, #nav-orders, #nav-item-signout")
            if nav.first.is_visible(timeout=2000):
                print("✅ Login successful")
                return True
        except Exception:
            pass

        print("⏳ Waiting for 2FA / CAPTCHA — complete it in the browser...")
        time.sleep(5)

    print("❌ Login timed out after 5 minutes")
    _dump_login_page(page)
    return False


def _dump_login_page(page):
    """Save a screenshot and the HTML of the stuck login page for diagnosis.

    Only when ``AIDL_DEBUG_DIR`` is set. The HTML contains the account's
    e-mail address, so the files stay local and the caller deletes them
    after reading.
    """
    debug_dir = os.environ.get("AIDL_DEBUG_DIR")
    if not debug_dir:
        return
    try:
        out = Path(debug_dir)
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        page.screenshot(path=str(out / f"login-{stamp}.png"), full_page=True)
        (out / f"login-{stamp}.html").write_text(page.content(), encoding="utf-8")
        print(f"  [debug] login page saved to {out}")
    except Exception as exc:  # diagnosis must never mask the login failure
        print(f"  [debug] could not save login page: {exc}")


def get_order_years_filter(page, start_date, end_date):
    """Navigate to order history and set the date filter."""
    start_year = int(start_date[:4])
    end_year = int(end_date[:4])
    return list(range(start_year, end_year + 1))


def scrape_orders_for_year(page, year):
    """Scrape all order IDs and dates for a given year using pagination URL params."""
    orders = []
    start_index = 0
    page_num = 0

    print(f"\n📅 Fetching orders for {year}...")

    while True:
        page_num += 1
        url = f"https://www.amazon.de/your-orders/orders?timeFilter=year-{year}&startIndex={start_index}"
        print(f"  Page {page_num} (startIndex={start_index})...")
        try:
            page.goto(url, timeout=60000)
        except PWTimeout:
            print(f"  ⚠️  Timeout loading page {page_num}, retrying once...")
            try:
                page.goto(url, timeout=60000)
            except PWTimeout:
                print(f"  ❌ Retry failed, assuming no more pages.")
                break
        human_delay(2, 4)

        # Get the full page text and extract all order IDs via regex
        try:
            page_text = page.content()
        except Exception as e:
            print(f"  ⚠️  Error getting page content: {e}")
            break

        # Find order IDs in the page HTML (most reliable method)
        order_ids_on_page = list(set(re.findall(r"(\d{3}-\d{7}-\d{7})", page_text)))

        # Filter out any IDs we already have
        existing_ids = {o["id"] for o in orders}
        new_ids = [oid for oid in order_ids_on_page if oid not in existing_ids]

        if not new_ids:
            print(f"  No new orders found on page {page_num}, done.")
            break

        print(f"  Found {len(new_ids)} order IDs on page {page_num}")

        # For each order ID, try to extract date and total from nearby text
        body_text = ""
        try:
            body_text = page.locator("body").inner_text(timeout=10000)
        except:
            pass

        months_de = {
            "Januar": "01",
            "Februar": "02",
            "März": "03",
            "April": "04",
            "Mai": "05",
            "Juni": "06",
            "Juli": "07",
            "August": "08",
            "September": "09",
            "Oktober": "10",
            "November": "11",
            "Dezember": "12",
        }

        for oid in new_ids:
            # Try to find the date near this order ID in the text
            # Look for date pattern before the order ID
            order_date = f"{year}0101"
            total = "0_00"

            # Find the chunk of text around this order ID
            idx = body_text.find(oid)
            if idx > 0:
                # Look backwards ~500 chars for date and price
                chunk = body_text[max(0, idx - 500) : idx + 100]

                # Date: "22. Februar 2026" or "3. Mai 2024"
                date_matches = re.findall(
                    r"(\d{1,2})\.\s*(Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\s*(\d{4})",
                    chunk,
                )
                if date_matches:
                    last = date_matches[-1]  # closest to order ID
                    day = last[0].zfill(2)
                    month = months_de.get(last[1], "00")
                    yr = last[2]
                    order_date = f"{yr}{month}{day}"

                # Total: "18,74 €" or "EUR 18,74"
                total_matches = re.findall(r"(\d+[.,]\d{2})\s*€", chunk)
                if total_matches:
                    total = total_matches[-1].replace(",", "_").replace(".", "_")

            orders.append(
                {
                    "id": oid,
                    "date": order_date,
                    "total": total,
                }
            )

        # Amazon.de shows 10 orders per page
        start_index += 10
        human_delay(1, 2)

    print(f"  → {len(orders)} orders found for {year}")
    return orders


def download_invoice(page, order, output_dir, log=print):
    """Download the invoice PDF for a single order."""
    order_id = order["id"]
    date = order["date"]
    total = order["total"]
    filename = f"{date}_{total}_amazon_{order_id}.pdf"
    filepath = output_dir / filename

    if filepath.exists():
        log(f"  ⏭️  Skip (exists): {filename}")
        return "skipped"

    # Navigate to order detail / invoice page
    invoice_url = f"https://www.amazon.de/gp/css/summary/print.html/ref=ppx_yo_dt_b_invoice_o00?ie=UTF8&orderID={order_id}"
    try:
        page.goto(invoice_url, timeout=60000)
        human_delay(1.5, 3)

        # Check if we got an actual invoice page
        body_text = page.locator("body").inner_text(timeout=5000)
        if "Rechnung" in body_text or "Invoice" in body_text or order_id in body_text:
            # Print to PDF
            page.pdf(path=str(filepath), format="A4", print_background=True)
            log(f"  ✅ {filename}")
            return "downloaded"
        else:
            # Try the invoice link from order details
            order_url = f"https://www.amazon.de/gp/your-account/order-details/ref=ppx_yo_dt_b_order_details_o00?ie=UTF8&orderID={order_id}"
            page.goto(order_url, timeout=60000)
            human_delay(1, 2)

            # Look for "Rechnung" link
            invoice_link = page.locator(
                'a:has-text("Rechnung"), a[href*="invoice"], a:has-text("Invoice")'
            )
            if invoice_link.count() > 0:
                invoice_link.first.click()
                human_delay(1, 2)
                page.pdf(path=str(filepath), format="A4", print_background=True)
                log(f"  ✅ {filename} (via order details)")
                return "downloaded"
            else:
                log(f"  ⚠️  No invoice link found for {order_id}")
                return "failed"

    except PWTimeout:
        log(f"  ❌ Timeout for {order_id}")
        return "failed"
    except Exception as e:
        log(f"  ❌ Error for {order_id}: {e}")
        return "failed"


def main():
    load_env_file()
    args = parse_args()

    email = args.email or os.environ.get("AMAZON_EMAIL", "")
    password = args.password or os.environ.get("AMAZON_PASSWORD", "")
    totp_secret = args.totp_secret or os.environ.get("AMAZON_TOTP_SECRET", "")

    if not email or not password:
        print(
            "❌ Credentials required. Set AMAZON_EMAIL + AMAZON_PASSWORD or use --email/--password"
        )
        sys.exit(1)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        date_range = resolve_period(args)
    except PeriodParseError as e:
        print(f"❌ Invalid period: {e}")
        sys.exit(1)

    years = date_range.years

    print(f"🛒 Amazon.de Invoice Downloader")
    print(f"   Period: {date_range.start} to {date_range.end}")
    print(f"   Years: {years}")
    print(f"   Output: {output_dir.resolve()}")
    print()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=args.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            locale="de-DE",
            timezone_id="Europe/Berlin",
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )
        # Stealth: remove webdriver flag
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        """)
        page = context.new_page()

        if not login(page, email, password, totp_secret):
            browser.close()
            sys.exit(1)

        # Collect all orders across all years, then download with progress bar
        all_orders = []
        for year in years:
            all_orders.extend(scrape_orders_for_year(page, year))

        # Filter by actual period date range
        to_download = []
        for order in all_orders:
            try:
                od = date(
                    int(order["date"][:4]),
                    int(order["date"][4:6]),
                    int(order["date"][6:8]),
                )
                if od < date_range.start or od > date_range.end:
                    print(f"  ⏭️  Skip (outside period): {order['id']} ({od})")
                    continue
            except (ValueError, IndexError):
                pass  # if date can't be parsed, download anyway
            to_download.append(order)

        total_downloaded = 0
        total_skipped = 0
        total_failed = 0

        print()
        with tqdm(to_download, unit="Rechnung", desc="⬇️  Herunterladen") as bar:
            for order in bar:
                bar.set_postfix_str(order["id"])
                human_delay(0.8, 2.0)
                result = download_invoice(page, order, output_dir, log=tqdm.write)
                if result == "downloaded":
                    total_downloaded += 1
                elif result == "skipped":
                    total_skipped += 1
                else:
                    total_failed += 1

        print(f"\n{'=' * 50}")
        print(f"📊 Ergebnis:")
        print(f"   ✅ Heruntergeladen: {total_downloaded}")
        print(f"   ⏭️  Übersprungen:   {total_skipped}")
        print(f"   ❌ Fehlgeschlagen:  {total_failed}")
        print(f"   📁 Ausgabeverzeichnis: {output_dir.resolve()}")

        browser.close()


if __name__ == "__main__":
    main()
