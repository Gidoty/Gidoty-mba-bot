"""The amount rule for a crypto payment (owner decision, 30 Nov 2026): access is granted when what the customer SENT (actually_paid, before NOWPayments' fee, at face value: 1 USDT = 1 USD) is at least the price.
There is no tolerance and the invoice's own pay_amount is not the threshold. The rule is the same for status finished and partially_paid (NOWPayments labels a payment partially_paid whenever actually_paid is below
pay_amount, and for a USD 10 invoice it asked 10.00706448 USDT: live, a customer who sent exactly 10 was refused on the label).

PROVES (fake NOWPayments, scratch SQLite): 10.00 sent of an invoice asking 10.00706448 grants for both statuses; 9.999999 and 9.99 do not; 10.00706448 grants; 25 grants ONE period and alerts once for the overpayment; a
coin the invoice's own rate values below USD 9.80 is held with rate_below_floor and one alert; the invoice, price, asset and parent checks still come first; a later finished notice (same payment or another) never
grants a second period and is alerted once; a short payment that is topped up grants once in total. DOES NOT PROVE: the real shape of NOWPayments' answers (unverified, as in test_nowpayments.py)."""
from __future__ import annotations

import pytest
from test_nowpayments import app, bp_state, count, customer, entitled, fake, ipn, issue, pay, record, sub_row, tg, trigger  # noqa: F401
from test_security_hardening import make_app  # noqa: F401

from mba_bot.billing import nowpayments as npay
from mba_bot.models import PaymentEvent

ASKED = 10.00706448  # what NOWPayments asked for a USD 10 invoice in the live run


def alerts(tg, code):
    return [m for m in tg.to_owner if npay.subs.ALERTS[code] in m]


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_ten_sent_of_an_invoice_asking_10_00706448_grants_one_period(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=10)
        assert r.json() == {"ok": True, "applied": True}
        assert entitled(cid) and sub_row(cid)[0] == "active" and bp_state()[0] == "paid" and float(bp_state()[2]) == 10.0
        assert not alerts(tg, "crypto_underpaid") and not alerts(tg, "crypto_overpaid")
        assert pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=10, issue_row=False).json() == {"ok": True, "duplicate": True}


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
@pytest.mark.parametrize("sent,grants", [(10.00, True), (10.00706448, True), (9.999999, False), (9.99, False), (9.90, False), (9.80, False)])
def test_the_edge_is_ten_on_what_was_sent(app, fake, tg, status, sent, grants):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=ASKED, actually_paid=sent)
        if grants:
            assert r.json() == {"ok": True, "applied": True} and entitled(cid)
        else:
            assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "underpaid"
            assert alerts(tg, "crypto_underpaid") and not alerts(tg, "crypto_rate_below_floor")


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_twenty_five_sent_grants_one_period_and_alerts_once_for_the_overpayment(app, fake, tg, status):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status=status, pay_amount=25.02, actually_paid=25)
        assert entitled(cid) and bp_state()[0] == "paid"
        s = sub_row(cid)
        assert len(alerts(tg, "crypto_overpaid")) == 1
        pay(c, fake, cid, status=status, pay_amount=25.02, actually_paid=25, issue_row=False)
        assert len(alerts(tg, "crypto_overpaid")) == 1 and sub_row(cid) == s


@pytest.mark.parametrize("status", ["partially_paid", "finished"])
def test_a_coin_the_invoices_own_rate_values_below_9_80_is_held_with_one_alert(app, fake, tg, status):
    """10.00 sent, but the invoice asked 10.3 coins for USD 10: each coin is worth about 0.97 USD, so 10.00 coins are worth about 9.71. A depegged stablecoin never grants automatically."""
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status=status, pay_amount=10.3, actually_paid=10.00)
        assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and sub_row(cid) is None
        with __import__("mba_bot.db", fromlist=["session_scope"]).session_scope() as s:
            ev = s.query(PaymentEvent).one()
            assert ev.outcome == "underpaid"
        assert len(alerts(tg, "crypto_rate_below_floor")) == 1 and not alerts(tg, "crypto_underpaid")
        pay(c, fake, cid, status=status, pay_amount=10.3, actually_paid=10.00, issue_row=False)
        assert len(alerts(tg, "crypto_rate_below_floor")) == 1


