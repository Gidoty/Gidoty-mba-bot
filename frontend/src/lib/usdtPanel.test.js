import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { CHECK_COOLDOWN_SECONDS, EXPIRED_TITLE, GO_TO_BOT_LABEL, NEW_INVOICE_LABEL, NEW_INVOICE_NOTE, NOT_RECEIVED_TEXT, WAITING_HINT, REDIRECT_SECONDS, SENT_LABEL, SUPPORT_LABEL, assetBox, checkErrorMessage, checkMessage, clockOffsetMs, panelView, receivedUsdt, shouldResume, startRedirect, supportUrl, underpaidText, POLL_SECONDS } from "./usdtPanel.js";

const NOW = Date.parse("2026-11-27T12:00:00Z");
const USDT_BSC = { code: "usdtbsc", known: true, asset: "USDT", network: "the BSC network (BEP20)", network_short: "BSC (BEP20)", examples: "BNB, USDT on Tron or USDT on Ethereum", label: "USDT on BSC (BEP20)" };
const inv = (over = {}) => ({ reference: "mbacrypto_abc", price_usd: "10.00", pay_coin: USDT_BSC, pay_amount: null, issued_at: "2026-11-27T11:50:00Z", stage: "waiting", short_usd: null, detected_at: null, detected_after_expiry: false, ...over });
const status = (over = {}, top = {}) => ({ mode: "enforce", server_time: "2026-11-27T12:00:00Z", invoice: inv(over), ...top });
const src = (p) => readFileSync(new URL(p, import.meta.url), "utf8");

test("the poll is every 10 seconds", () => {
  assert.equal(POLL_SECONDS, 10);
});

test("waiting: plain words and nothing that counts time", () => {
  const v = panelView(status());
  assert.equal(v.headline, "Waiting for your transfer");
  assert.equal("countdown" in v || "secondsLeft" in v, false);
});

test("a stage never depends on the clock: an old waiting invoice is still just waiting until the provider says otherwise", () => {
  const v = panelView(status({ issued_at: "2020-01-01T00:00:00Z" }));
  assert.equal(v.headline, "Waiting for your transfer");
  assert.equal(v.showNewInvoice, true);
});

test("waiting: the hint under the waiting text, word for word, only while the check button shows", () => {
  const on = (over = {}) => panelView(status(over, { check_available: true }));
  assert.equal(on().hint, 'Already sent it? Press "I have made the payment" and we check with the payment provider now.');
  assert.equal(WAITING_HINT, on().hint);
  assert.ok(WAITING_HINT.includes(`"${SENT_LABEL}"`), "the hint names the button by its label");
  assert.equal(panelView(status({}, { check_available: false })).hint, null, "no check button, no hint");
  assert.equal(panelView(status()).hint, null, "no check_available in the answer, no hint");
  for (const stage of ["confirming", "confirmed", "underpaid", "expired", "failed", "refunded", "wrong_coin"]) assert.equal(on({ stage }).hint, null, stage);
  assert.equal(on({ detected_after_expiry: true, stage: "confirming" }).hint, null);
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("view.hint") && panel.indexOf("view.detail") < panel.indexOf("view.hint"), "printed under the waiting text");
});

test("waiting: the new-invoice button with its line under it, word for word", () => {
  const v = panelView(status());
  assert.equal(v.showNewInvoice, true);
  assert.equal(NEW_INVOICE_LABEL, "Create a new invoice");
  assert.equal(v.newInvoiceNote, "Only create a new invoice if you have not sent anything to this one.");
  assert.equal(NEW_INVOICE_NOTE, v.newInvoiceNote);
  for (const stage of ["confirming", "confirmed", "underpaid"]) assert.equal(panelView(status({ stage })).newInvoiceNote, null, stage);
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("view.newInvoiceNote"), "the line is printed under the button");
  assert.ok(panel.includes("newInvoiceError") && !/!== 409|=== 409/.test(panel), "the server's message for the limit of 3 unpaid invoices (a 409) is shown as it arrives");
});

