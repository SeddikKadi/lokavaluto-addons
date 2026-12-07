import logging
from ..utils import check_transaction_content
from odoo import models

_logger = logging.getLogger(__name__)

# Error of a transfer that raised, and of one the node answered by a refusal.
TRANSFER_FAILURE = "Failed transfer on behalf transaction: "
NODE_REFUSAL = TRANSFER_FAILURE + "API Call failed with message: "

RPLCMNT_TX_UNDERPRICED = "Failed transfer on behalf transaction: API Call failed with message: replacement transaction underpriced"
INSUFFICIENT_FUNDS = "Failed transfer on behalf transaction: API Call failed with message: insufficient funds for gas * price + value"

class CreditRequest(models.Model):

    _inherit = "credit.request"

    def check_still_in_error(self) -> None:
        """Check if this credit request is still in error."""
        self.ensure_one()
        if self.alt_currency_id.engine != "comchain":
            return

        if not self.transaction_data:
            _logger.warning(
                f"Credit request {self.id} has no transaction ID, cannot check it.",
            )
            return

        if check_transaction_content(self.transaction_data, self.amount):
            _logger.info(
                f"Credit request {self.id} is still in error.",
            )
            return

        # If we reach this point, the transaction is now valid
        self.state = "done"

    def _new_credit_attempt_allowed(self):
        """Define if a new credit attempt is allowed considering the error message"""
        self.ensure_one()
        if self.state != "error" or not self.error_message:
            return False

        # Replacement transaction underpriced: we know for sure that the
        # previous transaction attempt is lost.
        if self.error_message == RPLCMNT_TX_UNDERPRICED:
            return True

        # Insufficient funds: previous attempt failed because not enough gaz
        # in the Odoo wallet. This wallet might have been reloaded by the
        # dedicated cron, so we can retry.
        if self.error_message == INSUFFICIENT_FUNDS:
            return True

        return False

    def _renew_credit_attempt(self):
        """Launch a new credit request to Comchain if known error message."""
        self.ensure_one()
        if self.alt_currency_id.engine != "comchain":
            return

        if self._new_credit_attempt_allowed():
            self._credit_wallet()

    def _get_retry_refusal(self):
        """Refine the retry rule for the failures of a Comchain top-up.

        A transaction that was sent is checked again by the retry, see
        ``retry_from_error``. A transfer that failed without a refusal of
        the node may have been sent: it is never retried from here.
        """
        self.ensure_one()
        if self.alt_currency_id.engine != "comchain" or self.state != "error":
            return super()._get_retry_refusal()
        if self.transaction_data:
            return False
        message = self.error_message or ""
        if message.startswith(TRANSFER_FAILURE) and not message.startswith(
            NODE_REFUSAL
        ):
            return "The transfer may have been sent: check the wallet before a new attempt."
        return False

    def retry_from_error(self) -> None:
        """Check again the transaction of a failed top-up instead of sending a new one.

        Such a request is done when its transaction turned valid, and stays
        in error otherwise.
        """
        sent = self.filtered(
            lambda request: request.alt_currency_id.engine == "comchain"
            and request.state == "error"
            and request.transaction_data
        )
        for request in sent:
            request.check_still_in_error()
        return super(CreditRequest, self - sent).retry_from_error()
