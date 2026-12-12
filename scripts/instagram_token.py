#!/usr/bin/env python3
"""
instagram_token.py
Keeps INSTAGRAM_ACCESS_TOKEN as a non-expiring Facebook Page access token.

Facebook *user* tokens die 60 days after the user last logged in, and
re-exchanging them does not push that date back. A *Page* token derived from
a long-lived user token has no expiry, so that is what the sync should use.

What this does with the token currently stored in the secret:
  - Page token  -> health check only: fail if it is invalid or has an expiry.
  - User token  -> exchange it for a long-lived one, fetch the Page token of
                   the Page linked to the Instagram account, verify that it
                   never expires, and store it as INSTAGRAM_ACCESS_TOKEN.

Required environment variables:
  INSTAGRAM_ACCESS_TOKEN - token currently stored in the repository secret
  FB_APP_ID, FB_APP_SECRET - Meta app credentials
  GH_TOKEN               - PAT allowed to write repository secrets
                           (only used when a user token is converted)
  GITHUB_REPOSITORY      - owner/repo (set by GitHub Actions)
Optional:
  INSTAGRAM_USER_ID      - pick the Page linked to this Instagram account

Tokens are never printed.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPH_API_BASE = "https://graph.facebook.com/v21.0"
DATA_ACCESS_WARN_DAYS = 14
USER_TOKEN_MIN_DAYS = 14


def fail(message):
    print(f"::error::{message}")
    sys.exit(1)


def get_env(name):
    value = os.environ.get(name)
    if not value:
        fail(f"Missing required environment variable: {name}")
    return value


def api_get(path, soft=False, **params):
    """
    GET a Graph API endpoint. Only the API's error message is ever printed.
    With soft=True an API error returns None instead of ending the run.
    """
    url = f"{GRAPH_API_BASE}/{path}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if soft:
            return None
        try:
            message = json.loads(e.read().decode("utf-8"))["error"]["message"]
        except Exception:
            message = f"HTTP {e.code}"
        fail(f"Graph API call '{path}' failed: {message}")
    except urllib.error.URLError as e:
        fail(f"Network error calling '{path}': {e.reason}")


def debug_token(token, app_token):
    return api_get("debug_token", input_token=token, access_token=app_token).get("data", {})


def describe_expiry(info):
    expires_at = info.get("expires_at", 0)
    if not expires_at:
        return "never expires"
    return "expires " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires_at))


def check_page_token(info):
    """Fail unless the Page token is valid and has no expiry."""
    if not info.get("is_valid"):
        reason = info.get("error", {}).get("message", "no reason given")
        fail(
            f"Stored Page token is no longer valid ({reason}). Generate a new user "
            "token, save it as INSTAGRAM_ACCESS_TOKEN and run this workflow again."
        )
    if info.get("expires_at", 0):
        fail(
            f"Stored Page token {describe_expiry(info)}. It was derived from a "
            "short-lived user token; save a fresh user token and run this workflow again."
        )

    data_access = info.get("data_access_expires_at", 0)
    if data_access:
        days_left = (data_access - time.time()) / 86400
        when = time.strftime("%Y-%m-%d", time.gmtime(data_access))
        if days_left < DATA_ACCESS_WARN_DAYS:
            print(
                f"::warning::Data access for this token ends {when} "
                f"({days_left:.0f} days). Re-authorize the app and run this workflow "
                "again with a fresh user token."
            )
        else:
            print(f"Data access valid until {when}")


def pick_page(pages, ig_user_id):
    linked = [p for p in pages if p.get("instagram_business_account")]
    if ig_user_id:
        for page in linked:
            if page["instagram_business_account"].get("id") == ig_user_id:
                return page
        return None
    return linked[0] if linked else None


def store_token(token, kind="non-expiring Page token"):
    subprocess.run(
        ["gh", "secret", "set", "INSTAGRAM_ACCESS_TOKEN", "--repo", get_env("GITHUB_REPOSITORY")],
        input=token,
        text=True,
        check=True,
    )
    print(f"Stored a {kind} as INSTAGRAM_ACCESS_TOKEN.")


def main():
    token = get_env("INSTAGRAM_ACCESS_TOKEN")
    app_id = get_env("FB_APP_ID")
    app_secret = get_env("FB_APP_SECRET")
    ig_user_id = os.environ.get("INSTAGRAM_USER_ID")
    app_token = f"{app_id}|{app_secret}"

    info = debug_token(token, app_token)
    token_type = info.get("type", "UNKNOWN")
    print(f"Stored token type: {token_type}, {describe_expiry(info)}")
    if info.get("issued_at"):
        print("Stored token issued " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(info["issued_at"])))

    if token_type == "PAGE":
        check_page_token(info)
        print("Page token is valid and never expires. Nothing to do.")
        return

    if token_type == "USER" and info.get("is_valid") and not info.get("expires_at", 0):
        me = api_get("me", soft=True, fields="instagram_business_account", access_token=token) or {}
        if me.get("instagram_business_account"):
            check_page_token(info)
            print("Token acts as the Page and never expires. Nothing to do.")
            return

    if token_type != "USER":
        fail(f"Unsupported token type '{token_type}'. Expected a Facebook user or Page token.")

    if not info.get("is_valid"):
        reason = info.get("error", {}).get("message", "no reason given")
        fail(
            f"Stored user token is not valid ({reason}). Generate a new one, save it "
            "as INSTAGRAM_ACCESS_TOKEN and run this workflow again."
        )

    # A Page token only comes without an expiry when it is derived from a
    # long-lived user token, so exchange first.
    print("Exchanging user token for a long-lived one...")
    exchange = api_get(
        "oauth/access_token",
        grant_type="fb_exchange_token",
        client_id=app_id,
        client_secret=app_secret,
        fb_exchange_token=token,
    )
    long_lived = exchange.get("access_token")
    if not long_lived:
        fail("Token exchange returned no access_token.")
    print(f"::add-mask::{long_lived}")
    print(
        "Exchange result: "
        + ("same token as stored" if long_lived == token else "a different token")
        + f", expires_in={exchange.get('expires_in', 'not given')}"
    )

    pages = api_get(
        "me/accounts",
        fields="id,name,instagram_business_account,access_token",
        access_token=long_lived,
    ).get("data", [])
    page = pick_page(pages, ig_user_id)

    if not page and not pages:
        # With the new Pages experience a token issued for the Page itself is
        # reported as a USER token and lists no Pages. If it reaches the
        # Instagram account and its long-lived form never expires, use that.
        me = api_get("me", soft=True, fields="instagram_business_account", access_token=long_lived) or {}
        ig = me.get("instagram_business_account", {}).get("id")
        if ig and (not ig_user_id or ig == ig_user_id):
            print("Token acts as the Page linked to the Instagram account.")
            ll_info = debug_token(long_lived, app_token)
            print(f"Long-lived token {describe_expiry(ll_info)}")
            check_page_token(ll_info)
            store_token(long_lived)
            return

    if not page or not page.get("access_token"):
        # Say what Facebook actually returned, so the cause is visible in the log
        print("Granted permissions: " + (", ".join(sorted(info.get("scopes", []))) or "none"))
        print(f"Pages returned: {len(pages)}")
        for p in pages:
            ig = p.get("instagram_business_account")
            if not ig:
                state = "no Instagram account linked"
            elif ig_user_id and ig.get("id") != ig_user_id:
                state = "linked to a different Instagram account than INSTAGRAM_USER_ID"
            else:
                state = "Instagram account linked"
            print(f"  - {p.get('name')}: {state}")
        # Fallback: keep the sync alive on the long-lived user token (60 days)
        # and complain well before it runs out.
        ll_info = debug_token(long_lived, app_token)
        expires_at = ll_info.get("expires_at", 0)
        days_left = (expires_at - time.time()) / 86400 if expires_at else None
        hint = (
            "No Facebook Page was returned for this token, so no non-expiring Page "
            "token could be created. Generate a user token that also has "
            "business_management and has the Page selected, save it as "
            "INSTAGRAM_ACCESS_TOKEN and run this workflow again."
        )
        if not ll_info.get("is_valid") or (days_left is not None and days_left < USER_TOKEN_MIN_DAYS):
            fail(f"User token {describe_expiry(ll_info)}. {hint}")
        store_token(long_lived, "long-lived user token")
        print(f"::warning::Using a user token that {describe_expiry(ll_info)}. {hint}")
        return

    page_token = page["access_token"]
    print(f"::add-mask::{page_token}")
    print(f"Found Page: {page.get('name')}")

    page_info = debug_token(page_token, app_token)
    if page_info.get("type") != "PAGE":
        fail(f"Expected a Page token, got type '{page_info.get('type')}'.")
    check_page_token(page_info)

    store_token(page_token)


if __name__ == "__main__":
    main()
