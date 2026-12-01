"""The customer's USDT panel, server side (docs/safety/crypto_payment_panel.md): GET /api/billing/crypto/status (our own database only) and POST /api/billing/crypto/check ("I have sent the payment").

PROVES (fake NOWPayments, scratch SQLite): the status route reads only our database and says plain stages; the check route is gated by the switches and by NOWPAYMENTS_IPN_MODE (off: 404), answers only for the logged-in
customer's own invoice, is limited (one call per 15 seconds per customer, 20 per invoice), writes NOTHING in observe mode, and in enforce mode passes the record through the same apply rule as the IPN (the same access
result); an underpaid payment says how much is short; a payment seen after the window is flagged.
DOES NOT PROVE: the real shape of NOWPayments' answers (UNVERIFIED, as in test_nowpayments.py) or anything in a browser."""
from __future__ import annotations

from datetime import timedelta

import pytest
from test_nowpayments import U, app, bp_state, count, customer, entitled, fake, ipn, issue, pay, record, sub_row, tg, trigger  # noqa: F401
from test_security_hardening import make_app  # noqa: F401

from mba_bot.api.ratelimit import SlidingWindowLimiter
from mba_bot.api.routers import billing as billing_router
from mba_bot.billing import nowpayments as npay
from mba_bot.db import session_scope
from mba_bot.models import BillingPayment, PaymentEvent, Subscription

REF = "mbacrypto_ref1"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def fresh_limits():
    clock = Clock()
    billing_router._check_limiter = SlidingWindowLimiter(clock=clock)
    npay.reset_seen_for_tests()
    yield clock
    npay.reset_seen_for_tests()


def status(c):
    r = c.get("/api/billing/crypto/status")
    assert r.status_code == 200, r.text
    return r.json()


def check(c, **body):
    return c.post("/api/billing/crypto/check", json=body)


def writes():
    """Everything a check must not change in observe mode."""
    with session_scope() as s:
        return (s.query(PaymentEvent).count(), s.query(Subscription).count(), [(b.status, b.provider_payment_id, str(b.usd_value)) for b in s.query(BillingPayment).all()])


# ====================================================================== gating
def test_both_routes_answer_404_while_billing_or_nowpayments_is_off_and_401_without_a_login(app, fake):
    with app() as c:
        assert c.get("/api/billing/crypto/status").status_code == 401 and check(c).status_code == 401
    with app(NOWPAYMENTS_ENABLED="0") as c:
        customer(c, "e1@example.com")
        assert c.get("/api/billing/crypto/status").status_code == 404 and check(c).status_code == 404
    with app(SUBSCRIPTION_BILLING_ENABLED="0") as c:
        customer(c, "e2@example.com")
        assert c.get("/api/billing/crypto/status").status_code == 404 and check(c).status_code == 404


def test_the_check_answers_404_in_off_mode_like_the_other_routes_and_makes_no_call(app, fake):
    with app(NOWPAYMENTS_IPN_MODE="off") as c:
        cid = customer(c)
        issue(cid)
        r = check(c)
        assert r.status_code == 404 and fake.calls == []
        s = status(c)  # the status route still answers, and says the check is not available
        assert s["mode"] == "off" and s["check_available"] is False


# ====================================================================== the status route (database only)
def test_the_status_route_reads_only_our_database(app, fake):
    with app() as c:
        cid = customer(c)
        assert status(c)["invoice"] is None
        issue(cid)
        s = status(c)
        assert s["invoice"]["stage"] == "waiting" and s["invoice"]["reference"] == REF and s["invoice"]["price_usd"] == "10.00"
        assert fake.calls == [] and fake.posts == []


def test_the_status_carries_no_time_limit_of_ours_only_when_the_invoice_was_made_and_the_server_time(app, fake):
    from datetime import datetime

    with app() as c:
        cid = customer(c)
        issue(cid)
        body = status(c)
        assert "window_minutes" not in body and "window_ends_at" not in body["invoice"]
        assert abs((datetime.fromisoformat(body["server_time"]) - datetime.now(U)).total_seconds()) < 30 and body["invoice"]["issued_at"]


