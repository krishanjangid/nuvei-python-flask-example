"""Everything this app asks Nuvei to do, and what it does with the answers."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs

from nuvei import APIError, Nuvei, NuveiError, UnknownOutcomeError, verify_event_webhook, verify_webhook
from nuvei.disputes import parse_dispute_event

import store
from store import Result

logger = logging.getLogger(__name__)

# Nuvei's published test cards. The app never asks for a card number, so nobody can type in a real one.
TEST_CARDS = {
    "approved": ("Approved", "4761344136141390", "Jane Smith"),
    "declined": ("Declined", "4008370896662369", "Jane Smith"),
    "no-funds": ("Declined, insufficient funds", "4000173946194872", "Jane Smith"),
    "3ds-frictionless": ("3D Secure without a challenge", "4000020951595032", "FL-BRW1"),
    "3ds-challenge": ("3D Secure with a challenge", "4000027891380961", "CL-BRW1"),
}
NOT_FOUND = 9146


def test_card(name: str) -> dict[str, Any]:
    _, number, holder = TEST_CARDS[name]
    return {
        "cardNumber": number,
        "cardHolderName": holder,
        "expirationMonth": "12",
        "expirationYear": "2030",
        "CVV": "217",
    }


def explain(error: NuveiError) -> tuple[str, str]:
    """Return the status and message for a call that raised."""
    if isinstance(error, UnknownOutcomeError):  # check this first: an HTTP 5xx is also an APIError
        return "unknown", "Nuvei may have processed this. Do not send it again: look it up."
    if isinstance(error, APIError):
        return "rejected", f"Nuvei refused the request: {error.reason} (code {error.err_code})"
    return "not sent", "The request did not reach Nuvei. It is safe to try again."


# Payments


def open_session(client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row) -> bool:
    """Get the session token that every call of this payment uses."""
    try:
        token = client.get_session_token()["sessionToken"]
    except NuveiError as error:
        # No payment was sent yet, so nothing can be unknown.
        status = "rejected" if isinstance(error, APIError) else "not sent"
        store.record_error(db, order["client_unique_id"], status, f"No session, so no payment was sent: {error}")
        return False
    store.update_order(db, order["id"], session_token=token)
    return True


def pay(client: Nuvei, db: sqlite3.Connection, order_id: int, *, after: str = "created", **fields: Any) -> dict | None:
    """Send the payment for an order. Return the 3D Secure data if the customer has to pass a challenge."""
    if not store.claim(db, order_id, after):
        return None
    order = store.get_order(db, order_id)
    if order["customer_id"]:
        fields["userTokenId"] = order["customer_id"]
    fields.setdefault("paymentOption", {"card": test_card(order["test_card"])})
    try:
        answer = client.payments.payment(
            sessionToken=order["session_token"],
            clientUniqueId=order["client_unique_id"],
            transactionType=order["kind"],
            amount=order["amount"],
            currency=order["currency"],
            billingAddress={"country": "US", "email": "jane.smith@example.com"},
            deviceDetails={"ipAddress": order["customer_ip"]},
            **fields,
        )
    except NuveiError as error:
        store.record_error(db, order["client_unique_id"], *explain(error))
        return None
    if answer.get("transactionStatus") == "REDIRECT":
        store.update_order(db, order_id, status="challenge", nuvei_transaction_id=answer["transactionId"])
        return answer["paymentOption"]["card"]["threeD"]
    store.record_result(db, order["client_unique_id"], read_answer(answer))
    return None


def read_answer(answer: dict[str, Any]) -> Result:
    option = answer.get("paymentOption", {})
    message = answer.get("gwErrorReason") or answer.get("reason") or ""
    liability = option.get("card", {}).get("threeD", {}).get("isLiabilityOnIssuer")
    if liability:
        message = f"Fraud liability: {'card issuer' if liability == '1' else 'you'}. {message}".strip()
    return Result(
        kind=answer.get("transactionType", ""),
        status=answer.get("transactionStatus", ""),
        transaction_id=answer.get("transactionId", ""),
        auth_code=answer.get("authCode", ""),
        saved_card_id=option.get("userPaymentOptionId", ""),
        message=message,
    )


def charge_saved_card(client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row, first: sqlite3.Row) -> None:
    """Charge the card saved with *first* while the customer is away. You need their consent."""
    if open_session(client, db, order):
        pay(
            client,
            db,
            order["id"],
            isRebilling="1",
            rebillingType="MIT",
            relatedTransactionId=first["nuvei_transaction_id"],
            paymentOption={"userPaymentOptionId": first["saved_card_id"]},
        )


# 3D Secure


def start_three_d(client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row, base_url: str) -> dict[str, Any]:
    """Ask whether the card supports 3D Secure. Return its 3D Secure data, or {} if the call failed."""
    if not open_session(client, db, order):
        return {}
    order = store.get_order(db, order["id"])
    card = {**test_card(order["test_card"]), "threeD": {"methodNotificationUrl": f"{base_url}/3ds/method"}}
    try:
        answer = client.payments.init_payment(
            sessionToken=order["session_token"],
            clientUniqueId=order["client_unique_id"],
            amount=order["amount"],
            currency=order["currency"],
            deviceDetails={"ipAddress": order["customer_ip"]},
            paymentOption={"card": card},
        )
    except NuveiError as error:
        # initPayment charges nothing, so this order can simply end here.
        store.record_error(db, order["client_unique_id"], "failed", f"3D Secure did not start: {error}")
        return {}
    three_d = answer["paymentOption"]["card"]["threeD"]
    if three_d.get("v2supported") == "true":
        store.update_order(
            db, order["id"], three_d_version=three_d["version"], nuvei_transaction_id=answer["transactionId"]
        )
    return three_d


def pay_three_d(
    client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row, base_url: str, browser: dict[str, str]
) -> dict | None:
    """Send the payment with the browser's details. Return the challenge data if the issuer wants one."""
    if not order["three_d_version"]:
        return pay(client, db, order["id"])
    three_d = {
        "methodCompletionInd": browser.pop("methodCompletionInd", "U"),
        "version": order["three_d_version"],
        "notificationURL": f"{base_url}/3ds/{order['id']}/challenge",
        "merchantURL": base_url,
        "platformType": "02",
        "v2AdditionalParams": {"challengeWindowSize": "05"},
        "browserDetails": {**browser, "ip": order["customer_ip"]},
    }
    card = {**test_card(order["test_card"]), "threeD": three_d}
    return pay(
        client,
        db,
        order["id"],
        relatedTransactionId=order["nuvei_transaction_id"],
        paymentOption={"card": card},
    )