test("expired comes only from the provider's own expired status, with a new-invoice button", () => {
  const v = panelView(status({ stage: "expired" }));
  assert.equal(v.headline, EXPIRED_TITLE);
  assert.equal(v.showNewInvoice, true);
  assert.equal(v.assetBox, null); // nothing tells the customer to pay an expired invoice
});

test("transfer seen: confirming; confirmed: done", () => {
  assert.equal(panelView(status({ stage: "confirming" })).headline, "Transfer seen, confirming");
  const done = panelView(status({ stage: "confirmed" }));
  assert.equal(done.headline, "Payment successful");
  assert.equal(done.detail, "Your payment is confirmed and your subscription is active. We are taking you to the bot now.");
  assert.equal(GO_TO_BOT_LABEL, "Go to the bot");
  assert.equal(done.showGoToBot, true);
  assert.equal(done.terminal, true);
  assert.equal(done.showNewInvoice, false);
  assert.equal(done.assetBox, null);
});

test("underpaid: two sentences, the received amount only when it is known, the reference and the support button, nothing to top up or pay", () => {
  const known = panelView(status({ stage: "underpaid", short_usd: "2.50" }));
  assert.equal(known.headline, "Payment not completed");
  assert.equal(known.detail, "You did not pay up to the 10.00 USDT price, so your subscription was not started. Please contact support and quote the reference below. We received 7.50 USDT.");
  const unknown = panelView(status({ stage: "underpaid" }));
  assert.equal(unknown.headline, "Payment not completed");
  assert.equal(unknown.detail, "You did not pay up to the 10.00 USDT price, so your subscription was not started. Please contact support and quote the reference below.");
  for (const v of [known, unknown]) {
    assert.equal(v.showReference, true);
    assert.equal(v.reference, "mbacrypto_abc");
    assert.equal(v.showSupport, true);
    assert.equal(v.showNewInvoice, false);
    assert.equal(v.showSent, false);
    assert.equal(v.assetBox, null);
    assert.ok(!/top it up|short by|same payment address|new invoice/i.test(v.detail));
  }
  assert.equal(SUPPORT_LABEL, "Contact support");
  assert.equal(panelView(status({ stage: "underpaid", short_usd: "2.50" }, { check_available: true })).showSent, false, "no check button on this screen");
});

test("the received amount is worked out in cents", () => {
  assert.equal(receivedUsdt("10.00", "2.50"), "7.50");
  assert.equal(receivedUsdt("10.00", "0.01"), "9.99");
  assert.equal(receivedUsdt("10.00", "0.30"), "9.70");
  assert.equal(receivedUsdt("10.00", "10.00"), "0.00");
  assert.equal(receivedUsdt("10.00", null), null);
  assert.equal(receivedUsdt(null, "2.50"), null);
  assert.equal(receivedUsdt("10.00", "12.00"), null);
  assert.equal(receivedUsdt("10.00", "abc"), null);
  assert.equal(underpaidText(null, null), "You did not pay up to the price, so your subscription was not started. Please contact support and quote the reference below.");
});

test("the support button uses the support WhatsApp number the site already has, with the reference in the message", () => {
  const url = supportUrl("mbacrypto_abc");
  assert.ok(url.startsWith("https://wa.me/2348124228730?text="));
  assert.ok(decodeURIComponent(url).endsWith("Reference: mbacrypto_abc"));
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("supportUrl(view.reference)") && panel.includes("SUPPORT_LABEL"));
});

test("a transfer seen after the PROVIDER reported the payment expired shows the reference for support; our own age never does", () => {
  const late = panelView(status({ stage: "confirming", detected_after_expiry: true }));
  assert.equal(late.headline, "A payment was detected after this invoice expired");
  assert.equal(late.showReference, true);
  assert.equal(late.reference, "mbacrypto_abc");
  assert.equal(panelView(status({ stage: "confirmed", detected_after_expiry: true })).headline, "Payment successful");
  assert.equal(panelView(status({ stage: "confirming", issued_at: "2020-01-01T00:00:00Z" })).headline, "Transfer seen, confirming");
});

