"""A payment NOWPayments labels partially_paid goes through the same amount rule as a finished one (owner decision D8: the price less NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT, default 1 percent).

Live case: the invoice asked 10.00706448 USDT, the customer sent exactly 10, NOWPayments said partially_paid (a 0.07 percent shortfall) and the bot answered underpaid because the status was checked before the amount.

PROVES (fake NOWPayments, scratch SQLite): 10 of 10.00706448 applies and grants one period; the boundary (9.90 of 10.00 applies, 9.80 stays underpaid); the owner is alerted once, with the shortfall in percent; the invoice,
asset, price and parent checks still come first; a later finished notice for the same payment or the same invoice never grants a second period and is alerted once; a payment short below the tolerance that is topped up and
finishes within the tolerance applies once. DOES NOT PROVE: the real shape of NOWPayments' answers (unverified, as in test_nowpayments.py)."""
from __future__ import annotations

import pytest
from test_security_hardening import make_app  # noqa: F401
from test_nowpayments import app, bp_state, count, customer, entitled, fake, ipn, issue, pay, record, sub_row, tg, trigger  # noqa: F401

from mba_bot.billing import nowpayments as npay
from mba_bot.config import Settings
from mba_bot.models import PaymentEvent


def alerts(tg, code):
    return [m for m in tg.to_owner if npay.subs.ALERTS[code] in m]


def test_the_live_case_ten_sent_of_10_00706448_applies_and_alerts_once_with_the_shortfall(app, fake, tg):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status="partially_paid", pay_amount=10.00706448, actually_paid=10)
        assert r.json() == {"ok": True, "applied": True}
        assert entitled(cid) and sub_row(cid)[0] == "active" and bp_state()[0] == "paid"
        assert abs(float(bp_state()[2]) - 9.99294) < 1e-4
        a = alerts(tg, "crypto_accepted_short")
        assert len(a) == 1 and "0.07 percent" in a[0] and "1 percent tolerance" in a[0]
        assert not alerts(tg, "crypto_underpaid")
        # the same notice again changes nothing and says nothing more
        assert pay(c, fake, cid, status="partially_paid", pay_amount=10.00706448, actually_paid=10, issue_row=False).json() == {"ok": True, "duplicate": True}
        assert len(alerts(tg, "crypto_accepted_short")) == 1


@pytest.mark.parametrize("sent,verdict", [(9.90, "applied"), (9.899999, "underpaid"), (9.80, "underpaid"), (10.00, "applied")])
def test_the_boundary_is_the_finished_paths_rule(app, fake, tg, sent, verdict):
    with app() as c:
        cid = customer(c)
        r = pay(c, fake, cid, status="partially_paid", pay_amount=10.00, actually_paid=sent)
        if verdict == "applied":
            assert r.json() == {"ok": True, "applied": True} and entitled(cid)
        else:
            assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid) and bp_state()[0] == "underpaid"
            assert alerts(tg, "crypto_underpaid") and not alerts(tg, "crypto_accepted_short")
    # the finished path gives the same answer for the same numbers
    with app() as c2:
        cid2 = customer(c2, "same@example.com")
        r2 = pay(c2, fake, cid2, order="mbacrypto_ref2", pid=777, status="finished", pay_amount=10.00, actually_paid=sent)
        assert (r2.json().get("applied") is True) == (verdict == "applied")


def test_the_tolerance_setting_is_used(app, fake, tg):
    with app(NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT="0.05") as c:
        cid = customer(c)
        r = pay(c, fake, cid, status="partially_paid", pay_amount=10.00706448, actually_paid=10)  # 0.07 percent short, tolerance 0.05
        assert r.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)


@pytest.mark.parametrize("over,reason", [({"order_id": "mbacrypto_other"}, None), ({"price_amount": 1}, "price_mismatch"), ({"pay_currency": "btc"}, "wrong_asset"), ({"parent_payment_id": 99}, "repeated_deposit")])
def test_the_other_checks_still_come_before_the_amount_rule(app, fake, tg, over, reason):
    with app() as c:
        cid = customer(c)
        issue(cid)
        fake.payments["5077125051"] = record("mbacrypto_ref1", "partially_paid", pay_amount=10.00706448, actually_paid=10, **over)
        r = ipn(c, trigger("mbacrypto_ref1", "partially_paid"))
        assert r.status_code == 200 and not entitled(cid) and sub_row(cid) is None and bp_state()[0] == "pending"
        assert not alerts(tg, "crypto_accepted_short")