def finish_three_d(client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row, cres: str) -> None:
    """Complete the payment after the challenge."""
    if not challenge_passed(cres):
        if store.claim(db, order["id"], "challenge"):
            message = "The customer did not pass the 3D Secure challenge. Nothing was charged."
            store.record_error(db, order["client_unique_id"], "failed", message)
        return
    # This call has no threeD block. It names the payment that asked for the challenge.
    pay(client, db, order["id"], after="challenge", relatedTransactionId=order["nuvei_transaction_id"])


def challenge_passed(cres: str) -> bool:
    try:
        text = base64.urlsafe_b64decode(cres.replace("+", "-").replace("/", "_") + "=" * (-len(cres) % 4))
        return json.loads(text)["transStatus"] == "Y"
    except (ValueError, KeyError, TypeError):
        return False


# Settle, void and refund


def run_action(client: Nuvei, db: sqlite3.Connection, order: sqlite3.Row, kind: str, amount: Decimal) -> bool:
    """Settle, void or refund. Return False if another action on this order has no result yet."""
    client_unique_id = store.create_action(db, order, kind, amount)
    if client_unique_id is None:
        return False
    send = {
        "Settle": client.financial.settle_transaction,
        "Void": client.financial.void_transaction,
        "Credit": client.financial.refund_transaction,
    }[kind]
    try:
        answer = send(
            clientUniqueId=client_unique_id,
            relatedTransactionId=order["nuvei_transaction_id"],
            authCode=order["auth_code"],
            amount=amount,
            currency=order["currency"],
        )
    except NuveiError as error:
        store.record_error(db, client_unique_id, *explain(error))
        return True
    store.record_result(db, client_unique_id, read_answer(answer))
    return True