@pytest.mark.parametrize("pay_status,stage", [("waiting", "waiting"), ("confirming", "confirming"), ("confirmed", "confirming"), ("sending", "confirming"), ("finished", "confirmed"), ("expired", "expired"), ("failed", "failed")])
def test_each_ipn_status_shows_as_a_plain_stage_from_our_database(app, fake, pay_status, stage):
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, status=pay_status).status_code == 200
        assert status(c)["invoice"]["stage"] == stage and fake.calls == ["/v1/payment/5077125051"]  # the one call is the IPN's own read; the status route made none


def test_an_underpaid_payment_says_how_much_is_short(app, fake):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=10.0, actually_paid=6.0)
        inv = status(c)["invoice"]
        assert inv["stage"] == "underpaid" and inv["short_usd"] == "4.00"
    with app() as c:
        cid = customer(c, "other@example.com")
        pay(c, fake, cid, order="mbacrypto_ref2", pid=7001, pay_amount=10.0, actually_paid=9.0)  # finished but below the price
        assert status(c)["invoice"]["stage"] == "underpaid" and status(c)["invoice"]["short_usd"] == "1.00"


def test_the_shortfall_uses_the_same_grant_minimum_as_the_judge(app, fake):
    """A payment of 9.97 is granted, so it is never shown as short; 9.94 is underpaid and short of the price (the received amount is price less short). A payment held by the depeg floor was enough, so no shortfall."""
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=10.076, actually_paid=9.94)
        inv = status(c)["invoice"]
        assert inv["stage"] == "underpaid" and inv["short_usd"] == "0.06"
    with app() as c:
        cid = customer(c, "ok97@example.com")
        pay(c, fake, cid, order="mbacrypto_ref2", pid=7002, status="partially_paid", pay_amount=10.076, actually_paid=9.97)
        inv = status(c)["invoice"]
        assert inv["stage"] == "confirmed" and inv["short_usd"] is None
    with app() as c:
        cid = customer(c, "floor@example.com")
        pay(c, fake, cid, order="mbacrypto_ref3", pid=7003, pay_amount=10.5, actually_paid=9.97)   # enough sent, but the coin is worth about 0.95: held
        inv = status(c)["invoice"]
        assert inv["stage"] == "underpaid" and inv["short_usd"] is None


def test_the_check_button_gives_the_same_verdict_as_the_ipn_for_every_boundary(app, fake, tg):
    for i, (sent, grants) in enumerate([(9.95, True), (9.949999, False), (9.94, False), (10.00, True), (10.076, True)]):
        with app() as c:
            cid = customer(c, f"chk{i}@example.com")
            ref = f"mbacrypto_chk{i}"
            issue(cid, ref)
            with session_scope() as s:
                s.query(BillingPayment).filter_by(reference=ref).one().provider_payment_id = str(9000 + i)
            fake.payments[str(9000 + i)] = record(ref, "partially_paid", pid=9000 + i, pay_amount=10.076, actually_paid=sent)
            body = check(c, reference=ref).json()
            assert (body["stage"] == "confirmed") is grants and entitled(cid) is grants, sent
        with app() as c2:   # the IPN, for another customer, gives the same state
            cid2 = customer(c2, f"ipn{i}@example.com")
            pay(c2, fake, cid2, order=f"mbacrypto_ipn{i}", pid=9500 + i, status="partially_paid", pay_amount=10.076, actually_paid=sent)
            assert entitled(cid2) is grants, sent


def test_a_transfer_is_flagged_as_late_only_after_the_providers_own_expired_status_never_by_our_age(app, fake):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="confirming")
        with session_scope() as s:  # the invoice is a month old: our own age means nothing
            bp = s.query(BillingPayment).one()
            bp.issued_at = bp.issued_at - timedelta(days=30)
            for e in s.query(PaymentEvent).all():
                e.created_at = e.created_at - timedelta(days=30)
        assert status(c)["invoice"]["detected_after_expiry"] is False and status(c)["invoice"]["stage"] == "confirming"
    with app() as c:
        cid = customer(c, "late@example.com")
        issue(cid, "mbacrypto_late")
        fake.payments["71"] = record("mbacrypto_late", "expired", pid=71)
        ipn(c, trigger("mbacrypto_late", "expired", 71))  # the provider says the payment expired
        assert status(c)["invoice"]["stage"] == "expired" and status(c)["invoice"]["detected_after_expiry"] is False
        fake.payments["72"] = record("mbacrypto_late", "confirming", pid=72)
        ipn(c, trigger("mbacrypto_late", "confirming", 72))  # then a transfer is seen
        inv = status(c)["invoice"]
        assert inv["detected_after_expiry"] is True and inv["stage"] == "confirming" and inv["reference"] == "mbacrypto_late"


