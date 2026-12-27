"""The same tests run against the Django, FastAPI and Flask examples."""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlencode

import httpx
import pytest
from nuvei import calculate_checksum

SECRET = "test-secret"
FORM = {"amount": "151.00", "card": "approved"}
LOST = httpx.ReadTimeout("no answer")
AUTH_3D = {"transactionStatus": "Approved", "transactionType": "Auth3D", "transactionId": "9"}


def answer(**fields):
    return httpx.Response(200, json={"status": "SUCCESS", "errCode": 0, "reason": "", **fields})


def approved(kind="Sale", transaction_id="1001", **fields):
    return answer(
        transactionStatus="APPROVED",
        transactionType=kind,
        transactionId=transaction_id,
        authCode="111111",
        **fields,
    )


def refused(code=1019, reason="Invalid amount"):
    return httpx.Response(200, json={"status": "ERROR", "errCode": code, "reason": reason})


def redirect_to_bank():
    three_d = {"acsUrl": "https://bank.example.com/challenge", "cReq": "creq-1"}
    return answer(
        transactionStatus="REDIRECT",
        transactionType="Auth3D",
        transactionId="2002",
        paymentOption={"card": {"threeD": three_d}},
    )


def cres(status):
    return base64.urlsafe_b64encode(json.dumps({"transStatus": status}).encode()).decode().rstrip("=")


def payment_webhook(client_unique_id, *, amount="151.0", status="APPROVED", kind="Sale", transaction_id="1001"):
    """Sign a webhook the way Nuvei does. Only the first six values are signed."""
    signed = {
        "totalAmount": amount,
        "currency": "USD",
        "responseTimeStamp": "2026-12-27.12:00:00",
        "PPP_TransactionID": "77",
        "Status": status,
        "productId": "NA",
    }
    checksum = calculate_checksum([SECRET, *signed.values()])
    extra = {
        "clientUniqueId": client_unique_id,
        "transactionType": kind,
        "TransactionID": transaction_id,
        "AuthCode": "111111",
        "Reason": "",
    }
    return urlencode({**signed, "advanceResponseChecksum": checksum, **extra}).encode()


def event_webhook(**changes):
    body = {
        "EventType": "Chargeback",
        "EventDateUTC": "2026-12-27T09:32:07.445Z",
        "Chargeback": {
            "Type": "Chargeback",
            "ChargebackStatusCategory": "Regular",
            "Amount": 151.5,
            "Currency": "USD",
            "ChargebackReason": "10.4 - Other Fraud-Card Absent Environment",
            "DisputeDueDate": "2027-01-15T00:00:00Z",
            **changes,
        },
        "TransactionDetails": {"TransactionId": 1001, "ClientUniqueId": "order-1", "MaskedCardNumber": "4****1390"},
    }
    raw = json.dumps(body).encode()
    return raw, {"checksum": hashlib.sha256(SECRET.encode() + raw).hexdigest()}


def sent(route, index=-1):
    """Return the JSON body of a call to Nuvei."""
    return json.loads(route.calls[index].request.content)


@pytest.fixture(autouse=True)
def session(nuvei):
    return nuvei.post("getSessionToken.do").mock(return_value=answer(sessionToken="session-1"))


@pytest.fixture
def payment(nuvei):
    return nuvei.post("payment.do").mock(return_value=approved())


@pytest.fixture
def refund_call(nuvei):
    return nuvei.post("refundTransaction.do").mock(return_value=approved("Credit", "3003"))


@pytest.fixture
def lookup_call(nuvei):
    return nuvei.post("getTransactionDetails.do")


def found(**details):
    return answer(transactionDetails={"authCode": "111111", **details})


# Checkout and errors


def test_home_page_lists_orders(shop, payment):
    assert "No orders yet" in shop.get("/").text
    shop.post("/checkout", FORM)
    assert "/orders/1" in shop.get("/").text


def test_sale(shop, payment):
    page = shop.post("/checkout", FORM)
    assert page.order_status == "paid"
    body = sent(payment)
    assert (body["transactionType"], body["amount"], body["currency"]) == ("Sale", "151.00", "USD")
    assert body["urlDetails"]["notificationUrl"] == "https://shop.example.com/webhooks/payment"
    assert body["clientUniqueId"] in page.text


def test_declined(shop, payment):
    payment.mock(
        return_value=answer(
            transactionStatus="DECLINED", transactionType="Sale", transactionId="1", gwErrorReason="Do not honor"
        )
    )
    page = shop.post("/checkout", FORM)
    assert page.order_status == "declined"
    assert "Do not honor" in page.text


def test_rejected_by_nuvei(shop, payment):
    payment.mock(return_value=refused())
    page = shop.post("/checkout", FORM)
    assert page.order_status == "rejected"
    assert "Invalid amount (code 1019)" in page.text


