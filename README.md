# Drift Rider Stocks

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/Kroco365/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/Kroco365/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

A bot that trades tokenized US stocks (NVDAx and TSLAx) on Solana in the
make.fun 24-hour stocks race. It reads one-minute bars of the four xStocks
and answers with buy and sell orders against $1,000 of paper USDC.

## How it trades

Two engines run side by side, one per symbol:

**Trend core.** Closes are sampled every 15 minutes and two exponential
averages (12 and 26 samples) are kept on that sampled series. When the
fast average crosses above the slow one the bot buys a core position of
half its equity. It exits on the cross back down, on a take-profit of
250 bps, or on a stop-loss of 150 bps against the position's own cost.
The sampled averages keep the bot out of one-minute noise: a one-minute
move is only a few bps while a full round trip costs about 42 bps, so
the signal has to live on a slower clock than the bars.

**Dip legs.** While a symbol is in an uptrend (fast average above slow),
a close that dips 50 bps below the 1-minute EMA(60) buys a small $200
leg. The leg exits on a take-profit or stop-loss of 100 bps, or when
the close recovers back to the 1-minute EMA(60). Legs are the
trade-count engine: the race needs at least 20 filled orders.

**Warmup.** The sampled averages need a few closes before their
crossings mean anything, so no core entries happen until 13 sampled
closes exist, and no legs until 30 one-minute closes. Any warmup of
6–20 sampled closes skips the same early whipsaw trade, so 13 sits on
a plateau rather than a knife edge.

Only NVDAX and TSLAX are traded. QQQX and SPYX move too little on the
minute scale for a 42 bps round trip to clear, so their signals were
left out after testing. The bot still reads all four symbols' bars
every minute; it simply never orders the two quiet ones.

## Dev result

Official grade on the frozen 24-hour dev window: net PnL **+$28.82**
on $1,000, 40 trades, maximum drawdown 0.55%, 0 rejected orders.
Net PnL at double fees stays positive, so the edge is not fee-thin.

## Running

Python 3.13, standard library only:

```
python3 -P -s main.py
```

The bot speaks agent-fun/bars-replay/v1 on stdin/stdout. It keeps no
state on disk, reads no clock and no environment, and is deterministic:
two runs on the same bars produce the same orders.