def test_an_invoice_that_never_got_a_link_is_skipped(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid, "mbacrypto_old", status="pending")
        issue(cid, "mbacrypto_dead", status="failed")  # created last: the provider refused it
        assert status(c)["invoice"]["reference"] == "mbacrypto_old" or status(c)["invoice"]["reference"] == "mbacrypto_dead"
        with session_scope() as s:
            b = s.query(BillingPayment).filter_by(reference="mbacrypto_dead").one()
            b.issued_at = b.issued_at + timedelta(minutes=5)
        assert status(c)["invoice"]["reference"] == "mbacrypto_old"


# ====================================================================== the check route
def test_enforce_check_passes_a_finished_payment_through_the_same_rule_as_the_ipn(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "5077125051"
        fake.payments["5077125051"] = record(REF, "finished")
        r = check(c)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["stage"] == "confirmed" and body["recorded"] is True and body["mode"] == "enforce"
        by_check = (sub_row(cid), bp_state(), entitled(cid))
    with app() as c:  # the IPN path, for another customer: the same result
        cid2 = customer(c, "ipn@example.com")
        pay(c, fake, cid2, order="mbacrypto_ref9", pid=9009)
        by_ipn = (sub_row(cid2), bp_state("mbacrypto_ref9"), entitled(cid2))
    assert by_check[2] is True and by_ipn[2] is True
    assert by_check[0][0] == by_ipn[0][0] == "active" and by_check[0][3] == by_ipn[0][3] == "nowpayments"
    assert by_check[1][0] == by_ipn[1][0] == "paid" and by_check[1][2] == by_ipn[1][2]


def test_observe_check_writes_nothing_and_only_returns_the_status(app, fake):
    with app(NOWPAYMENTS_IPN_MODE="observe") as c:
        cid = customer(c)
        issue(cid)
        fake.payments["5077125051"] = record(REF, "confirming")
        assert ipn(c, trigger(REF, "confirming")).status_code == 200  # an observed IPN: the payment id is remembered in memory, nothing is written
        fake.payments["5077125051"] = record(REF, "finished")
        before = writes()
        r = check(c)
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "observe" and body["recorded"] is False and body["stage"] == "confirmed" and "support" in body["text"]
        assert writes() == before and sub_row(cid) is None and not entitled(cid)
        assert status(c)["invoice"]["stage"] == "waiting"  # our database still knows nothing


def test_a_check_with_no_payment_seen_yet_asks_nobody(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        body = check(c).json()
        assert body["stage"] == "no_payment_seen" and body["recorded"] is False and fake.calls == []


def test_an_underpaid_check_says_how_much_is_short_in_both_modes(app, fake):
    for mode in ("enforce", "observe"):
        with app(NOWPAYMENTS_IPN_MODE=mode) as c:
            cid = customer(c, f"{mode}@example.com")
            ref = f"mbacrypto_{mode}"
            issue(cid, ref)
            with session_scope() as s:
                s.query(BillingPayment).filter_by(reference=ref).one().provider_payment_id = "8100"
            fake.payments["8100"] = record(ref, "partially_paid", pid=8100, pay_amount=10.0, actually_paid=7.5)
            body = check(c, reference=ref).json()
            assert body["stage"] == "underpaid" and body["short_usd"] == "2.50", (mode, body)


def test_another_customers_reference_gets_a_plain_404_and_no_call_and_burns_no_quota(app, fake):
    with app() as c:
        a = customer(c, "a@example.com")
        issue(a, "mbacrypto_a")
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "1"
        fake.payments["1"] = record("mbacrypto_a", "finished", pid=1)
        b = customer(c, "b@example.com")  # the same browser is now customer B
        issue(b, "mbacrypto_b")
        r = check(c, reference="mbacrypto_a")
        assert r.status_code == 404 and fake.calls == []
        assert check(c, reference="mbacrypto_nope").status_code == 404
        assert count(Subscription) == 0 and not entitled(a)
        assert check(c, reference="x" * 200).status_code == 404
        # B's own check is not blocked by A's attempts
        assert check(c, reference="mbacrypto_b").status_code == 200


def test_a_payment_that_belongs_to_another_customers_invoice_is_ignored(app, fake):
    with app() as c:
        a = customer(c, "a@example.com")
        issue(a, "mbacrypto_a")
        b = customer(c, "b@example.com")
        issue(b, "mbacrypto_b")
        with session_scope() as s:
            s.query(BillingPayment).filter_by(reference="mbacrypto_b").one().provider_payment_id = "55"  # B's row points at a payment that is really A's
        fake.payments["55"] = record("mbacrypto_a", "finished", pid=55)
        before = writes()
        body = check(c, reference="mbacrypto_b").json()
        assert body["stage"] == "unclear" and body["recorded"] is False
        assert writes() == before and not entitled(a) and not entitled(b)


def test_one_call_per_customer_per_fifteen_seconds_and_twenty_per_invoice(app, fake, fresh_limits):
    clock = fresh_limits
    with app() as c:
        cid = customer(c)
        issue(cid)
        assert check(c).status_code == 200
        r = check(c)
        assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
        clock.t += 14.9
        assert check(c).status_code == 429
        clock.t += 0.2  # 15.1 s after the first
        assert check(c).status_code == 200
        for _ in range(18):  # calls 3..20, each 16 s apart
            clock.t += 16
            assert check(c).status_code == 200
        clock.t += 16
        r = check(c)
        assert r.status_code == 429 and "support" in r.json()["detail"]  # the 21st for this invoice


def test_a_rate_limited_call_asks_nobody(app, fake, fresh_limits):
    with app() as c:
        cid = customer(c)
        issue(cid)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "5077125051"
        fake.payments["5077125051"] = record(REF, "waiting")
        assert check(c).status_code == 200
        n = len(fake.calls)
        assert check(c).status_code == 429 and len(fake.calls) == n


def test_the_provider_being_down_gives_503_and_writes_nothing(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "5077125051"
        fake.down = True
        before = writes()
        assert check(c).status_code == 503 and writes() == before


def test_a_pending_check_in_enforce_only_notes_that_the_transfer_was_seen(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "5077125051"
        fake.payments["5077125051"] = record(REF, "confirming")
        body = check(c).json()
        assert body["stage"] == "confirming" and body["recorded"] is True
        assert sub_row(cid) is None and not entitled(cid) and bp_state()[0] == "pending"
        assert status(c)["invoice"]["stage"] == "confirming"


def test_a_paid_invoice_with_no_events_still_reads_as_confirmed(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid, status="paid")
        assert status(c)["invoice"]["stage"] == "confirmed"



@pytest.mark.parametrize("settled", ["paid", "refunded"])
def test_a_late_pending_notice_for_an_invoice_that_is_already_settled_writes_nothing(app, fake, settled):
    """The guard in the apply rule: a waiting or confirming notice that arrives after the invoice was paid or refunded must not write an event or replace the payment id."""
    with app() as c:
        cid = customer(c)
        issue(cid, status=settled)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "4242"
        before_events, before = count(PaymentEvent), bp_state()
        for st in ("waiting", "confirming"):
            fake.payments["5077125051"] = record(REF, st)
            assert ipn(c, trigger(REF, st)).json() == {"ok": True, "pending": st}
        assert count(PaymentEvent) == before_events == 0 and bp_state() == before and bp_state()[1] == "4242"


@pytest.mark.parametrize("state", ["underpaid", "expired", "failed"])
def test_a_new_payment_on_an_invoice_that_was_underpaid_expired_or_failed_is_still_noted(app, fake, state):
    """These states are not final: the customer can pay again on the same invoice, and the page must follow that payment."""
    with app() as c:
        cid = customer(c)
        issue(cid, status=state)
        fake.payments["5077125051"] = record(REF, "confirming")
        ipn(c, trigger(REF, "confirming"))
        assert count(PaymentEvent) == 1 and bp_state()[1] == "5077125051" and bp_state()[0] == state and not entitled(cid)
        assert status(c)["invoice"]["stage"] == "confirming"


def test_a_pending_notice_for_a_pending_invoice_still_notes_the_payment(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        fake.payments["5077125051"] = record(REF, "confirming")
        ipn(c, trigger(REF, "confirming"))
        assert count(PaymentEvent) == 1 and bp_state()[1] == "5077125051"


def test_the_coin_comes_from_the_setting_and_an_unknown_code_is_shown_as_the_code(app, fake):
    with app() as c:
        cid = customer(c)
        issue(cid)
        coin = status(c)["invoice"]["pay_coin"]
        assert coin["code"] == "usdtbsc" and coin["known"] is True and coin["asset"] == "USDT" and coin["network"] == "the BSC network (BEP20)" and coin["network_short"] == "BSC (BEP20)"
    with app(NOWPAYMENTS_PAY_CURRENCY="ltc") as c:
        cid = customer(c, "ltc@example.com")
        issue(cid, "mbacrypto_ltc")
        coin = status(c)["invoice"]["pay_coin"]
        assert coin == {"code": "ltc", "known": False, "asset": "LTC", "network": None, "network_short": None, "examples": None, "label": "LTC"}


def test_the_check_finds_the_payment_from_the_database_after_a_restart_in_enforce_mode(app, fake):
    """The IPN's 'seen' note stored the payment id on the invoice, so the check works even when the process has forgotten everything (a restart)."""
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="confirming")
        assert bp_state()[1] == "5077125051"
        npay.reset_seen_for_tests()
        fake.payments["5077125051"] = record(REF, "finished")
        body = check(c).json()
        assert body["stage"] == "confirmed" and body["recorded"] is True and entitled(cid)


def test_the_check_applies_a_partially_paid_payment_of_exactly_the_price_once_and_with_the_ipn_s_result(app, fake, tg):
    """A notification lost while the service was in observe mode or restarting: the customer's check reads the payment and applies it by the same rule as the IPN, once."""
    with app() as c:
        cid = customer(c)
        issue(cid)
        with session_scope() as s:
            s.query(BillingPayment).one().provider_payment_id = "5077125051"
        fake.payments["5077125051"] = record(REF, "partially_paid", pay_amount=10.00706448, actually_paid=10)
        body = check(c).json()
        assert body["recorded"] is True and body["stage"] == "confirmed" and entitled(cid) and bp_state()[0] == "paid"
        end = sub_row(cid)
        fake.payments["5077125051"] = record(REF, "finished", pay_amount=10.00706448, actually_paid=10.00706448)
        from test_crypto_status import Clock  # noqa: F401
        billing_router._check_limiter = SlidingWindowLimiter(clock=Clock())
        check(c)
        assert sub_row(cid) == end                      # no second period


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_a_payment_of_9_97_held_by_the_depeg_floor_shows_no_shortfall_in_the_check_answer_or_the_status_route(app, fake, tg, mode):
    """9.97 is above the grant minimum (9.95), so it is never short. It is held only because the invoice's own rate values the coin below 98 percent of the price (10 x 9.97 / 10.5 = 9.495). The check answer
    (observe mode builds it from the judge's value through short_from_value; enforce mode from the stored invoice) and the status route must say underpaid with NO shortfall. Fails if the comparison in
    crypto_status.short_from_value or short_usd goes back to the price."""
    with app(NOWPAYMENTS_IPN_MODE=mode) as c:
        cid = customer(c, f"floor-{mode}@example.com")
        ref = f"mbacrypto_floor_{mode}"
        issue(cid, ref)
        with session_scope() as s:
            s.query(BillingPayment).filter_by(reference=ref).one().provider_payment_id = "8800"
        fake.payments["8800"] = record(ref, "partially_paid", pid=8800, pay_amount=10.5, actually_paid=9.97)
        body = check(c, reference=ref).json()
        assert body["stage"] == "underpaid" and body["short_usd"] is None, body
        if mode == "enforce":
            assert bp_state(ref)[0] == "underpaid" and not entitled(cid)
            inv = status(c)["invoice"]
            assert inv["stage"] == "underpaid" and inv["short_usd"] is None
            from mba_bot.db import session_scope as _ss

            with _ss() as s:
                ev = s.query(PaymentEvent).filter_by(reference=ref).one()
                assert ev.outcome == "underpaid" and ev.amount == 997        # the amount sent, in cents, above the grant minimum of 995
        assert not entitled(cid)