def test_not_sent(shop, payment):
    payment.mock(side_effect=httpx.ConnectError("no network"))
    page = shop.post("/checkout", FORM)
    assert page.order_status == "not sent"
    assert "safe to try again" in page.text


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("no answer"), httpx.Response(503)])
def test_no_session_means_nothing_was_charged(shop, session, payment, failure):
    session.mock(side_effect=[failure])
    assert shop.post("/checkout", FORM).order_status in ("not sent", "rejected")
    assert not payment.called


@pytest.mark.parametrize("amount", ["", "abc", "0", "-5", "1.001", "NaN", "Infinity", "1e400"])
def test_bad_amount(shop, payment, amount):
    assert shop.post("/checkout", {**FORM, "amount": amount}).status == 400
    assert not payment.called


def test_unknown_card(shop, payment):
    assert shop.post("/checkout", {**FORM, "card": "4111111111111111"}).status == 400
    assert not payment.called


def test_missing_order(shop):
    assert shop.get("/orders/99").status == 404


# Unknown outcome


def test_unknown_outcome_is_looked_up_and_not_repeated(shop, payment, lookup_call):
    payment.mock(side_effect=LOST)
    page = shop.post("/checkout", FORM)
    assert page.order_status == "unknown"

    lookup_call.mock(return_value=refused(9146, "No transaction details returned"))
    page = shop.post("/orders/1/lookup")
    assert page.order_status == "unknown"
    assert "does not have it yet" in page.text

    lookup_call.mock(return_value=found(transactionStatus="Approved", transactionType="Sale", transactionId="1001"))
    assert shop.post("/orders/1/lookup").order_status == "paid"
    assert sent(lookup_call)["clientUniqueId"] == sent(payment)["clientUniqueId"]
    assert payment.call_count == 1


def test_lookup_does_not_take_the_3ds_step_for_a_payment(shop, payment, lookup_call):
    payment.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    lookup_call.mock(return_value=found(**AUTH_3D))
    page = shop.post("/orders/1/lookup")
    assert page.order_status == "unknown"
    assert "Nothing was charged" in page.text


@pytest.mark.parametrize("failure", [refused(), httpx.ConnectError("no network")])
def test_failed_lookup_changes_nothing(shop, payment, lookup_call, failure):
    payment.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    lookup_call.mock(side_effect=[failure] * 3)  # the client repeats lookups twice
    assert shop.post("/orders/1/lookup").order_status == "unknown"


def test_nothing_to_look_up(shop, payment):
    shop.post("/checkout", FORM)
    assert shop.post("/orders/1/lookup").status == 409


# Authorize, settle and void


def test_authorize_and_settle(shop, nuvei, payment, refund_call):
    payment.mock(return_value=approved("Auth"))
    settle = nuvei.post("settleTransaction.do").mock(return_value=approved("Settle", "1002"))
    assert shop.post("/authorize", FORM).order_status == "authorized"
    assert shop.post("/orders/1/settle").order_status == "paid"
    assert sent(settle)["relatedTransactionId"] == "1001"
    assert shop.post("/orders/1/void").status == 409

    shop.post("/orders/1/refund", {"amount": "1.00"})
    assert sent(refund_call)["relatedTransactionId"] == "1002"


def test_void(shop, nuvei, payment):
    payment.mock(return_value=approved("Auth"))
    void = nuvei.post("voidTransaction.do").mock(return_value=approved("Void", "1002"))
    shop.post("/authorize", FORM)
    assert shop.post("/orders/1/void").order_status == "voided"
    assert shop.post("/orders/1/settle").status == 409
    assert sent(void)["relatedTransactionId"] == "1001"


# Refund


def test_partial_and_full_refund(shop, payment, refund_call):
    shop.post("/checkout", FORM)
    assert shop.post("/orders/1/refund", {"amount": "51.00"}).order_status == "partially refunded"
    assert shop.post("/orders/1/refund", {"amount": "100.01"}).status == 400
    assert shop.post("/orders/1/refund", {"amount": "100.00"}).order_status == "refunded"
    assert shop.post("/orders/1/refund", {"amount": "1.00"}).status == 409
    assert [sent(refund_call, i)["amount"] for i in (0, 1)] == ["51.00", "100.00"]
    assert sent(refund_call, 0)["clientUniqueId"] != sent(refund_call, 1)["clientUniqueId"]


def test_declined_refund_leaves_the_order_paid(shop, payment, refund_call):
    refund_call.mock(return_value=answer(transactionStatus="DECLINED", transactionType="Credit", transactionId="3"))
    shop.post("/checkout", FORM)
    assert shop.post("/orders/1/refund", {"amount": "151.00"}).order_status == "paid"


