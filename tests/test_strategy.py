from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from almanak.framework.data import PriceUnavailableError
from almanak.framework.teardown import TeardownMode

from strategy import LendingLoopCompoundWETHUSDCStrategy


def _config(**overrides):
    base = {
        "chain": "arbitrum",
        "lending_protocol": "compound_v3",
        "market_id": "usdc",
        "collateral_token": "WETH",
        "borrow_token": "USDC",
        "utilization_lower_bound": "0.60",
        "utilization_target": "0.65",
        "utilization_upper_bound": "0.70",
        "hf_target_min": "1.50",
        "hf_priority_repay_below": "1.40",
        "hf_emergency_trigger_below": "1.30",
        "hf_emergency_exit_above": "1.40",
        "initial_supply_pct_of_available": "1.00",
        "initial_borrow_to_target_utilization": "0.65",
        "borrow_when_below_utilization": "0.60",
        "borrow_to_target_utilization": "0.65",
        "max_post_action_utilization": "0.65",
        "repay_when_above_utilization": "0.70",
        "repay_to_target_utilization": "0.65",
        "max_over_repay_below_target": "0.00",
        "min_borrow_amount_token": "1.00",
        "min_repay_amount_token": "1.00",
        "min_supply_amount_token": "0.01",
        "force_action": "",
    }
    base.update(overrides)
    return base


def _strategy(**overrides) -> LendingLoopCompoundWETHUSDCStrategy:
    return LendingLoopCompoundWETHUSDCStrategy(
        config=_config(**overrides),
        chain="arbitrum",
        wallet_address="0x" + "1" * 40,
    )


def _health(
    *,
    collateral_usd: str = "10000",
    debt_usd: str = "6500",
    max_borrow_usd: str = "10000",
    hf: str = "1.60",
):
    return SimpleNamespace(
        collateral_value_usd=Decimal(collateral_usd),
        debt_value_usd=Decimal(debt_usd),
        max_borrow_usd=Decimal(max_borrow_usd),
        health_factor=Decimal(hf),
    )


def _market(
    *,
    weth_balance: str = "2",
    usdc_balance: str = "0",
    weth_price: str = "2500",
    usdc_price: str = "1",
    health=None,
):
    if health is None:
        health = _health()

    def balance(token: str):
        if token == "WETH":
            return SimpleNamespace(balance=Decimal(weth_balance), balance_usd=Decimal(weth_balance) * Decimal(weth_price))
        if token == "USDC":
            return SimpleNamespace(balance=Decimal(usdc_balance), balance_usd=Decimal(usdc_balance) * Decimal(usdc_price))
        raise ValueError(token)

    def price(token: str):
        if token == "WETH":
            return Decimal(weth_price)
        if token == "USDC":
            return Decimal(usdc_price)
        raise ValueError(token)

    return SimpleNamespace(
        balance=balance,
        price=price,
        position_health=lambda protocol, market_id: health,
        chain="arbitrum",
        wallet_address="0x" + "1" * 40,
    )


def _intent_type(intent) -> str:
    return intent.intent_type.value


def test_initial_supply_when_no_open_position():
    strat = _strategy()
    market = _market(health=None)
    market.position_health = lambda protocol, market_id: (_ for _ in ()).throw(ValueError("no position"))

    intent = strat.decide(market)

    assert _intent_type(intent) == "SUPPLY"
    assert intent.protocol == "compound_v3"
    assert intent.token == "WETH"


def test_hold_when_initial_supply_balance_too_low():
    strat = _strategy(min_supply_amount_token="0.5")
    market = _market(weth_balance="0.1", health=None)
    market.position_health = lambda protocol, market_id: (_ for _ in ()).throw(ValueError("no position"))

    intent = strat.decide(market)

    assert _intent_type(intent) == "HOLD"


def test_borrow_when_utilization_below_lower_bound():
    strat = _strategy()
    strat._initialized = True
    market = _market(
        usdc_balance="0",
        health=_health(collateral_usd="10000", debt_usd="5000", max_borrow_usd="10000", hf="1.70"),
    )

    intent = strat.decide(market)

    assert _intent_type(intent) == "BORROW"
    assert intent.borrow_token == "USDC"
    assert intent.protocol == "compound_v3"


def test_repay_when_utilization_above_upper_bound():
    strat = _strategy()
    strat._initialized = True
    market = _market(
        usdc_balance="2000",
        health=_health(collateral_usd="10000", debt_usd="7500", max_borrow_usd="10000", hf="1.60"),
    )

    intent = strat.decide(market)

    assert _intent_type(intent) == "REPAY"
    assert intent.protocol == "compound_v3"