def test_the_floor_is_9_80_on_the_rate(app, fake, tg):
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, pay_amount=10.2, actually_paid=10.00).json() == {"ok": True, "applied": True}  # exactly 9.80: grants
    with app() as c2:
        cid2 = customer(c2, "floor2@example.com")
        assert pay(c2, fake, cid2, order="mbacrypto_ref2", pid=2, pay_amount=10.21, actually_paid=10.00).json() == {"ok": True, "recorded": "underpaid"}


@pytest.mark.parametrize("over,reason", [({"order_id": "mbacrypto_other"}, None), ({"price_amount": 1}, "price_mismatch"), ({"pay_currency": "btc"}, "wrong_asset"), ({"parent_payment_id": 99}, "repeated_deposit")])
def test_the_other_checks_still_come_before_the_amount_rule(app, fake, tg, over, reason):
    with app() as c:
        cid = customer(c)
        issue(cid)
        fake.payments["5077125051"] = record("mbacrypto_ref1", "partially_paid", pay_amount=ASKED, actually_paid=10, **over)
        r = ipn(c, trigger("mbacrypto_ref1", "partially_paid"))
        assert r.status_code == 200 and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "pending"


# ---------------------------------------------------------------- after a payment was applied
def test_a_finished_notice_for_the_same_payment_after_partially_paid_grants_nothing_more_and_alerts_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=10)
        end, state, n = sub_row(cid), bp_state(), count(PaymentEvent)
        r = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=ASKED, issue_row=False)
        assert r.json() == {"ok": True, "duplicate": True}
        assert sub_row(cid) == end and bp_state() == state
        assert len(alerts(tg, "crypto_finished_after_short")) == 1 and not alerts(tg, "crypto_duplicate_payment")
        again = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=ASKED, issue_row=False)
        assert again.json() == {"ok": True, "duplicate": True} and len(alerts(tg, "crypto_finished_after_short")) == 1
        assert count(PaymentEvent) == n + 1


def test_a_finished_payment_with_another_payment_id_for_the_same_invoice_is_not_applied_and_alerted_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pid=111, pay_amount=ASKED, actually_paid=10)
        end, state = sub_row(cid), bp_state()
        r = pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert r.json() == {"ok": True, "rejected": "already_paid"}
        assert sub_row(cid) == end and bp_state() == state and bp_state()[1] == "111"
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1
        pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1 and sub_row(cid) == end


def test_partially_paid_then_a_finished_top_up_grants_once_in_total(app, fake, tg):
    with app() as c:
        cid = customer(c)
        r1 = pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0)
        assert r1.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)
        r2 = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=10.0, issue_row=False)
        assert r2.json() == {"ok": True, "applied": True} and entitled(cid) and bp_state()[0] == "paid"
        end = sub_row(cid)
        r3 = pay(c, fake, cid, status="finished", pay_amount=ASKED, actually_paid=10.0, issue_row=False)
        assert r3.json() == {"ok": True, "duplicate": True} and sub_row(cid) == end


def test_a_top_up_that_keeps_the_partially_paid_label_is_judged_again(app, fake, tg):
    """NOWPayments may keep the label while actually_paid grows. The event key carries the amount, so the new amount is a new event, not a replay."""
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0).json() == {"ok": True, "recorded": "underpaid"}
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=6.0, issue_row=False).json() == {"ok": True, "duplicate": True}
        assert pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=9.99, issue_row=False).json() == {"ok": True, "recorded": "underpaid"}
        r = pay(c, fake, cid, status="partially_paid", pay_amount=ASKED, actually_paid=10.0, issue_row=False)
        assert r.json() == {"ok": True, "applied": True} and entitled(cid)


def test_the_tolerance_setting_is_gone(app, fake, tg):
    """NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT no longer exists, so no value of it can loosen the rule."""
    with app(NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT="10") as c:
        cid = customer(c)
        assert pay(c, fake, cid, status="finished", pay_amount=10.0, actually_paid=9.5).json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)