def test_unknown_refund_blocks_a_second_one(shop, payment, refund_call, lookup_call):
    refund_call.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    assert shop.post("/orders/1/refund", {"amount": "51.00"}).order_status == "paid"
    assert shop.post("/orders/1/refund", {"amount": "51.00"}).status == 409
    assert refund_call.call_count == 1

    lookup_call.mock(return_value=found(transactionStatus="Approved", transactionType="Credit", transactionId="3003"))
    assert shop.post("/orders/1/lookup").order_status == "partially refunded"
    assert sent(lookup_call)["clientUniqueId"] == sent(refund_call)["clientUniqueId"]


# Saved card


def test_saved_card(shop, payment):
    payment.mock(return_value=approved(paymentOption={"userPaymentOptionId": "555"}))
    assert shop.post("/save-card", FORM).order_status == "paid"
    first = sent(payment)
    assert first["isRebilling"] == "0"

    payment.mock(return_value=approved(transaction_id="1005"))
    page = shop.post("/orders/1/charge-again", {"amount": "5.00"})
    assert page.order_status == "paid"
    later = sent(payment)
    assert (later["isRebilling"], later["rebillingType"], later["relatedTransactionId"]) == ("1", "MIT", "1001")
    assert later["paymentOption"] == {"userPaymentOptionId": "555"}
    assert later["userTokenId"] == first["userTokenId"]
    assert later["amount"] == "5.00"


def test_no_saved_card(shop, payment):
    shop.post("/checkout", FORM)
    assert shop.post("/orders/1/charge-again", {"amount": "5.00"}).status == 409


# 3D Secure


@pytest.fixture
def init(nuvei):
    three_d = {
        "v2supported": "true",
        "version": "2.2.0",
        "methodUrl": "https://bank.example.com/method",
        "methodPayload": "payload-1",
    }
    return nuvei.post("initPayment.do").mock(
        return_value=approved("InitAuth3D", "2001", paymentOption={"card": {"threeD": three_d}})
    )


def test_3ds_without_a_challenge(shop, init, payment):
    payment.mock(return_value=approved(paymentOption={"card": {"threeD": {"isLiabilityOnIssuer": "1"}}}))
    page = shop.post("/3ds", FORM)
    assert "https://bank.example.com/method" in page.text
    assert "payload-1" in page.text
    assert "3ds-method-done" in shop.post("/3ds/method").text

    page = shop.post("/3ds/1/pay", {"methodCompletionInd": "Y", "language": "en-GB"})
    assert page.order_status == "paid"
    assert "Fraud liability: card issuer" in page.text
    body = sent(payment)
    three_d = body["paymentOption"]["card"]["threeD"]
    assert (body["relatedTransactionId"], body["sessionToken"]) == ("2001", "session-1")
    assert (three_d["methodCompletionInd"], three_d["version"]) == ("Y", "2.2.0")
    assert three_d["browserDetails"]["language"] == "en-GB"
    assert three_d["notificationURL"].endswith("/3ds/1/challenge")


def test_3ds_challenge(shop, init, payment):
    shop.post("/3ds", FORM)
    payment.mock(return_value=redirect_to_bank())
    page = shop.post("/3ds/1/pay", {"methodCompletionInd": "U"})
    assert 'action="https://bank.example.com/challenge"' in page.text
    assert 'name="creq" value="creq-1"' in page.text
    assert shop.get("/orders/1").order_status == "challenge"

    payment.mock(return_value=approved(transaction_id="2003"))
    assert shop.post("/3ds/1/challenge", {"cres": cres("Y")}).order_status == "paid"
    body = sent(payment)
    assert body["relatedTransactionId"] == "2002"
    assert "threeD" not in body["paymentOption"]["card"]

    # The customer reloads the page.
    assert shop.post("/3ds/1/challenge", {"cres": cres("Y")}).order_status == "paid"
    assert payment.call_count == 2


@pytest.mark.parametrize("reply", [cres("N"), "", "not base64", "bnVsbA", "W10"])
def test_3ds_challenge_failed(shop, init, payment, reply):
    shop.post("/3ds", FORM)
    payment.mock(return_value=redirect_to_bank())
    shop.post("/3ds/1/pay", {})
    page = shop.post("/3ds/1/challenge", {"cres": reply})
    assert page.order_status == "failed"
    assert "Nothing was charged" in page.text
    assert payment.call_count == 1


def test_3ds_not_supported_by_the_card(shop, init, payment):
    init.mock(
        return_value=approved(
            "InitAuth3D", "2001", paymentOption={"card": {"threeD": {"v2supported": "false", "version": ""}}}
        )
    )
    shop.post("/3ds", FORM)
    assert shop.post("/3ds/1/pay", {}).order_status == "paid"
    assert "threeD" not in sent(payment)["paymentOption"]["card"]


