# Stop moves and cancels: what the journal says and how a cancel is read back

## One line per attempted stop move
Every stop move that is attempted (the trailing stop, the profit lock, the take-profit layer: all go through `lifecycle.move_stop`) writes ONE journal line:

`stop_move trade=<8 characters> old=<stop> new=<stop> result=success|failure reason=<trailing_stop|profit_lock|take_profit> kind=<stop kind>` for a success, and
`stop_move trade=<8 characters> old=<stop> new=<stop> result=failure reason=<...> error_class=<class> code=<Binance code or None>` for a failure.

For a move that tried a closePosition stop and then a reduceOnly stop, the class and code are those of the LAST refusal (the reduceOnly one). Nothing else of the exception is written: no message, request, key or signature, and never the full trade id. A move that is not attempted (a worse stop, a stop on the wrong side of the price, the back-off after a failure) writes no line. The older, longer warning for a failed move is unchanged. A review counts the moves with `grep "stop_move trade="`.

## Reading a cancelled stop back
Binance sometimes keeps reporting a cancelled protective stop as resting for a moment (journal, 27, 29 and 30 November: "protective order still reads as resting after cancel", then ProtectionStillOpen). `venue.cancel_protection` now cancels, then reads the order up to 3 times, 0.7 seconds apart (1.4 seconds in all), and raises ProtectionStillOpen only if it still reads as resting on the third. The Futures rule is unchanged: a stop that still reads as resting while the position is flat counts as gone and is cleared at the close.

## The second closePosition stop (-4130)
Binance refuses a second closePosition stop in the same direction with code -4130 ("An open stop or take profit order with GTE and closePosition in the direction is existing."). `move_stop` then places a reduceOnly stop sized from the exchange's own position, reads it back resting, records it and only then cancels the old one. If the old one cannot be cancelled, both rest (safe) and the close clears them. Tests: `tests/test_cancel_readback_and_stop_move_journal.py` and `tests/test_stop_move_second_stop.py`.