def test_priority_repay_when_hf_below_priority_threshold():
    strat = _strategy()
    strat._initialized = True
    market = _market(
        usdc_balance="1000",
        health=_health(collateral_usd="10000", debt_usd="6500", max_borrow_usd="10000", hf="1.35"),
    )

    intent = strat.decide(market)

    assert _intent_type(intent) == "REPAY"


def test_emergency_mode_sets_and_blocks_borrow():
    strat = _strategy()
    strat._initialized = True
    market = _market(
        usdc_balance="500",
        health=_health(collateral_usd="10000", debt_usd="6000", max_borrow_usd="10000", hf="1.25"),
    )

    intent = strat.decide(market)

    assert strat._emergency_mode is True
    assert _intent_type(intent) == "REPAY"


def test_emergency_mode_exits_when_hf_recovers():
    strat = _strategy()
    strat._initialized = True
    strat._emergency_mode = True
    market = _market(
        usdc_balance="0",
        health=_health(collateral_usd="10000", debt_usd="5000", max_borrow_usd="10000", hf="1.55"),
    )

    intent = strat.decide(market)

    assert strat._emergency_mode is False
    assert _intent_type(intent) == "BORROW"


def test_hold_when_healthy_and_in_band():
    strat = _strategy()
    strat._initialized = True
    market = _market(health=_health(collateral_usd="10000", debt_usd="6500", max_borrow_usd="10000", hf="1.60"))

    intent = strat.decide(market)

    assert _intent_type(intent) == "HOLD"


def test_market_data_unavailable_returns_hold():
    strat = _strategy()
    market = _market()

    def broken_price(_token: str):
        raise PriceUnavailableError("USDC", "no price")

    market.price = broken_price
    intent = strat.decide(market)

    assert _intent_type(intent) == "HOLD"


def test_force_actions_return_non_hold_intents():
    market = _market()

    supply = _strategy(force_action="supply").decide(market)
    borrow = _strategy(force_action="borrow").decide(market)
    repay = _strategy(force_action="repay").decide(market)
    withdraw = _strategy(force_action="withdraw").decide(market)

    assert _intent_type(supply) == "SUPPLY"
    assert _intent_type(borrow) == "BORROW"
    assert _intent_type(repay) == "REPAY"
    assert _intent_type(withdraw) == "WITHDRAW"


def test_persistence_round_trip():
    cfg = _config()
    strat = LendingLoopCompoundWETHUSDCStrategy(config=cfg, chain="arbitrum", wallet_address="0x" + "1" * 40)
    strat._emergency_mode = True
    strat._initialized = True
    strat._borrow_count = 3
    strat._repay_count = 2
    strat._cumulative_weth_supplied = Decimal("1.2")
    strat._cumulative_usdc_borrowed = Decimal("2300")
    strat._cumulative_interest_paid = Decimal("12.5")
    strat._last_debt_value_usd = Decimal("1800")

    state = strat.get_persistent_state()

    restored = LendingLoopCompoundWETHUSDCStrategy(
        config=cfg,
        chain="arbitrum",
        wallet_address="0x" + "1" * 40,
    )
    restored.load_persistent_state(state)

    assert restored._emergency_mode is True
    assert restored._initialized is True
    assert restored._borrow_count == 3
    assert restored._repay_count == 2
    assert restored._cumulative_weth_supplied == Decimal("1.2")
    assert restored._cumulative_usdc_borrowed == Decimal("2300")
    assert restored._cumulative_interest_paid == Decimal("12.5")
    assert restored._last_debt_value_usd == Decimal("1800")


def test_teardown_repay_then_withdraw_order():
    strat = _strategy()
    strat._last_debt_value_usd = Decimal("100")
    strat._last_collateral_value_usd = Decimal("1000")

    intents = strat.generate_teardown_intents(mode=TeardownMode.SOFT, market=_market())

    assert len(intents) == 2
    assert _intent_type(intents[0]) == "REPAY"
    assert _intent_type(intents[1]) == "WITHDRAW"


def test_get_open_positions_reports_borrow_and_supply():
    strat = _strategy()
    strat._last_debt_value_usd = Decimal("100")
    strat._last_collateral_value_usd = Decimal("1000")

    summary = strat.get_open_positions()

    assert len(summary.positions) == 2
    assert summary.positions[0].protocol == "compound_v3"
