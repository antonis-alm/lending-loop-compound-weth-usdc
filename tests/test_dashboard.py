import importlib
import sys
import types
from unittest.mock import patch


def _load_dashboard_module():
    streamlit_stub = types.SimpleNamespace(title=lambda *args, **kwargs: None)
    sys.modules.setdefault("streamlit", streamlit_stub)

    templates_stub = types.ModuleType("almanak.framework.dashboard.templates")
    templates_stub.get_compound_v3_config = lambda **kwargs: kwargs
    templates_stub.render_lending_dashboard = lambda *args, **kwargs: None
    sys.modules["almanak.framework.dashboard.templates"] = templates_stub

    if "dashboard.ui" in sys.modules:
        return importlib.reload(sys.modules["dashboard.ui"])
    return importlib.import_module("dashboard.ui")


def test_dashboard_module_imports() -> None:
    ui = _load_dashboard_module()
    assert callable(ui.render_custom_dashboard)


def test_render_custom_dashboard_uses_compound_template_config() -> None:
    ui = _load_dashboard_module()
    strategy_config = {
        "collateral_token": "WETH",
        "borrow_token": "USDC",
        "chain": "arbitrum",
    }
    session_state = {"health_factor": "1.6", "utilization": "0.64"}

    with (
        patch("dashboard.ui.st.title") as mock_title,
        patch("dashboard.ui.get_compound_v3_config") as mock_get_config,
        patch("dashboard.ui.render_lending_dashboard") as mock_render,
    ):
        mock_get_config.return_value = {"protocol": "compound_v3"}

        ui.render_custom_dashboard("dep-123", strategy_config, api_client=None, session_state=session_state)

        mock_title.assert_called_once_with("Compound V3 WETH/USDC Utilization-Band Lending")
        mock_get_config.assert_called_once_with(
            collateral_token="WETH",
            borrow_token="USDC",
            chain="arbitrum",
        )
        mock_render.assert_called_once_with(
            "dep-123",
            strategy_config,
            session_state,
            mock_get_config.return_value,
        )


def test_render_custom_dashboard_defaults_when_config_keys_missing() -> None:
    ui = _load_dashboard_module()

    with (
        patch("dashboard.ui.st.title"),
        patch("dashboard.ui.get_compound_v3_config") as mock_get_config,
        patch("dashboard.ui.render_lending_dashboard"),
    ):
        mock_get_config.return_value = {"protocol": "compound_v3"}

        ui.render_custom_dashboard("dep-xyz", strategy_config={}, api_client=None, session_state={})

        mock_get_config.assert_called_once_with(
            collateral_token="WETH",
            borrow_token="USDC",
            chain="arbitrum",
        )