test("a payment in another coin or network shows the exact message with the reference and nothing that could take another payment", () => {
  const v = panelView(status({ stage: "wrong_coin" }));
  assert.equal(v.headline, "Wrong coin or network");
  assert.equal(v.detail, "We received a payment in a different coin or network. It was not credited automatically. Contact support and quote reference mbacrypto_abc.");
  assert.equal(v.showNewInvoice, false);
  assert.equal(v.assetBox, null);
});

test("failed and refunded say so and keep the reference", () => {
  assert.equal(panelView(status({ stage: "failed" })).showNewInvoice, true);
  assert.equal(panelView(status({ stage: "refunded" })).showReference, true);
});

test("the check button shows while waiting and after expiry, only when the server can check, and never while confirming or once confirmed", () => {
  const on = (over) => panelView(status(over, { check_available: true }));
  assert.equal(panelView(status({}, { check_available: false })).showSent, false);
  for (const stage of ["waiting", "expired"]) assert.equal(on({ stage }).showSent, true, stage);
  for (const stage of ["confirming", "confirmed", "underpaid", "failed", "refunded", "wrong_coin"]) assert.equal(on({ stage }).showSent, false, stage);
});

test("the answers to the check button are shown in plain words", () => {
  const invoice = { price_usd: "10.00", short_usd: null };
  assert.equal(checkMessage({ stage: "underpaid", short_usd: "4.00", text: "x" }, invoice), "You did not pay up to the 10.00 USDT price, so your subscription was not started. Please contact support and quote the reference below. We received 6.00 USDT.");
  assert.equal(checkMessage({ stage: "underpaid", short_usd: null, text: "x" }, invoice), "You did not pay up to the 10.00 USDT price, so your subscription was not started. Please contact support and quote the reference below.");
  assert.ok(!/short by/.test(checkMessage({ stage: "underpaid", short_usd: "4.00" }, invoice)));
  assert.equal(checkMessage({ stage: "no_payment_seen", text: "server text" }), "We have not received your payment yet. A transfer can take a few minutes to appear. Press the button again in a minute.");
  assert.equal(NOT_RECEIVED_TEXT, checkMessage({ stage: "no_payment_seen" }));
  assert.equal(SENT_LABEL, "I have made the payment");
  assert.equal(checkMessage({ stage: "waiting", text: "Waiting for your transfer." }), "Waiting for your transfer.");
  assert.equal(checkMessage(null), "");
  assert.equal(CHECK_COOLDOWN_SECONDS, 15);
  assert.match(checkErrorMessage(429), /wait a few seconds/);
  assert.match(checkErrorMessage(404), /not available/);
  assert.match(checkErrorMessage(503, "We could not ask the payment provider just now."), /provider/);
});

test("the panel calls the check route once, as a POST, and waits after it", () => {
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("SENT_LABEL") && panel.split('api.post("/billing/crypto/check"').length - 1 === 1);
  assert.equal(panel.split("setCooldownUntil(Date.now() + CHECK_COOLDOWN_SECONDS * 1000)").length - 1, 2, "the button waits after a check and after a 429");
});

test("no invoice, no panel", () => {
  assert.equal(panelView({ invoice: null }), null);
  assert.equal(panelView(null), null);
});

// ---- the box that says what to pay
test("the box names the coin and network in one bold line, the exact amount when we have it, and the warning, word for word", () => {
  const box = assetBox(inv({ pay_amount: "9.954" }));
  assert.equal(box.heading, "Pay with USDT on the BSC network (BEP20)");
  assert.equal(box.amount, "Amount: 9.954 USDT");
  assert.equal(box.warning, "Send only USDT on the BSC (BEP20) network. Send the amount shown on the payment page, or more. Make sure you send at least 10.00 USDT. A payment below 10.00 USDT is not credited. If your exchange takes a withdrawal fee out of the amount, add the fee so that the full amount arrives. Any other coin or network, for example BNB, USDT on Tron or USDT on Ethereum, is not credited automatically and may be lost.");
  assert.equal(box.warning.split("10.00").length - 1, 2, "the minimum is said once (two mentions in the one sentence pair), not again elsewhere");
});

