WEIGHTS={"sweep":20,"reclaim":15,"structure":15,"rsi":10,"macd":10,"ema":10,"vwap":5,"adx_di":5,"volume":5,"volatility":5}

def score_setup(evidence):
    parts={k:max(0,min(v,float(evidence.get(k,0)))) for k,v in WEIGHTS.items()}
    return round(sum(parts.values())),parts


ENGINE_A_WEIGHTS={
    "sweep":20,"reclaim":15,"structure":15,"ema":10,"vwap":10,
    "rsi":10,"adx_di":8,"rvol":7,"volatility":5,
}

def score_engine_a(evidence):
    """Engine A's dedicated 100-point model; MACD is intentionally excluded."""
    parts={k:max(0.0,min(weight,float(evidence.get(k,0))))
           for k,weight in ENGINE_A_WEIGHTS.items()}
    return round(sum(parts.values())),parts


def classify(score):
    return "REJECT" if score<65 else "WATCH" if score<75 else "CONFIRMED" if score<85 else "HIGH_PRIORITY"


def classify_engine_a(score):
    """Selective Engine A thresholds from the strategy blueprint; validate OOS."""
    return "REJECT" if score < 70 else "WATCH" if score < 80 else "CONFIRMED" if score < 90 else "HIGH_PRIORITY"


# Preserve the previously specified Bot B 10-point model, isolated from the new 100-point engines.
BOT_B_WEIGHTS={"ema":2.0,"vwap":1.5,"adx_di":1.5,"macd":2.0,"regime":2.0,"timing":1.0}
def score_legacy_bot_b(e):
    return round(sum(min(BOT_B_WEIGHTS[k],max(0,float(e.get(k,0)))) for k in BOT_B_WEIGHTS),2)


def minimum_engine_score(engine, configured_score):
    """Group 4 uses the specification's B-grade 65-point candidate floor."""
    configured = int(configured_score)
    name = str(engine).upper()
    if name in {"A", "B"}:
        return max(configured, 80)
    if name in {"4A", "4B"}:
        return max(configured, 65)
    return configured


ENGINE_B_WEIGHTS = {
    "trend_15m": 15, "structure_hold": 15, "breakout_quality": 15,
    "retest_quality": 15, "ema_alignment": 8, "vwap_alignment": 8,
    "adx_di": 8, "macd_momentum": 6, "rsi_momentum": 5, "relative_volume": 5,
}

def score_engine_b(evidence):
    """Engine B's dedicated 100-point momentum continuation score."""
    parts = {
        key: max(0.0, min(float(weight), float(evidence.get(key, 0))))
        for key, weight in ENGINE_B_WEIGHTS.items()
    }
    return round(sum(parts.values())), parts