def test_3ds_does_not_start(shop, init, payment):
    init.mock(return_value=refused())
    assert shop.post("/3ds", FORM).order_status == "failed"
    assert not payment.called


# Payment webhook


def test_webhook_settles_an_unknown_payment(shop, payment):
    payment.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    webhook = payment_webhook(sent(payment)["clientUniqueId"])
    for _ in range(2):
        assert shop.post("/webhooks/payment", webhook).status == 200
        assert shop.get("/orders/1").order_status == "paid"


def test_repeated_webhook_does_not_undo_later_changes(shop, payment, refund_call):
    shop.post("/checkout", FORM)
    shop.post("/orders/1/refund", {"amount": "51.00"})
    refund_id = sent(refund_call)["clientUniqueId"]
    assert shop.post("/webhooks/payment", payment_webhook(sent(payment)["clientUniqueId"])).status == 200
    for _ in range(2):
        refund = payment_webhook(refund_id, amount="51.0", kind="Credit", transaction_id="3003")
        assert shop.post("/webhooks/payment", refund).status == 200
    page = shop.get("/orders/1")
    assert page.order_status == "partially refunded"
    assert 'value="100.00"' in page.text


def test_webhook_before_the_answer(shop, payment):
    """Nuvei can send the webhook while the app is still waiting for the answer."""

    def webhook_first(request):
        body = json.loads(request.content)
        assert shop.second.post("/webhooks/payment", payment_webhook(body["clientUniqueId"])).status == 200
        raise LOST

    payment.mock(side_effect=webhook_first)
    assert shop.post("/checkout", FORM).order_status == "paid"


@pytest.mark.parametrize(
    ("old", "new"),
    [(b"Status=APPROVED", b"Status=DECLINED"), (b"151.0", b"1.0"), (b"advanceResponseChecksum", b"other")],
)
def test_tampered_webhook(shop, payment, old, new):
    payment.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    webhook = payment_webhook(sent(payment)["clientUniqueId"])
    assert old in webhook
    assert shop.post("/webhooks/payment", webhook.replace(old, new)).status == 401
    assert shop.get("/orders/1").order_status == "unknown"


@pytest.mark.parametrize("changes", [{"amount": "1.0"}, {"amount": ""}, {"kind": "Auth3D"}, {"status": "UPDATE"}])
def test_genuine_webhook_that_does_not_pay_the_order(shop, payment, changes):
    payment.mock(side_effect=LOST)
    shop.post("/checkout", FORM)
    webhook = payment_webhook(sent(payment)["clientUniqueId"], **changes)
    assert shop.post("/webhooks/payment", webhook).status == 200
    assert shop.get("/orders/1").order_status == "unknown"


def test_webhook_for_another_system(shop):
    assert shop.post("/webhooks/payment", payment_webhook("not-ours")).status == 200


@pytest.mark.parametrize("body", [b"", b"\xff\xfe", b"a=%zz"])
def test_malformed_webhook(shop, body):
    assert shop.post("/webhooks/payment", body).status == 401


# Dispute events


def test_dispute_event_is_stored_once(shop):
    raw, headers = event_webhook()
    for _ in range(2):
        assert shop.post("/webhooks/events", raw, headers).status == 200
    text = shop.get("/disputes").text
    assert text.count("order-1") == 1
    assert "151.5 USD" in text or "151.50 USD" in text
    assert "Other Fraud-Card Absent Environment" in text
    assert "4****1390" not in text


def test_tampered_dispute_event(shop):
    raw, headers = event_webhook()
    assert shop.post("/webhooks/events", raw.replace(b"151.5", b"1.5"), headers).status == 401
    assert shop.post("/webhooks/events", raw).status == 401
    assert "No disputes" in shop.get("/disputes").text


def test_event_that_is_not_a_dispute(shop):
    raw = b'{"EventType": "Something else"}'
    headers = {"checksum": hashlib.sha256(SECRET.encode() + raw).hexdigest()}
    assert shop.post("/webhooks/events", raw, headers).status == 200
    assert "No disputes" in shop.get("/disputes").text


# Safety


def test_only_runs_in_the_sandbox(monkeypatch):
    from nuvei_client import create_client

    monkeypatch.setenv("NUVEI_ENVIRONMENT", "prod")
    with pytest.raises(RuntimeError, match="NUVEI_ENVIRONMENT=test"):
        create_client()


def test_no_card_number_on_any_page(shop, payment):
    pages = [shop.get("/"), shop.post("/checkout", FORM), shop.get("/orders/1")]
    assert not any("4761344136141390" in page.text for page in pages)
