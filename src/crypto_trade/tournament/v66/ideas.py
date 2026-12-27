"""One idea per team (PLAN.md, "Field"). A team reads only its own."""

IDEAS = {
    "market_trend": (
        "Be long or short the whole market. Decide each week from the market's own movement "
        "whether to hold all coins, short all coins, or stay in cash, and how much. The edge "
        "must come from being right about the direction and from being out when there is none, "
        "not from picking coins. Look at several horizons, at how orderly a move is, and at how "
        "a trend ends."
    ),
    "market_crowd": (
        "Be long or short the whole market, but not because of its trend. Read the crowd: how "
        "many coins rise, how strongly buyers or sellers are in a hurry (taker volume), how "
        "closely all coins move together, how volume spreads from big to small coins, how "
        "spread out returns are. Find states after which the whole market tends to rise or "
        "fall."
    ),
    "coin_age": (
        "A coin's age. How do coins behave in their first weeks in the list, months after "
        "listing, and as old coins? Think of early owners who sell, attention that fades, coins "
        "that fall out of the list. The first bars of a coin and its past weeks in the list "
        "tell its age."
    ),
    "forced_trades": (
        "The aftermath of forced trades. Liquidations push prices too far within hours and "
        "leave traces: long wicks, extreme volume, one-sided taker flow. Find what happens to "
        "such coins in the week after, separately for forced selling and forced buying, and "
        "when it is a warning and not a chance."
    ),
    "late_followers": (
        "Late followers. Some coins react to Bitcoin, Ether, or leading coins with a delay of "
        "hours or days. Measure who leads and who follows from past data only, and trade the "
        "followers that have not moved yet. Remember that you trade once a week, three hours "
        "after deciding."
    ),
    "clock": (
        "Clock patterns. Trading goes on all day and all week, but people do not: Asian, "
        "European and American hours, weekends, funding hours. Split each coin's returns by "
        "hour or weekday. Who earns its return when others sleep, whose weekend move is "
        "reversed, and does it repeat well enough to choose coins for the coming week?"
    ),
    "lottery": (
        "Lottery coins. People overpay for coins that recently jumped or that swing wildly, and "
        "neglect calm ones. Define lottery-like behaviour well (largest daily gains, asymmetry, "
        "volatility of its own part, not the market's), go against it, and survive the rallies "
        "in which lottery coins win."
    ),
    "attention": (
        "Attention. Unusual volume or number of trades says that people look at a coin. What "
        "follows when it comes with a price rise, a fall, or no move at all? Look at the size "
        "of an average trade as well: small trades are the crowd, large ones are not."
    ),
    "close_relatives": (
        "Close relatives. Coins move in groups. Find each coin's relatives from past returns "
        "only, and trade the return after a coin has drifted away from them for no visible "
        "reason. Decide when a gap is an accident that closes and when it is news that does "
        "not."
    ),
    "trapped_holders": (
        "Trapped holders. Estimate at which prices today's holders bought, from past volume at "
        "each price and how fast it changes hands. Holders far under water sell into every "
        "rise, holders with large gains behave differently. Trade the distance between the "
        "price and the holders' average price, and how it is spread out."
    ),
    "machine_learning": (
        "One machine-learning model. Build many simple features per coin, all relative to the "
        "other coins of the same week, and learn next week's relative return with a strongly "
        "restrained model, trained inside decide() on past weeks only and refreshed a few times "
        "a year. The model must earn something that following trends does not: consider "
        "teaching it on returns with the trend part removed."
    ),
    "free_choice": (
        "Your own idea, one that does not appear on the usual lists: not trend or momentum, not "
        "funding, not low volatility, not lottery coins, not volume shocks, not reversal after "
        "crashes, not pairs, not coin age, not the time of day. Look at the data for a "
        "mechanism: who has to trade, why, and who pays for it?"
    ),
}
