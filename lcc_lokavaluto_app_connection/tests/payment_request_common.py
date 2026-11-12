from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from .. import services


class PaymentRequestServiceTestMixin:
    @contextmanager
    def _work_on(self, collection, model):
        """Supply a real owned caller for the services' LCC API decorator."""
        partner = collection.env.user.partner_id
        wallet = self.ResWallet.search([("partner_id", "=", partner.id)], limit=1)
        if not wallet:
            currency = self.ResAltCurrency.search([("engine", "=", "foo")], limit=1)
            wallet = self._create_res_partner_backend(partner, currency, ident="test-caller")
        request = SimpleNamespace(
            httprequest=SimpleNamespace(
                headers={"X-Lokapi-Caller-User-Uri": wallet.uri.replace("/wallet/", "/user/")},
                method="GET", path="/test-payment-service",
            ),
            future_response=SimpleNamespace(headers={}),
            _common_features=None,
        )
        with patch.object(services, "request", request), collection.work_on(model) as work:
            yield work
