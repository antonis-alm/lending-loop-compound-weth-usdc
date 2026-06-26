"""
Lending-Loop-Compound-WETH-USDC strategy.

Compound V3 utilization-band controller on Arbitrum:
- Supply WETH collateral
- Borrow/repay USDC to maintain utilization in [0.60, 0.70] targeting 0.65
- No swaps, LP actions, leverage loops, or shorting
- HF guardrails with emergency deleveraging mode
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN
from typing import TYPE_CHECKING, Any

from almanak.framework.data import (
    BalanceUnavailableError,
    MarketSnapshotError,
    PriceUnavailableError,
)
from almanak.framework.intents import Intent
from almanak.framework.market import MarketSnapshot
from almanak.framework.strategies import IntentStrategy, almanak_strategy

if TYPE_CHECKING:
    from almanak.framework.teardown import TeardownMode, TeardownPositionSummary

logger = logging.getLogger(__name__)


@almanak_strategy(
    name="lending_loop_compound_w_e_t_h_u_s_d_c",
    description="Compound V3 WETH collateral / USDC utilization-band controller",
    version="1.0.0",
    author="Generated",
    tags=["generated", "compound_v3", "lending", "utilization-band"],
    supported_chains=["arbitrum"],
    supported_protocols=["compound_v3"],
    intent_types=["SUPPLY", "BORROW", "REPAY", "WITHDRAW", "HOLD"],
    default_chain="arbitrum",
    quote_asset="USD",
)
class LendingLoopCompoundWETHUSDCStrategy(IntentStrategy):
    """Compound V3 lending strategy with utilization and HF guardrails."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        def get_config(key: str, default: Any) -> Any:
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default)

        self.config_chain = str(get_config("chain", "arbitrum"))
        self.lending_protocol = str(get_config("lending_protocol", "compound_v3"))
        self.market_id = str(get_config("market_id", "usdc"))
        self.collateral_token = str(get_config("collateral_token", "WETH"))
        self.borrow_token = str(get_config("borrow_token", "USDC"))

        self.utilization_lower_bound = Decimal(str(get_config("utilization_lower_bound", "0.60")))
        self.utilization_target = Decimal(str(get_config("utilization_target", "0.65")))
        self.utilization_upper_bound = Decimal(str(get_config("utilization_upper_bound", "0.70")))

        self.hf_target_min = Decimal(str(get_config("hf_target_min", "1.50")))
        self.hf_priority_repay_below = Decimal(str(get_config("hf_priority_repay_below", "1.40")))
        self.hf_emergency_trigger_below = Decimal(str(get_config("hf_emergency_trigger_below", "1.30")))
        self.hf_emergency_exit_above = Decimal(str(get_config("hf_emergency_exit_above", "1.40")))

        self.initial_supply_pct_of_available = Decimal(
            str(get_config("initial_supply_pct_of_available", "1.00"))
        )
        self.initial_borrow_to_target_utilization = Decimal(
            str(get_config("initial_borrow_to_target_utilization", "0.65"))
        )

        self.borrow_when_below_utilization = Decimal(
            str(get_config("borrow_when_below_utilization", "0.60"))
        )
        self.borrow_to_target_utilization = Decimal(
            str(get_config("borrow_to_target_utilization", "0.65"))
        )
        self.max_post_action_utilization = Decimal(
            str(get_config("max_post_action_utilization", "0.65"))
        )

        self.repay_when_above_utilization = Decimal(
            str(get_config("repay_when_above_utilization", "0.70"))
        )
        self.repay_to_target_utilization = Decimal(str(get_config("repay_to_target_utilization", "0.65")))
        self.max_over_repay_below_target = Decimal(
            str(get_config("max_over_repay_below_target", "0.00"))
        )

        self.min_borrow_amount_token = Decimal(str(get_config("min_borrow_amount_token", "1.00")))
        self.min_repay_amount_token = Decimal(str(get_config("min_repay_amount_token", "1.00")))
        self.min_supply_amount_token = Decimal(str(get_config("min_supply_amount_token", "0.01")))
        self.force_action = str(get_config("force_action", "") or "").strip().lower()

        if not (Decimal("0") < self.utilization_lower_bound < self.utilization_target < self.utilization_upper_bound < Decimal("1")):
            raise ValueError("utilization bounds must satisfy 0 < lower < target < upper < 1")
        if self.config_chain != self.chain:
            raise ValueError(f"config chain {self.config_chain} does not match runtime chain {self.chain}")
        if not (self.hf_emergency_trigger_below < self.hf_priority_repay_below < self.hf_target_min):
            raise ValueError("HF thresholds must satisfy emergency_trigger < priority_repay < target_min")
        if self.hf_emergency_exit_above < self.hf_priority_repay_below:
            raise ValueError("hf_emergency_exit_above must be >= hf_priority_repay_below")

        self._emergency_mode = False
        self._initialized = False
        self._borrow_count = 0
        self._repay_count = 0
        self._cumulative_weth_supplied = Decimal("0")
        self._cumulative_usdc_borrowed = Decimal("0")
        self._cumulative_interest_paid = Decimal("0")
        self._last_collateral_value_usd = Decimal("0")
        self._last_debt_value_usd = Decimal("0")
        self._last_utilization = Decimal("0")
        self._last_health_factor = Decimal("0")
        self._last_max_borrow_capacity = Decimal("0")
        self._net_position_value = Decimal("0")
        self._last_executed_intent_type = ""

    def decide(self, market: MarketSnapshot) -> Intent | None:
        if self.force_action:
            return self._forced_intent(market)

        try:
            collateral_balance = market.balance(self.collateral_token)
            borrow_balance = market.balance(self.borrow_token)
            collateral_price = Decimal(str(market.price(self.collateral_token)))
            borrow_price = Decimal(str(market.price(self.borrow_token)))
        except (PriceUnavailableError, BalanceUnavailableError, MarketSnapshotError, ValueError, KeyError) as exc:
            return Intent.hold(reason=f"market data unavailable: {exc}")

        if collateral_price <= 0 or borrow_price <= 0:
            return Intent.hold(
                reason=f"non-positive price(s): {self.collateral_token}={collateral_price}, {self.borrow_token}={borrow_price}"
            )

        health = self._read_position_health(market)
        if health is None:
            return self._initial_supply_or_hold(collateral_balance)

        collateral_usd = Decimal(str(getattr(health, "collateral_value_usd", Decimal("0")) or Decimal("0")))
        debt_usd = Decimal(str(getattr(health, "debt_value_usd", Decimal("0")) or Decimal("0")))
        max_borrow_usd = Decimal(str(getattr(health, "max_borrow_usd", Decimal("0")) or Decimal("0")))
        hf = Decimal(str(getattr(health, "health_factor", Decimal("0")) or Decimal("0")))
        wallet_borrow = Decimal(str(getattr(borrow_balance, "balance", Decimal("0")) or Decimal("0")))

        utilization = Decimal("0")
        if max_borrow_usd > 0:
            utilization = debt_usd / max_borrow_usd

        self._update_position_metrics(
            collateral_usd=collateral_usd,
            debt_usd=debt_usd,
            max_borrow_usd=max_borrow_usd,
            utilization=utilization,
            hf=hf,
        )

        if self._emergency_mode and hf > self.hf_emergency_exit_above:
            self._emergency_mode = False

        if hf < self.hf_emergency_trigger_below:
            self._emergency_mode = True

        if self._emergency_mode:
            repay_intent = self._repay_as_much_as_possible(
                debt_usd=debt_usd,
                wallet_borrow=wallet_borrow,
                borrow_price=borrow_price,
                reason=f"emergency mode: hf={hf} < {self.hf_emergency_exit_above}",
            )
            if repay_intent is not None:
                return repay_intent
            return Intent.hold(reason="emergency mode active, no borrow token available for repay")

        if hf < self.hf_priority_repay_below:
            repay_intent = self._repay_toward_target(
                debt_usd=debt_usd,
                max_borrow_usd=max_borrow_usd,
                wallet_borrow=wallet_borrow,
                borrow_price=borrow_price,
                reason=f"priority repay: hf={hf} < {self.hf_priority_repay_below}",
                force_min_repay=True,
            )
            if repay_intent is not None:
                return repay_intent
            return Intent.hold(reason="priority repay required but borrow token balance is insufficient")

        if not self._initialized and collateral_usd <= 0:
            return self._initial_supply_or_hold(collateral_balance)

        if hf < self.hf_target_min:
            repay_intent = self._repay_toward_target(
                debt_usd=debt_usd,
                max_borrow_usd=max_borrow_usd,
                wallet_borrow=wallet_borrow,
                borrow_price=borrow_price,
                reason=f"hf below target: hf={hf} < {self.hf_target_min}",
                force_min_repay=True,
            )
            if repay_intent is not None:
                return repay_intent
            return Intent.hold(reason="HF below target but no borrow token available to repay")

        if utilization < self.borrow_when_below_utilization:
            borrow_intent = self._borrow_toward_target(
                debt_usd=debt_usd,
                max_borrow_usd=max_borrow_usd,
                borrow_price=borrow_price,
            )
            if borrow_intent is not None:
                return borrow_intent
            return Intent.hold(reason="utilization below lower bound but borrow delta is below min size")

        if utilization > self.repay_when_above_utilization:
            repay_intent = self._repay_toward_target(
                debt_usd=debt_usd,
                max_borrow_usd=max_borrow_usd,
                wallet_borrow=wallet_borrow,
                borrow_price=borrow_price,
                reason=(
                    f"repay to band: utilization={utilization:.4f} > {self.repay_when_above_utilization}"
                ),
            )
            if repay_intent is not None:
                return repay_intent
            return Intent.hold(reason="utilization above upper bound but no borrow token available to repay")

        return Intent.hold(
            reason=(
                f"healthy and in band: utilization={utilization:.4f}, hf={hf:.4f}, "
                f"target={self.utilization_target}"
            )
        )

    def _read_position_health(self, market: MarketSnapshot) -> Any | None:
        try:
            return market.position_health(protocol=self.lending_protocol, market_id=self.market_id)
        except (MarketSnapshotError, ValueError, KeyError):
            return None

    def _initial_supply_or_hold(self, collateral_balance: Any) -> Intent:
        wallet_collateral = Decimal(str(getattr(collateral_balance, "balance", Decimal("0")) or Decimal("0")))
        supply_amount = (wallet_collateral * self.initial_supply_pct_of_available).quantize(
            Decimal("0.000000000000000001"), rounding=ROUND_DOWN
        )
        if supply_amount < self.min_supply_amount_token:
            return Intent.hold(
                reason=(
                    f"insufficient collateral to initialize: available={wallet_collateral} "
                    f"{self.collateral_token}, min={self.min_supply_amount_token}"
                )
            )
        return Intent.supply(
            protocol=self.lending_protocol,
            token=self.collateral_token,
            amount=supply_amount,
            use_as_collateral=True,
            market_id=self.market_id,
            chain=self.chain,
        )

    def _borrow_toward_target(
        self,
        *,
        debt_usd: Decimal,
        max_borrow_usd: Decimal,
        borrow_price: Decimal,
    ) -> Intent | None:
        if max_borrow_usd <= 0:
            return None

        target_utilization = self.borrow_to_target_utilization
        if not self._initialized:
            target_utilization = self.initial_borrow_to_target_utilization

        target_debt_usd = max_borrow_usd * target_utilization
        cap_debt_usd = max_borrow_usd * self.max_post_action_utilization
        desired_debt_usd = min(target_debt_usd, cap_debt_usd)

        delta_usd = desired_debt_usd - debt_usd
        if delta_usd <= 0:
            return None

        borrow_amount = (delta_usd / borrow_price).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        if borrow_amount < self.min_borrow_amount_token:
            return None

        return Intent.borrow(
            protocol=self.lending_protocol,
            collateral_token=self.collateral_token,
            collateral_amount=Decimal("0"),
            borrow_token=self.borrow_token,
            borrow_amount=borrow_amount,
            market_id=self.market_id,
            chain=self.chain,
        )

    def _repay_toward_target(
        self,
        *,
        debt_usd: Decimal,
        max_borrow_usd: Decimal,
        wallet_borrow: Decimal,
        borrow_price: Decimal,
        reason: str,
        force_min_repay: bool = False,
    ) -> Intent | None:
        if debt_usd <= 0 or wallet_borrow <= 0:
            return None

        target_debt_usd = max_borrow_usd * self.repay_to_target_utilization if max_borrow_usd > 0 else Decimal("0")
        repay_needed_usd = max(Decimal("0"), debt_usd - target_debt_usd)
        repay_needed_token = (repay_needed_usd / borrow_price).quantize(
            Decimal("0.000001"), rounding=ROUND_DOWN
        )
        if force_min_repay and repay_needed_token <= 0:
            repay_needed_token = self.min_repay_amount_token

        if self.max_over_repay_below_target <= 0:
            repay_target = min(repay_needed_token, wallet_borrow)
        else:
            floor_token = ((target_debt_usd - self.max_over_repay_below_target) / borrow_price).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            )
            max_token_repay = max(Decimal("0"), (debt_usd / borrow_price) - floor_token)
            repay_target = min(repay_needed_token, wallet_borrow, max_token_repay)

        debt_token = (debt_usd / borrow_price).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        if wallet_borrow >= debt_token and debt_token > 0:
            return Intent.repay(
                protocol=self.lending_protocol,
                token=self.borrow_token,
                repay_full=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        if repay_target < self.min_repay_amount_token:
            return None

        logger.warning("%s, repay_amount=%s %s", reason, repay_target, self.borrow_token)
        return Intent.repay(
            protocol=self.lending_protocol,
            token=self.borrow_token,
            amount=repay_target,
            repay_full=False,
            market_id=self.market_id,
            chain=self.chain,
        )

    def _repay_as_much_as_possible(
        self,
        *,
        debt_usd: Decimal,
        wallet_borrow: Decimal,
        borrow_price: Decimal,
        reason: str,
    ) -> Intent | None:
        if debt_usd <= 0 or wallet_borrow <= 0:
            return None

        debt_token = (debt_usd / borrow_price).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        if wallet_borrow >= debt_token and debt_token > 0:
            logger.warning("%s, using repay_full", reason)
            return Intent.repay(
                protocol=self.lending_protocol,
                token=self.borrow_token,
                repay_full=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        repay_amount = min(wallet_borrow, debt_token).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        if repay_amount < self.min_repay_amount_token:
            return None

        logger.warning("%s, partial emergency repay=%s %s", reason, repay_amount, self.borrow_token)
        return Intent.repay(
            protocol=self.lending_protocol,
            token=self.borrow_token,
            amount=repay_amount,
            repay_full=False,
            market_id=self.market_id,
            chain=self.chain,
        )

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "supply":
            try:
                collateral_balance = market.balance(self.collateral_token)
                wallet_collateral = Decimal(str(getattr(collateral_balance, "balance", Decimal("0")) or Decimal("0")))
                amount = max(
                    self.min_supply_amount_token,
                    (wallet_collateral * self.initial_supply_pct_of_available).quantize(
                        Decimal("0.000000000000000001"), rounding=ROUND_DOWN
                    ),
                )
            except (BalanceUnavailableError, MarketSnapshotError, ValueError, KeyError):
                amount = self.min_supply_amount_token
            return Intent.supply(
                protocol=self.lending_protocol,
                token=self.collateral_token,
                amount=amount,
                use_as_collateral=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        if self.force_action == "borrow":
            try:
                health = market.position_health(protocol=self.lending_protocol, market_id=self.market_id)
                max_borrow_usd = Decimal(
                    str(getattr(health, "max_borrow_usd", Decimal("0")) or Decimal("0"))
                )
                debt_usd = Decimal(str(getattr(health, "debt_value_usd", Decimal("0")) or Decimal("0")))
                borrow_price = Decimal(str(market.price(self.borrow_token)))
                intent = self._borrow_toward_target(
                    debt_usd=debt_usd,
                    max_borrow_usd=max_borrow_usd,
                    borrow_price=borrow_price,
                )
                if intent is not None:
                    return intent
            except (PriceUnavailableError, MarketSnapshotError, ValueError, KeyError):
                pass
            return Intent.borrow(
                protocol=self.lending_protocol,
                collateral_token=self.collateral_token,
                collateral_amount=Decimal("0"),
                borrow_token=self.borrow_token,
                borrow_amount=self.min_borrow_amount_token,
                market_id=self.market_id,
                chain=self.chain,
            )

        if self.force_action == "repay":
            return Intent.repay(
                protocol=self.lending_protocol,
                token=self.borrow_token,
                repay_full=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        if self.force_action == "withdraw":
            return Intent.withdraw(
                protocol=self.lending_protocol,
                token=self.collateral_token,
                amount=Decimal("0"),
                withdraw_all=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        raise ValueError(f"unknown force_action: {self.force_action}")

    def _update_position_metrics(
        self,
        *,
        collateral_usd: Decimal,
        debt_usd: Decimal,
        max_borrow_usd: Decimal,
        utilization: Decimal,
        hf: Decimal,
    ) -> None:
        if self._last_executed_intent_type != "BORROW" and debt_usd > self._last_debt_value_usd:
            self._cumulative_interest_paid += debt_usd - self._last_debt_value_usd

        self._last_collateral_value_usd = collateral_usd
        self._last_debt_value_usd = debt_usd
        self._last_max_borrow_capacity = max_borrow_usd
        self._last_utilization = utilization
        self._last_health_factor = hf
        self._net_position_value = collateral_usd - debt_usd

    def on_intent_executed(self, intent: Intent, success: bool, result: Any) -> None:
        if not success:
            return

        intent_type = intent.intent_type.value
        self._last_executed_intent_type = intent_type

        if intent_type == "SUPPLY":
            amount = Decimal(str(getattr(intent, "amount", Decimal("0")) or Decimal("0")))
            self._cumulative_weth_supplied += amount
            self._initialized = True

        elif intent_type == "BORROW":
            amount = Decimal(str(getattr(intent, "borrow_amount", Decimal("0")) or Decimal("0")))
            self._cumulative_usdc_borrowed += amount
            self._borrow_count += 1
            self._initialized = True

        elif intent_type == "REPAY":
            self._repay_count += 1

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": "lending_loop_compound_w_e_t_h_u_s_d_c",
            "chain": self.chain,
            "protocol": self.lending_protocol,
            "market_id": self.market_id,
            "emergency_mode": self._emergency_mode,
            "initialized": self._initialized,
            "weth_supplied": str(self._cumulative_weth_supplied),
            "usdc_borrowed": str(self._cumulative_usdc_borrowed),
            "utilization": str(self._last_utilization),
            "max_borrow_capacity": str(self._last_max_borrow_capacity),
            "health_factor": str(self._last_health_factor),
            "borrow_count": self._borrow_count,
            "repay_count": self._repay_count,
            "cumulative_interest_paid": str(self._cumulative_interest_paid),
            "net_position_value": str(self._net_position_value),
        }

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "emergency_mode": self._emergency_mode,
            "initialized": self._initialized,
            "borrow_count": self._borrow_count,
            "repay_count": self._repay_count,
            "cumulative_weth_supplied": str(self._cumulative_weth_supplied),
            "cumulative_usdc_borrowed": str(self._cumulative_usdc_borrowed),
            "cumulative_interest_paid": str(self._cumulative_interest_paid),
            "last_collateral_value_usd": str(self._last_collateral_value_usd),
            "last_debt_value_usd": str(self._last_debt_value_usd),
            "last_utilization": str(self._last_utilization),
            "last_health_factor": str(self._last_health_factor),
            "last_max_borrow_capacity": str(self._last_max_borrow_capacity),
            "net_position_value": str(self._net_position_value),
        }

    def load_persistent_state(self, state: dict[str, Any]) -> None:
        self._emergency_mode = bool(state.get("emergency_mode", False))
        self._initialized = bool(state.get("initialized", False))
        self._borrow_count = int(state.get("borrow_count", 0))
        self._repay_count = int(state.get("repay_count", 0))
        self._cumulative_weth_supplied = Decimal(str(state.get("cumulative_weth_supplied", "0")))
        self._cumulative_usdc_borrowed = Decimal(str(state.get("cumulative_usdc_borrowed", "0")))
        self._cumulative_interest_paid = Decimal(str(state.get("cumulative_interest_paid", "0")))
        self._last_collateral_value_usd = Decimal(str(state.get("last_collateral_value_usd", "0")))
        self._last_debt_value_usd = Decimal(str(state.get("last_debt_value_usd", "0")))
        self._last_utilization = Decimal(str(state.get("last_utilization", "0")))
        self._last_health_factor = Decimal(str(state.get("last_health_factor", "0")))
        self._last_max_borrow_capacity = Decimal(str(state.get("last_max_borrow_capacity", "0")))
        self._net_position_value = Decimal(str(state.get("net_position_value", "0")))

    def get_open_positions(self) -> "TeardownPositionSummary":
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions: list[PositionInfo] = []

        if self._last_debt_value_usd > 0:
            positions.append(
                PositionInfo(
                    position_type=PositionType.BORROW,
                    position_id=f"compound-v3-borrow-{self.borrow_token}-{self.chain}",
                    chain=self.chain,
                    protocol=self.lending_protocol,
                    value_usd=self._last_debt_value_usd,
                    details={"borrow_token": self.borrow_token, "market_id": self.market_id},
                )
            )

        if self._last_collateral_value_usd > 0:
            positions.append(
                PositionInfo(
                    position_type=PositionType.SUPPLY,
                    position_id=f"compound-v3-supply-{self.collateral_token}-{self.chain}",
                    chain=self.chain,
                    protocol=self.lending_protocol,
                    value_usd=self._last_collateral_value_usd,
                    details={"collateral_token": self.collateral_token, "market_id": self.market_id},
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", self.STRATEGY_NAME),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode: "TeardownMode", market=None) -> list[Intent]:
        intents: list[Intent] = []
        debt_usd = self._last_debt_value_usd
        collateral_usd = self._last_collateral_value_usd

        if market is not None:
            health = self._read_position_health(market)
            if health is not None:
                debt_usd = Decimal(str(getattr(health, "debt_value_usd", debt_usd) or debt_usd))
                collateral_usd = Decimal(
                    str(getattr(health, "collateral_value_usd", collateral_usd) or collateral_usd)
                )

        if debt_usd > 0:
            intents.append(
                Intent.repay(
                    protocol=self.lending_protocol,
                    token=self.borrow_token,
                    repay_full=True,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            )

        if collateral_usd > 0:
            intents.append(
                Intent.withdraw(
                    protocol=self.lending_protocol,
                    token=self.collateral_token,
                    amount=Decimal("0"),
                    withdraw_all=True,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            )

        return intents