test("with no exact amount the box shows the price in USD and says where the exact amount is", () => {
  const box = assetBox(inv());
  assert.equal(box.amount, "Price: USD 10.00. The exact amount in USDT is shown on the payment page.");
});

test("the coin and network come from the setting: another configured coin gives other words, and an unknown code is shown as the bare code", () => {
  const trc = { code: "usdttrc20", known: true, asset: "USDT", network: "the Tron network (TRC20)", network_short: "Tron (TRC20)", examples: "BNB or USDT on Ethereum", label: "USDT on Tron (TRC20)" };
  const box = assetBox(inv({ pay_coin: trc, pay_amount: "10.01" }));
  assert.equal(box.heading, "Pay with USDT on the Tron network (TRC20)");
  assert.match(box.warning, /^Send only USDT on the Tron \(TRC20\) network\. Send the amount shown on the payment page, or more\. Make sure you send at least 10\.00 USDT\. A payment below 10\.00 USDT is not credited\. If your exchange takes a withdrawal fee out of the amount, add the fee so that the full amount arrives\. Any other coin or network, for example BNB or USDT on Ethereum,/);
  assert.ok(!box.warning.includes("BSC"));
  const unknown = assetBox(inv({ pay_coin: { code: "xyz", known: false, asset: "XYZ", network: null, network_short: null, examples: null, label: "XYZ" } }));
  assert.equal(unknown.heading, "Pay with XYZ");
  assert.match(unknown.warning, /^Send only XYZ, exactly as the payment page shows\./);
  assert.match(unknown.warning, /or more\. Make sure you send at least 10\.00 XYZ\. A payment below 10\.00 XYZ is not credited\. If your exchange takes a withdrawal fee out of the amount, add the fee so that the full amount arrives\./);
  const noPrice = assetBox(inv({ price_usd: null }));   // no price: the old wording, no number, and no minimum sentence
  assert.equal(noPrice.warning, "Send only USDT on the BSC (BEP20) network. Send the amount shown on the payment page, or more. Anything below the price is not credited. If your exchange takes a withdrawal fee out of the amount, add the fee so that the full amount arrives. Any other coin or network, for example BNB, USDT on Tron or USDT on Ethereum, is not credited automatically and may be lost.");
  assert.ok(!noPrice.warning.includes("Make sure you send at least"));
  assert.ok(assetBox(inv({ price_usd: "12.50" })).warning.includes("at least 12.50 USDT"), "the number comes from the invoice, never a constant");
  assert.equal(assetBox(inv({ pay_coin: null })), null);
});

test("the box is shown while a transfer is expected or on its way and is gone once confirmed", () => {
  for (const stage of ["waiting", "confirming"]) assert.ok(panelView(status({ stage })).assetBox, stage);
  for (const stage of ["confirmed", "underpaid", "expired", "failed", "refunded", "wrong_coin"]) assert.equal(panelView(status({ stage })).assetBox, null, stage);
});

test("the panel prints the box with the warning token and is not behind an info icon", () => {
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("view.assetBox.heading") && panel.includes("view.assetBox.warning") && panel.includes("view.assetBox.amount"));
  assert.ok(/border-warn/.test(panel) && /bg-warn-soft/.test(panel) && /text-fg/.test(panel));
  assert.ok(/text-xl[^"]*font-bold|font-bold[^"]*text-xl/.test(panel), "the line is bold and large");
  assert.ok(panel.includes("{view.assetBox && ("), "the box is rendered whenever the view has one");
  assert.ok(!panel.includes("InfoHelp") && !panel.includes("HelpTip"));
  assert.ok(panel.indexOf("view.assetBox.heading") < panel.indexOf("Open the payment page"), "the box sits above the Open the payment page button");
});