# ---------------------------------------------------------------- what happens after a short acceptance
def test_a_finished_notice_for_the_same_payment_after_a_short_acceptance_grants_nothing_more_and_alerts_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=10.00706448, actually_paid=10)
        end = sub_row(cid)
        before = (bp_state(), count(PaymentEvent))
        r = pay(c, fake, cid, status="finished", pay_amount=10.00706448, actually_paid=10.00706448, issue_row=False)
        assert r.json() == {"ok": True, "duplicate": True}
        assert sub_row(cid) == end and bp_state() == before[0]            # one period, the same end, the same payment
        assert len(alerts(tg, "crypto_finished_after_short")) == 1 and not alerts(tg, "crypto_duplicate_payment")
        again = pay(c, fake, cid, status="finished", pay_amount=10.00706448, actually_paid=10.00706448, issue_row=False)  # the same finished notice again
        assert again.json() == {"ok": True, "duplicate": True} and len(alerts(tg, "crypto_finished_after_short")) == 1
        assert count(PaymentEvent) == before[1] + 1                        # the finished notice left exactly one event


def test_a_finished_payment_with_another_payment_id_for_the_same_invoice_is_not_applied_and_alerted_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pid=111, pay_amount=10.00706448, actually_paid=10)
        end, state = sub_row(cid), bp_state()
        r = pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert r.json() == {"ok": True, "rejected": "already_paid"}
        assert sub_row(cid) == end and bp_state() == state and bp_state()[1] == "111"
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1
        pay(c, fake, cid, status="finished", pid=222, pay_amount=10.04, actually_paid=10.04, issue_row=False)
        assert len(alerts(tg, "crypto_duplicate_payment")) == 1 and sub_row(cid) == end


def test_a_payment_short_below_the_tolerance_that_is_topped_up_to_finished_within_it_applies_once(app, fake, tg):
    with app() as c:
        cid = customer(c)
        r1 = pay(c, fake, cid, status="partially_paid", pay_amount=10.00, actually_paid=6.0)
        assert r1.json() == {"ok": True, "recorded": "underpaid"} and not entitled(cid)
        r2 = pay(c, fake, cid, status="finished", pay_amount=10.00, actually_paid=9.95, issue_row=False)   # topped up, 0.5 percent short
        assert r2.json() == {"ok": True, "applied": True} and entitled(cid) and bp_state()[0] == "paid"
        end = sub_row(cid)
        r3 = pay(c, fake, cid, status="finished", pay_amount=10.00, actually_paid=9.95, issue_row=False)
        assert r3.json() == {"ok": True, "duplicate": True} and sub_row(cid) == end
        assert not alerts(tg, "crypto_accepted_short")                     # it was finished, not accepted short


def test_a_top_up_that_keeps_the_partially_paid_label_is_judged_again(app, fake, tg):
    """NOWPayments may keep the label while actually_paid grows. The event key carries the amount, so the new amount is a new event, not a replay."""
    with app() as c:
        cid = customer(c)
        assert pay(c, fake, cid, status="partially_paid", pay_amount=10.00, actually_paid=6.0).json() == {"ok": True, "recorded": "underpaid"}
        assert pay(c, fake, cid, status="partially_paid", pay_amount=10.00, actually_paid=6.0, issue_row=False).json() == {"ok": True, "duplicate": True}
        r = pay(c, fake, cid, status="partially_paid", pay_amount=10.00, actually_paid=9.95, issue_row=False)
        assert r.json() == {"ok": True, "applied": True} and entitled(cid)
        assert len(alerts(tg, "crypto_accepted_short")) == 1


def test_a_second_invoice_period_is_not_granted_by_the_status_moving_on(app, fake, tg):
    """After the short acceptance the invoice is paid; a finished notice for it must not extend the subscription end."""
    with app() as c:
        cid = customer(c)
        pay(c, fake, cid, status="partially_paid", pay_amount=10.00706448, actually_paid=10)
        s1 = sub_row(cid)
        pay(c, fake, cid, status="finished", pay_amount=10.00706448, actually_paid=10.00706448, issue_row=False)
        assert sub_row(cid)[:3] == s1[:3]
