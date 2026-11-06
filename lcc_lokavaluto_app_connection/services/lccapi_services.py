from odoo.exceptions import AccessError, MissingError, ValidationError

from odoo.addons.component.core import Component

from ..tools import (
    transform_backend_keys_in_currency_uris,
    transform_wallet_backend_keys_in_wallet_uris,
)


class LccApiService(Component):
    """Shared base for services using ``@lcc_api`` header-based auth.

    Provides ``_auth_user_uri`` and ``_get_caller_currency`` hooks
    that backends override once — all inheriting services (wallet,
    recipient, etc.) get comchain/cyclos auth automatically.
    """

    _inherit = "base.rest.service"
    _name = "lcc.api.service"
    _collection = "lokavaluto.private.services"

    def _auth_user_uri(self, user_uri):
        """Authenticate caller from user URI. Override in backends.

        Called by the @lcc_api decorator to check if the caller has
        access to the entrypoint.

        Each backend overrides this to resolve the caller's wallet
        from the user URI, verify ownership, store whatever it needs
        on ``self.env``, and return the caller's authorized actions.

        Args:
            user_uri: value of the ``X-Lokapi-Caller-User-Uri`` header.

        Returns:
            list: authorized action strings. Empty in base.

        """
        return []

    def _get_caller_currency(self):
        """Return the currency of the authenticated caller.

        Override in backend add-ons.  Called after ``_auth_user_uri``
        has stored the caller wallet on ``self.env``.

        Returns:
            Single ``res.alt.currency`` record.

        Raises:
            odoo.exceptions.MissingError: always in base (no
                backend configured).
        """
        raise MissingError("No backend configured to identify caller currency")

    def _get_caller_wallet(self):
        """Return the wallet authenticated by the backend's LCC API hook."""
        raise MissingError("No backend configured to identify caller wallet")

    def _get_owned_wallet(self, wallet_ref, currency_ref):
        """Resolve a private-record target owned by the authenticated user.

        Accept legacy keys and full URIs, checking the declared currency even
        for full URIs. Unlike a payment source, the target may be pending or
        blocked: its owner still needs access to existing requests/contracts.
        Archived wallets remain excluded by the normal active_test context.
        Caller authentication alone does not authorize this separate target.
        """
        currency_uri = transform_backend_keys_in_currency_uris([currency_ref])[0]
        currency = self.env["res.alt.currency"].search([("uri", "=", currency_uri)])
        if not currency:
            raise ValidationError("Currency not found")
        if len(currency) > 1:
            raise ValidationError("Multiple currencies found for the given URI")
        wallet_uri = transform_wallet_backend_keys_in_wallet_uris(
            [wallet_ref], currency.ident
        )[0]
        wallet = self.env["res.wallet"].search([("uri", "=", wallet_uri)])
        if not wallet:
            raise ValidationError("Wallet not found")
        if len(wallet) > 1:
            raise ValidationError("Multiple wallets found for the given URI")
        if wallet.partner_id != self.env.user.partner_id:
            # AccessDenied is translated to 401 by our dispatcher; this is an
            # authorization refusal for an already authenticated user (403).
            raise AccessError("Only wallet owners can access these private records.")
        if wallet.alt_currency_id != currency:
            raise ValidationError("Wallet does not belong to the requested currency")
        return wallet