// ---- a panel opens again after a reload only while a payment is under way
test("a panel opens by itself after a reload: unfinished invoices of the last day, a payment found after the provider's expiry, and a wrong-coin payment", () => {
  assert.equal(shouldResume(status(), NOW), true);
  assert.equal(shouldResume(status({ issued_at: "2026-11-26T10:00:00Z" }), NOW), false); // more than a day old and never paid
  assert.equal(shouldResume(status({ stage: "confirming", issued_at: "2026-11-20T10:00:00Z" }), NOW), false);
  assert.equal(shouldResume(status({ stage: "confirmed" }), NOW), false);
  assert.equal(shouldResume(status({ stage: "expired" }), NOW), false);
  assert.equal(shouldResume(status({ stage: "expired", detected_after_expiry: true }), NOW), true);
  assert.equal(shouldResume(status({ stage: "wrong_coin", issued_at: "2026-11-01T10:00:00Z" }), NOW), true);
  assert.equal(shouldResume({ invoice: null }, NOW), false);
  assert.equal(clockOffsetMs("2026-11-27T12:00:00Z", NOW + 3_600_000), -3_600_000);
  assert.equal(clockOffsetMs("garbage", NOW), 0);
});

test("the panel has no clock of its own: no countdown, no timer, no end time", () => {
  const panel = src("../components/UsdtPanel.jsx");
  const lib = src("./usdtPanel.js");
  const code = (panel + lib).replace(/^\s*\/\/.*$/gm, "").replace(/ \/\/ .*$/gm, ""); // the code without its comments
  assert.ok(!/countdown|Time left|useNow|window_ends_at|window_minutes|remainingSeconds|secondsLeft/i.test(code), "no countdown code");
  assert.ok(!/1200|20 \* 60/.test(panel));
  assert.equal(panel.split('api.get("/billing/crypto/status")').length - 1, 2, "the poll and the resume check read our own status route");
  assert.ok(!/api\.get\(\s*["'](?!\/billing\/crypto\/status)/.test(panel), "only our own status route is read");
  assert.equal(panel.split("setInterval(").length - 1, 1, "the only timer is the status poll");
});

test("the USDT button opens the panel instead of leaving the page", () => {
  const buttons = src("../components/SubscribeCard.jsx");
  assert.ok(buttons.includes("UsdtPanel"));
  assert.ok(buttons.includes('c.kind === "crypto"'));
});

// ---- the move to the bot after a confirmed payment
test("a confirmed payment moves to the bot after 5 seconds, and the timer can be cleared", () => {
  assert.equal(REDIRECT_SECONDS, 5);
  const calls = [];
  const timers = { set: (fn, ms) => { calls.push(["set", ms]); return 7; }, clear: (id) => calls.push(["clear", id]) };
  let moved = 0;
  const cancel = startRedirect(() => { moved += 1; }, REDIRECT_SECONDS, timers);
  assert.deepEqual(calls, [["set", 5000]]);
  cancel();
  assert.deepEqual(calls, [["set", 5000], ["clear", 7]]);
  assert.equal(moved, 0);
});

test("the panel starts the move only for a confirmed payment, clears the timer on unmount and on the button, refreshes the subscription state and opens Home", () => {
  const panel = src("../components/UsdtPanel.jsx");
  assert.ok(panel.includes("startRedirect(goToBot)") && panel.includes("if (!confirmed) return undefined;"), "the timer starts only when confirmed");
  assert.ok(/return \(\) => \{\s*if \(cancelMove\.current\) cancelMove\.current\(\);\s*\};/.test(panel), "the effect's cleanup clears the timer when the panel goes away");
  assert.ok(/async function goToBot\(\) \{[\s\S]*cancelMove\.current\(\)[\s\S]*onCustomerChanged\(\)[\s\S]*reloadAccount\(\)[\s\S]*navigate\(HOME_ROUTE\)/.test(panel), "the button clears the timer first, then refreshes the customer and the account, then opens Home");
  assert.ok(panel.includes("onClick={goToBot}") && panel.includes("GO_TO_BOT_LABEL"));
  assert.ok(panel.includes("moving.current"), "pressing the button and the timer can not both move");
});
