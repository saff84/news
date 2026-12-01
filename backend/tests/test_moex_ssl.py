from unittest.mock import Mock

import app.integrations.moex as moex
from app.integrations.moex import _create_ssl_context


def test_ssl_context_uses_system_roots_and_loads_optional_ca(monkeypatch, tmp_path):
    ca_file = tmp_path / "custom-ca.pem"
    ca_file.write_text("test CA")
    context = Mock()
    create_default_context = Mock(return_value=context)
    monkeypatch.setattr("app.integrations.moex.ssl.create_default_context", create_default_context)

    result = _create_ssl_context(str(ca_file))

    assert result is context
    create_default_context.assert_called_once_with()
    context.load_verify_locations.assert_called_once_with(cafile=str(ca_file))


def test_ssl_context_does_not_load_ca_when_unconfigured(monkeypatch):
    context = Mock()
    monkeypatch.setattr("app.integrations.moex.ssl.create_default_context", Mock(return_value=context))

    assert _create_ssl_context() is context
    context.load_verify_locations.assert_not_called()


def test_moex_request_uses_context_with_configured_ca(monkeypatch):
    context = Mock()
    create_context = Mock(return_value=context)
    monkeypatch.setattr(moex, "_create_ssl_context", create_context)
    response = Mock()
    response.json.return_value = {
        "marketdata": {
            "columns": ["SECID", "LAST", "WAPRICE", "UPDATETIME"],
            "data": [["CNYRUB_TOM", 12.5, None, None]],
        }
    }
    get = Mock(return_value=response)
    monkeypatch.setattr(moex.httpx, "get", get)

    rate = moex.fetch_cny_rub_tom(ca_bundle="/etc/moex-certs/moex-ca.pem")

    assert rate.value == 12.5
    create_context.assert_called_once_with("/etc/moex-certs/moex-ca.pem")
    assert get.call_args.kwargs["verify"] is context
