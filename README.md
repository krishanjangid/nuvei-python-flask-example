# Nuvei payments with Flask

A small Flask shop that takes payments through [Nuvei](https://www.nuvei.com/) with the [nuvei Python SDK](https://github.com/krishanjangid/nuvei-python).

The SDK and this example are unofficial. They are not made or supported by Nuvei.

It shows:

- a one-off payment, and authorize, then settle or void
- full and partial refunds
- 3D Secure, with and without a challenge
- saving a card and charging it again later
- payment webhooks and chargeback events, checked before they are used
- what to do when a payment is declined, refused, not sent, or its result is unknown

> **Card data:** sending raw card numbers from your server puts you in PCI scope. In production, collect cards with Nuvei's browser SDK and send the token. This example sends Nuvei's test cards from the server only to keep the demo small. It never asks for a card number.

## Quick start

You need Python 3.10 or newer, `make`, and sandbox keys from Nuvei.

1. `git clone https://github.com/krishanjangid/nuvei-python-flask-example && cd nuvei-python-flask-example`
2. `cp .env.example .env`
3. Put your **sandbox** keys in `.env`.
4. `make run`
5. Open http://localhost:8000, choose a test card and press "Pay now".

If port 8000 is taken, use `make run PORT=8001`. If your `python3` is older than 3.10, use `make run PYTHON=python3.14`. `make test` runs the tests, which need no keys and no network.

## Routes

| Route | What it does |
| --- | --- |
| `GET /` | New order form and the latest orders |
| `POST /checkout` | One-off payment (Sale) |
| `POST /authorize` | Hold the amount (Auth) |
| `POST /save-card` | Pay and save the card |
| `GET /orders/<id>` | The order, and what you can do with it now |
| `POST /orders/<id>/settle` | Take the held amount |
| `POST /orders/<id>/void` | Release the held amount |
| `POST /orders/<id>/refund` | Refund all or part |
| `POST /orders/<id>/charge-again` | Charge the saved card while the customer is away |
| `POST /orders/<id>/lookup` | Ask Nuvei what happened to a call with no known result |
| `POST /3ds` | Start a 3D Secure payment (`initPayment`) |
| `POST /3ds/method` | The card issuer's fingerprinting ends here |
| `POST /3ds/<id>/pay` | Send the payment with the browser's details |
| `POST /3ds/<id>/challenge` | The customer comes back from the challenge, then the final payment |
| `GET /disputes` | Chargeback events received |
| `POST /webhooks/payment` | Payment webhooks (DMNs) |
| `POST /webhooks/events` | Chargeback events |

The [Django](https://github.com/krishanjangid/nuvei-python-django-example), [FastAPI](https://github.com/krishanjangid/nuvei-python-fastapi-example) and [Flask](https://github.com/krishanjangid/nuvei-python-flask-example) examples have the same routes.

## How it works

`app.py` has the routes, `payments.py` has every call to Nuvei and both webhook handlers, and `store.py` has the SQLite tables. `nuvei_client.py` builds the client and `create_app()` creates it once.

- **Every call gets its own ID, saved before it is sent.** After a timeout you can still ask Nuvei about it.
- **One function records results.** The API answer, the webhook and a lookup all go through `record_result`, which finishes each call once. A repeated webhook changes nothing.
- **A call that moves money is never sent twice.** After `UnknownOutcomeError` the order becomes "unknown" until a webhook or a lookup settles it.

| What happened | How you see it | Order status |
| --- | --- | --- |
| The bank said no | `transactionStatus` is `DECLINED`; nothing is raised | declined |
| Nuvei refused the request | `APIError` | rejected |
| The request never left | `ConnectError` | not sent |
| Nobody knows yet | `UnknownOutcomeError` | unknown |

## 3D Secure

Choose one of the two 3D Secure cards, keep the amount at 150 or more, and press "Pay with 3D Secure". On Nuvei's test challenge page, press "Success authentication", wait for the countdown, then press "Redirect". If the answer box above "Redirect" is empty, the test page failed and the app will not charge the order.

## Receive webhooks on your machine

1. In one terminal: `cloudflared tunnel --url http://localhost:8000` (or `ngrok http 8000`).
2. Put the address it prints in `.env`, with the path: `NUVEI_NOTIFICATION_URL=https://<your-tunnel>/webhooks/payment`
3. Restart `make run`, and check that the tunnel's address opens in a browser. Webhooks sent before it does are lost.
4. Pay. The webhook arrives about a second later.

Anyone with the address can open the app while the tunnel runs, so use sandbox keys only and close it when you are done. Keep using http://localhost:8000 in your own browser.

Chargeback events use a different setting: turn them on in the Control Panel, under Events Configuration, with the address of `/webhooks/events`.

## Going to production

This is a demo. It refuses to start unless `NUVEI_ENVIRONMENT` is `test`. Before you use the code for real:

- Collect cards with Nuvei's browser SDK, so card numbers never reach your server.
- Add a login and CSRF protection (for example Flask-WTF). Leave the two webhooks, `/3ds/method` and `/3ds/<id>/challenge` out of the CSRF check, because other servers and the card issuer post to them.
- Set the price on the server. This demo lets the visitor type it.
- Stop double submits. The app never sends one order twice, but two clicks on "Pay now" make two orders.
- Decide what to do when `isLiabilityOnIssuer` is not `"1"`. A 3D Secure payment can be approved while the fraud risk stays with you.
- Keep comparing the amount and currency in each webhook with your order. The checksum does not cover your order's ID.
- Look up orders that stay "unknown" from a scheduled job.
- Ask for the customer's consent before you save a card and charge it later.
- Use a real database, and HTTPS.
- Behind a proxy, use Werkzeug's `ProxyFix`. Otherwise Nuvei gets the wrong customer address and the 3D Secure links start with `http`.
- If your Nuvei account uses MD5, pass `algorithm="md5"` to the client and to both verify functions.

## What was run against Nuvei's sandbox

On 27 December 2026, with nuvei 1.4.0:

- A decline, a sale, a partial and a full refund, authorize then settle and refund, authorize then void, and a saved card charged again. A webhook arrived for each of these calls and passed the check.
- The 3D Secure challenge page opened and sent the browser back, but Nuvei's sandbox page returned an empty answer, so the app correctly refused to charge. **I have not yet seen a passed challenge in the sandbox.** The offline tests cover it.
- 3D Secure without a challenge was not run in this app. It was in the FastAPI and Django ones.
- A payment whose answer was lost: once the webhook finished the order, and once the lookup did.

No real chargeback event has been received. The tests use events built from Nuvei's documentation.

## License

MIT
