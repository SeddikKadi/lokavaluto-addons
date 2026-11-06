from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from odoo.addons.component.tests.common import TransactionComponentCase

from ..datamodel.payment_request_info import ListPaymentRequestsParams
from ..datamodel.payment_request_recurrent_contract_info import (
    DeletePaymentRequestRecurrentContractsParams,
    ListPaymentRequestRecurrentContractsParams,
)
from .payment_request_common import PaymentRequestServiceTestMixin


@tagged("payment_request_authorization")
class TestPaymentRequestTargetAuthorization(
    PaymentRequestServiceTestMixin, TransactionComponentCase
):
    """Target-wallet authorization of private records, without any backend.

    The caller wallet (header) and the target wallet (parameter) are distinct:
    a user may target any wallet they own, and no wallet of somebody else.
    """

    def setUp(self):
        super().setUp()
        self.ResWallet = self.env["res.wallet"]
        self.ResAltCurrency = self.env["res.alt.currency"]
        self.Contract = self.env["payment.request.recurrent.contract"]
        self.Request = self.env["payment.request"]

        company = self.env["res.company"].create({"name": "Authorization Corp"})
        self.currency = self._create_alt_currency("authorization")
        self.other_currency = self._create_alt_currency("authorization-other")
        self.users = {}
        for name in ("alice", "bob"):
            partner = self.env["res.partner"].create({"name": name})
            self.users[name] = self.env["res.users"].create(
                {
                    "login": f"target-authorization-{name}",
                    "partner_id": partner.id,
                    "company_id": company.id,
                    "company_ids": [(6, 0, [company.id])],
                }
            )
        # a1 is created first: it is the caller supplied by the test mixin.
        self.a1 = self._create_res_partner_backend(
            self.users["alice"].partner_id, self.currency, ident="a1"
        )
        self.a2 = self._create_res_partner_backend(
            self.users["alice"].partner_id, self.currency, ident="a2"
        )
        self.a3 = self._create_res_partner_backend(
            self.users["alice"].partner_id, self.other_currency, ident="a3"
        )
        self.b1 = self._create_res_partner_backend(
            self.users["bob"].partner_id, self.currency, ident="b1"
        )
        self.a1_contract = self._create_record(self.Contract, self.a1, self.b1)
        self.a2_contract = self._create_record(self.Contract, self.a2, self.b1)
        self.a3_contract = self._create_record(self.Contract, self.a3, self.b1)
        self.b1_contract = self._create_record(self.Contract, self.b1, self.b1)
        self.a2_request = self._create_record(self.Request, self.a2, self.b1)
        self.a3_request = self._create_record(self.Request, self.a3, self.b1)
        self.b1_request = self._create_record(self.Request, self.b1, self.b1)

    def _create_alt_currency(self, ident):
        return self.ResAltCurrency.create(
            {"name": ident, "ident": ident, "active": True, "engine": "foo"}
        )

    def _create_res_partner_backend(self, partner, currency, ident):
        return self.ResWallet.create(
            {
                "name": f"foo:{ident}",
                "alt_currency_id": currency.id,
                "partner_id": partner.id,
                "ident": ident,
                "status": "active",
            }
        )

    def _create_record(self, model, creator_wallet, sender_wallet):
        return model.create(
            {
                "creator_wallet_id": creator_wallet.id,
                "receiver_wallet_id": creator_wallet.id,
                "sender_wallet_id": sender_wallet.id,
                "alt_currency_id": creator_wallet.alt_currency_id.id,
                "amount": 17,
                "message": f"Private {creator_wallet.ident}",
            }
        )

    def _service(self, usage, user="alice"):
        """Return a context manager yielding the service run by ``user``."""
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.users[user])
            .browse(1)
        )
        return self._work_on(collection, usage.replace("_", "."))

    def _legacy_refs(self, wallet):
        currency = wallet.alt_currency_id
        return wallet.name, f"{currency.engine}:{currency.ident}"

    def _full_refs(self, wallet):
        return wallet.uri, wallet.alt_currency_id.uri

    def test_resolver_returns_each_owned_wallet(self):
        """Any owned wallet is a valid target, whatever the caller wallet."""
        with self._service("payment_request") as work:
            service = work.component(usage="payment_request")
            for wallet in (self.a1, self.a2, self.a3):
                for refs in (self._legacy_refs(wallet), self._full_refs(wallet)):
                    with self.subTest(wallet=wallet.ident, refs=refs):
                        self.assertEqual(service._get_owned_wallet(*refs), wallet)

    def test_resolver_refuses_foreign_wallet(self):
        with self._service("payment_request") as work:
            service = work.component(usage="payment_request")
            for refs in (self._legacy_refs(self.b1), self._full_refs(self.b1)):
                with self.subTest(refs=refs), self.assertRaises(AccessError):
                    service._get_owned_wallet(*refs)

    def test_resolver_checks_currency_and_archived_wallets(self):
        with self._service("payment_request") as work:
            service = work.component(usage="payment_request")
            with self.assertRaisesRegex(ValidationError, "requested currency"):
                service._get_owned_wallet(self.a1.uri, self.other_currency.uri)
            with self.assertRaisesRegex(ValidationError, "Currency not found"):
                service._get_owned_wallet(self.a1.uri, "foo://unknown")
            # A legacy key is resolved in the declared currency only.
            with self.assertRaisesRegex(ValidationError, "Wallet not found"):
                service._get_owned_wallet(self.a3.name, self.currency.uri)
            self.a2.active = False
            with self.assertRaisesRegex(ValidationError, "Wallet not found"):
                service._get_owned_wallet(self.a2.uri, self.currency.uri)

    def test_lists_are_scoped_to_the_selected_owned_wallet(self):
        """Each owned target returns its own records, never a merged list."""
        with self._service("payment_request") as work:
            service = work.component(usage="payment_request")
            for wallet, expected in (
                (self.a1, self.Request),
                (self.a2, self.a2_request),
                (self.a3, self.a3_request),
            ):
                wallet_uri, currency_uri = self._full_refs(wallet)
                result = service.list_payment_requests(
                    ListPaymentRequestsParams(
                        wallet_uri=wallet_uri, currency_uri=currency_uri
                    )
                )
                self.assertEqual([r["id"] for r in result], expected.ids)
        with self._service("payment_request_recurrent_contract") as work:
            service = work.component(usage="payment_request_recurrent_contract")
            for wallet, expected in (
                (self.a1, self.a1_contract),
                (self.a2, self.a2_contract),
                (self.a3, self.a3_contract),
            ):
                wallet_uri, currency_uri = self._full_refs(wallet)
                result = service.list_payment_request_recurrent_contracts(
                    ListPaymentRequestRecurrentContractsParams(
                        wallet_uri=wallet_uri, currency_uri=currency_uri
                    )
                )
                self.assertEqual([r["id"] for r in result], expected.ids)

    def test_operations_refuse_foreign_target(self):
        wallet_uri, currency_uri = self._full_refs(self.b1)
        with self._service("payment_request") as work:
            service = work.component(usage="payment_request")
            with self.assertRaises(AccessError):
                service.list_payment_requests(
                    ListPaymentRequestsParams(
                        wallet_uri=wallet_uri, currency_uri=currency_uri
                    )
                )
        with self._service("payment_request_recurrent_contract") as work:
            service = work.component(usage="payment_request_recurrent_contract")
            with self.assertRaises(AccessError):
                service.list_payment_request_recurrent_contracts(
                    ListPaymentRequestRecurrentContractsParams(
                        wallet_uri=wallet_uri, currency_uri=currency_uri
                    )
                )
            with self.assertRaises(AccessError):
                service.delete_payment_request_recurrent_contracts(
                    DeletePaymentRequestRecurrentContractsParams(
                        wallet_uri=wallet_uri,
                        currency_uri=currency_uri,
                        payment_request_ids=self.b1_contract.ids,
                    )
                )
        self.assertTrue(self.b1_contract.exists())

    def test_delete_requires_the_creator_wallet_of_every_contract(self):
        """Owning both wallets does not let A2 delete A1's contracts."""
        wallet_uri, currency_uri = self._full_refs(self.a2)
        contracts = self.a1_contract | self.a2_contract
        with self._service("payment_request_recurrent_contract") as work:
            service = work.component(usage="payment_request_recurrent_contract")
            for ids in (self.a1_contract.ids, contracts.ids):
                with self.subTest(ids=ids), self.assertRaises(ValidationError):
                    service.delete_payment_request_recurrent_contracts(
                        DeletePaymentRequestRecurrentContractsParams(
                            wallet_uri=wallet_uri,
                            currency_uri=currency_uri,
                            payment_request_ids=ids,
                        )
                    )
                self.assertEqual(contracts.exists(), contracts)

    def test_delete_keeps_generated_payment_requests(self):
        generated = self._create_record(self.Request, self.a2, self.b1)
        generated.recurrent_contract_id = self.a2_contract
        wallet_uri, currency_uri = self._full_refs(self.a2)
        with self._service("payment_request_recurrent_contract") as work:
            service = work.component(usage="payment_request_recurrent_contract")
            service.delete_payment_request_recurrent_contracts(
                DeletePaymentRequestRecurrentContractsParams(
                    wallet_uri=wallet_uri,
                    currency_uri=currency_uri,
                    payment_request_ids=self.a2_contract.ids,
                )
            )
        self.assertFalse(self.a2_contract.exists())
        self.env.invalidate_all()
        self.assertTrue(generated.exists())
        self.assertFalse(generated.recurrent_contract_id)

    def test_contract_orm_read_is_limited_to_participants(self):
        alice = self.users["alice"]
        self.assertFalse(
            alice.has_group("lcc_lokavaluto_app_connection.group_wallet_full_manager")
        )
        self.assertFalse(alice.has_group("base.group_system"))
        mine = self.a1_contract | self.a2_contract | self.a3_contract
        visible = self.Contract.with_user(alice).search(
            [("id", "in", (mine | self.b1_contract).ids)]
        )
        self.assertEqual(visible, mine)
        with self.assertRaises(AccessError):
            self.b1_contract.with_user(alice).read(["message"])
        # Bob is the sender of Alice's contracts and the owner of his own.
        self.assertEqual(
            self.Contract.with_user(self.users["bob"]).search(
                [("id", "in", (mine | self.b1_contract).ids)]
            ),
            mine | self.b1_contract,
        )
