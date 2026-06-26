"""Lending Loop Compound WETH/USDC dashboard."""

from typing import Any

try:
    import streamlit as st
except ModuleNotFoundError:
    class _StreamlitStub:
        @staticmethod
        def title(*args, **kwargs):
            return None

    st = _StreamlitStub()

from almanak.framework.dashboard.templates import (
    get_compound_v3_config,
    render_lending_dashboard,
)


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    st.title("Compound V3 WETH/USDC Utilization-Band Lending")

    config = get_compound_v3_config(
        collateral_token=str(strategy_config.get("collateral_token", "WETH")),
        borrow_token=str(strategy_config.get("borrow_token", "USDC")),
        chain=str(strategy_config.get("chain", "arbitrum")),
    )

    render_lending_dashboard(deployment_id, strategy_config, session_state, config)
