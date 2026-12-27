"""The routes. They read the form, call payments.py and show the order."""

from __future__ import annotations

import atexit
import sqlite3
from decimal import Decimal, InvalidOperation

from flask import Flask, abort, current_app, g, redirect, render_template, request

import payments
import store
from nuvei_client import create_client

BROWSER_FIELDS = (
    "methodCompletionInd",
    "javaEnabled",
    "javaScriptEnabled",
    "language",
    "colorDepth",
    "screenHeight",
    "screenWidth",
    "timeZone",
    "userAgent",
)


def create_app() -> Flask:
    app = Flask(__name__)
    client = create_client()
    atexit.register(client.close)
    app.extensions["nuvei"] = client
    with store.connect() as db:
        db.executescript(store.SCHEMA)
    db.close()

    @app.teardown_appcontext
    def close_db(_error: BaseException | None) -> None:
        if "db" in g:
            g.db.close()

    add_routes(app)
    return app


def nuvei():
    return current_app.extensions["nuvei"]


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = store.connect()
    return g.db


def base_url() -> str:
    return request.host_url.rstrip("/")


def read_amount() -> Decimal:
    try:
        amount = Decimal(request.form.get("amount", ""))
        if amount > 0 and amount == amount.quantize(Decimal("0.01")):
            return amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        pass
    abort(400, "The amount must be a positive number with at most two decimals.")


def new_order(kind: str = "Sale", **values: str) -> sqlite3.Row:
    card = request.form.get("card", "approved")
    if card not in payments.TEST_CARDS:
        abort(400, "Unknown test card.")
    return store.create_order(
        get_db(),
        kind=kind,
        amount=read_amount(),
        currency="USD",
        test_card=card,
        customer_ip=request.remote_addr,
        **values,
    )


def find_order(order_id: int) -> sqlite3.Row:
    return store.get_order(get_db(), order_id) or abort(404)


def allowed(order: sqlite3.Row, actions: list[sqlite3.Row]) -> set[str]:
    """Return the buttons to show for an order."""
    if any(row["status"] in store.WAITING for row in (order, *actions)):
        return {"lookup"}
    buttons = {
        "authorized": {"settle", "void"},
        "paid": {"refund"},
        "partially refunded": {"refund"},
    }.get(order["status"], set())
    if order["saved_card_id"] and order["status"] == "paid":
        buttons = buttons | {"charge-again"}
    return buttons


def show(order: sqlite3.Row):
    return redirect(f"/orders/{order['id']}", 303)


def add_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        orders = get_db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 20").fetchall()
        return render_template("index.html", orders=orders, cards=payments.TEST_CARDS.items())

    @app.post("/checkout")
    def checkout():
        order = new_order()
        if payments.open_session(nuvei(), get_db(), order):
            payments.pay(nuvei(), get_db(), order["id"])
        return show(order)

    @app.post("/authorize")
    def authorize():
        order = new_order("Auth")
        if payments.open_session(nuvei(), get_db(), order):
            payments.pay(nuvei(), get_db(), order["id"])
        return show(order)

    @app.post("/save-card")
    def save_card():
        # userTokenId makes Nuvei save the card. isRebilling "0" marks the first payment of a series.
        order = new_order(customer_id=store.new_id())
        if payments.open_session(nuvei(), get_db(), order):
            payments.pay(nuvei(), get_db(), order["id"], isRebilling="0")
        return show(order)

    @app.get("/orders/<int:order_id>")
    def order_page(order_id: int):
        order = find_order(order_id)
        actions = store.get_actions(get_db(), order_id)
        left = order["amount"] - store.refunded(get_db(), order_id)
        return render_template("order.html", order=order, actions=actions, left=left, allowed=allowed(order, actions))

    @app.post("/orders/<int:order_id>/settle")
    def settle(order_id: int):
        order = find_order(order_id)
        return run(order, "settle", "Settle", order["amount"])

    @app.post("/orders/<int:order_id>/void")
    def void(order_id: int):
        order = find_order(order_id)
        return run(order, "void", "Void", order["amount"])

    @app.post("/orders/<int:order_id>/refund")
    def refund(order_id: int):
        return run(find_order(order_id), "refund", "Credit", read_amount())

    def run(order: sqlite3.Row, button: str, kind: str, amount: Decimal):
        if button not in allowed(order, store.get_actions(get_db(), order["id"])):
            abort(409, f"This order cannot take a {button} now.")
        if amount > order["amount"] - store.refunded(get_db(), order["id"]):
            abort(400, "That is more than is left to refund.")
        if not payments.run_action(nuvei(), get_db(), order, kind, amount):
            abort(409, "Another settle, void or refund on this order has no result yet.")
        return show(order)

    @app.post("/orders/<int:order_id>/charge-again")
    def charge_again(order_id: int):
        first = find_order(order_id)
        if "charge-again" not in allowed(first, store.get_actions(get_db(), order_id)):
            abort(409, "This order has no saved card to charge.")
        order = new_order(customer_id=first["customer_id"])
        payments.charge_saved_card(nuvei(), get_db(), order, first)
        return show(order)

    @app.post("/orders/<int:order_id>/lookup")
    def lookup(order_id: int):
        order = find_order(order_id)
        actions = store.get_actions(get_db(), order_id)
        if "lookup" not in allowed(order, actions):
            abort(409, "There is nothing to look up on this order.")
        open_action = next((action for action in actions if action["status"] in store.WAITING), None)
        message = payments.look_up(nuvei(), get_db(), (open_action or order)["client_unique_id"])
        if message or open_action:
            store.update_order(get_db(), order_id, message=message)
        return show(order)

    @app.post("/3ds")
    def three_d_start():
        order = new_order()
        three_d = payments.start_three_d(nuvei(), get_db(), order, base_url())
        if not three_d:
            return show(order)
        return render_template("three_d_start.html", order=order, three_d=three_d)

    @app.post("/3ds/method")
    def three_d_method():
        """The card issuer posts here, inside the hidden iframe, when its fingerprinting is done."""
        return render_template("three_d_method.html")

    @app.post("/3ds/<int:order_id>/pay")
    def three_d_pay(order_id: int):
        order = find_order(order_id)
        browser = {name: request.form.get(name, "") for name in BROWSER_FIELDS}
        browser["acceptHeader"] = request.headers.get("Accept", "*/*")
        challenge = payments.pay_three_d(nuvei(), get_db(), order, base_url(), browser)
        if challenge:
            return render_template("three_d_challenge.html", three_d=challenge)
        return show(order)

    @app.post("/3ds/<int:order_id>/challenge")
    def three_d_challenge(order_id: int):
        """The card issuer sends the customer's browser here after the challenge."""
        order = find_order(order_id)
        payments.finish_three_d(nuvei(), get_db(), order, request.form.get("cres", ""))
        return show(order)

    @app.get("/disputes")
    def disputes():
        rows = get_db().execute("SELECT * FROM disputes ORDER BY id DESC").fetchall()
        return render_template("disputes.html", disputes=rows)

    @app.post("/webhooks/payment")
    def payment_webhook():
        # Read the raw body before anything parses the form.
        genuine = payments.handle_payment_webhook(get_db(), request.get_data())
        return ("OK", 200) if genuine else ("Invalid checksum", 401)

    @app.post("/webhooks/events")
    def event_webhook():
        genuine = payments.handle_event_webhook(get_db(), request.get_data(), request.headers.get("checksum"))
        return ("OK", 200) if genuine else ("Invalid checksum", 401)