# Unknown outcomes


def look_up(client: Nuvei, db: sqlite3.Connection, client_unique_id: str) -> str:
    """Ask Nuvei what happened to a call, by the ID it was sent with. Return "" if that settled it, or why not."""
    try:
        answer = client.payments.get_transaction_details(clientUniqueId=client_unique_id)
    except APIError as error:
        if error.err_code == NOT_FOUND:
            return "Nuvei does not have it yet. It can take a few seconds to appear, so look again before you decide."
        return f"The lookup failed: {error.reason}"
    except NuveiError:
        return "The lookup did not get an answer. Try again."
    details = answer["transactionDetails"]
    result = Result(
        kind=details.get("transactionType", ""),
        status=details.get("transactionStatus", "").upper(),
        transaction_id=details.get("transactionId", ""),
        auth_code=details.get("authCode") or "",
        saved_card_id=answer.get("paymentOption", {}).get("userPaymentOptionId") or "",
        message=details.get("gwErrorReason") or "",
    )
    if store.record_result(db, client_unique_id, result):
        return ""
    if result.kind == "Auth3D":
        return "Nuvei only has the 3D Secure step so far. Nothing was charged."
    return "Nuvei has no final result yet."


# Webhooks


def handle_payment_webhook(db: sqlite3.Connection, raw_body: bytes) -> bool:
    """Update the order from a payment webhook. Return False if it is not from Nuvei."""
    params = parse_qs(raw_body.decode("utf-8", "replace"), keep_blank_values=True)
    if not verify_webhook(params, os.environ["NUVEI_SECRET_KEY"], raise_on_failure=False):
        return False
    # Nuvei does not always use the same capitals in the names.
    webhook = {name.lower(): values[0] for name, values in params.items()}
    client_unique_id = webhook.get("clientuniqueid", "")
    _, row = store.find(db, client_unique_id)
    if row is None:
        return True
    # The signature covers the amount and currency but not clientUniqueId, so compare them with the order.
    if not same_amount(webhook.get("totalamount", ""), row["amount"]) or webhook.get("currency") != row["currency"]:
        logger.warning("Ignored a webhook whose amount does not match %s", row["client_unique_id"])
        return True
    result = Result(
        kind=webhook.get("transactiontype", ""),
        status=webhook.get("status", "").upper(),
        transaction_id=webhook.get("transactionid", ""),
        auth_code=webhook.get("authcode", ""),
        saved_card_id=webhook.get("userpaymentoptionid", ""),
        message=webhook.get("reason", ""),
    )
    store.record_result(db, client_unique_id, result)
    return True


def same_amount(text: str, amount: Decimal) -> bool:
    try:
        return Decimal(text) == amount  # Nuvei writes 10.0 for 10.00
    except InvalidOperation:
        return False


def handle_event_webhook(db: sqlite3.Connection, raw_body: bytes, checksum: str | None) -> bool:
    """Store a chargeback or another dispute event. Return False if it is not from Nuvei."""
    if not verify_event_webhook(raw_body, checksum, os.environ["NUVEI_SECRET_KEY"]):
        return False
    event = parse_dispute_event(raw_body)
    if event is None:
        return True
    # Each type of event has its own fields. event.raw has personal data in it, so it is not stored.
    category = getattr(event, "status_category", None)
    reason_code = getattr(event, "reason_code", None)
    store.save_dispute(
        db,
        hashlib.sha256(raw_body).hexdigest(),
        event_type=event.event_type,
        client_unique_id=getattr(event, "client_unique_id", None),
        transaction_id=getattr(event, "transaction_id", None),
        amount=getattr(event, "amount", None),
        currency=getattr(event, "currency", None),
        status=category.value if category else getattr(event, "status", None),
        reason=reason_code.description if reason_code else None,
        due_date=getattr(event, "due_date", None),
    )
    return True
