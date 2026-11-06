from uuid import uuid4

from odoo.exceptions import AccessError
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install", "payment_request_authorization")
class TestPaymentRequestAuthorization(HttpCase):
    """Exercise real API-key auth, caller auth and modern/legacy dispatch."""

    REQUESTS = "payment_request/list-payment-requests"
    CONTRACTS = "payment_request_recurrent_contract/list-payment-request-recurrent-contracts"
    DELETE = "payment_request_recurrent_contract/delete-payment-request-recurrent-contracts"
    ROOT = "/lokavaluto_api/private/"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency = cls.env["res.alt.currency"].create({
            "name": "Authorization test", "ident": "authorization-test",
            "engine": "comchain", "active": True,
        })
        cls.other_currency = cls.currency.copy({"ident": "authorization-other"})
        cls.users = {}
        cls.keys = {}
        for name in ("alice", "bob", "charlie", "admin", "manager", "system"):
            groups = [cls.env.ref("base.group_portal").id]
            if name == "system":
                groups = [cls.env.ref("base.group_user").id, cls.env.ref("base.group_system").id]
            if name == "manager":
                groups.append(cls.env.ref(
                    "lcc_lokavaluto_app_connection.group_wallet_full_manager").id)
            user = cls.env["res.users"].with_context(no_reset_password=True).create({
                "name": name, "login": "authorization-" + name,
                "groups_id": [(6, 0, groups)],
            })
            cls.users[name] = user
            cls.keys[name] = cls.env["auth.api.key"].create({
                "user_id": user.id, "key": uuid4().hex,
            }).key
        cls.wallets = {}
        for name, owner in (("a1", "alice"), ("a2", "alice"), ("b1", "bob"),
                            ("c1", "charlie"), ("admin", "admin"), ("manager", "manager")):
            cls.wallets[name] = cls.env["res.wallet"].create({
                "name": "comchain:" + name, "ident": name,
                "partner_id": cls.users[owner].partner_id.id,
                "alt_currency_id": cls.currency.id,
                "comchain_status": "active",
                "comchain_type": "2" if name == "admin" else "0",
            })
        cls.private_request = cls._record("payment.request", "b1", "c1")
        cls.shared_request = cls._record("payment.request", "b1", "a1")
        cls.second_request = cls._record("payment.request", "a2", "c1")
        cls.private_contract = cls._record("payment.request.recurrent.contract", "b1", "c1")
        cls.own_contract = cls._record("payment.request.recurrent.contract", "a2", "c1")
        # Alice only takes part in this one: Bob created it, she is the sender.
        cls.shared_contract = cls._record("payment.request.recurrent.contract", "b1", "a1")
        # Alice also owns a wallet in another currency than her caller wallet.
        cls.wallets["a3"] = cls.env["res.wallet"].create({
            "name": "comchain:a3", "ident": "a3",
            "partner_id": cls.users["alice"].partner_id.id,
            "alt_currency_id": cls.other_currency.id,
            "comchain_status": "active", "comchain_type": "0",
        })
        cls.other_request = cls._record("payment.request", "a3", "c1")
        cls.other_contract = cls._record("payment.request.recurrent.contract", "a3", "c1")

    @classmethod
    def _record(cls, model, creator, sender):
        return cls.env[model].with_context(tracking_disable=True).create({
            "creator_wallet_id": cls.wallets[creator].id,
            "receiver_wallet_id": cls.wallets[creator].id,
            "sender_wallet_id": cls.wallets[sender].id,
            "alt_currency_id": cls.wallets[creator].alt_currency_id.id, "amount": 17,
            "message": "Private " + creator,
        })

    def _headers(self, user="alice", caller="a1", feature="payment_request/0"):
        headers = {"API-KEY": self.keys[user]}
        if caller:
            headers["X-Lokapi-Caller-User-Uri"] = self.wallets[caller].uri.replace("/wallet/", "/user/")
        if feature:
            headers["X-Client-Features"] = feature
        return headers

    @mute_logger("odoo.addons.base_rest.http", "odoo.addons.auth_api_key.models.ir_http")
    def _call(self, endpoint, target="b1", user="alice", caller="a1",
              feature="payment_request/0", ids=None, currency=None, full_uri=False):
        params = {
            "wallet_uri": self.wallets[target].uri if full_uri else self.wallets[target].name,
            "currency_uri": (currency or self.currency).uri,
        }
        if ids is not None:
            params["payment_request_ids"] = ids
        self.env.flush_all()
        return self.opener.request(
            "DELETE" if ids is not None else "GET", self.base_url() + self.ROOT + endpoint,
            headers=self._headers(user, caller, feature),
            **({"json": params} if ids is not None else {"params": params}),
        )

    def test_private_lists_refuse_other_owner_in_all_feature_versions(self):
        self.assertFalse(self.users["alice"].has_group("base.group_system"))
        self.assertFalse(self.users["alice"].has_group(
            "lcc_lokavaluto_app_connection.group_wallet_full_manager"))
        for endpoint in (self.REQUESTS, self.CONTRACTS):
            for feature in (None, "feature-less/0", "payment_request/0"):
                with self.subTest(endpoint=endpoint, feature=feature):
                    response = self._call(endpoint, feature=feature)
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertNotIn("Private b1", response.text)

    def test_delete_refuses_other_owner_in_all_feature_versions(self):
        for feature in (None, "feature-less/0", "payment_request/0"):
            with self.subTest(feature=feature):
                response = self._call(self.DELETE, ids=self.private_contract.ids, feature=feature)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertTrue(self.private_contract.exists())

    def test_own_second_wallet_and_counterparty_visibility(self):
        for endpoint, expected in ((self.REQUESTS, self.second_request),
                                   (self.CONTRACTS, self.own_contract)):
            response = self._call(endpoint, target="a2")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([r["id"] for r in response.json()], expected.ids)
        response = self._call(self.REQUESTS, target="a1")
        self.assertEqual([r["id"] for r in response.json()], self.shared_request.ids)
        response = self._call(self.REQUESTS, user="bob", caller="b1")
        self.assertEqual(set(r["id"] for r in response.json()),
                         set((self.private_request | self.shared_request).ids))
        response = self._call(self.DELETE, target="a2", ids=self.own_contract.ids)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.own_contract.exists())

    def test_owned_target_in_another_currency(self):
        """The caller's currency need not be the owned target's currency."""
        for endpoint, expected in ((self.REQUESTS, self.other_request),
                                   (self.CONTRACTS, self.other_contract)):
            for full_uri in (False, True):
                with self.subTest(endpoint=endpoint, full_uri=full_uri):
                    response = self._call(endpoint, target="a3", full_uri=full_uri,
                                          currency=self.other_currency)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([r["id"] for r in response.json()], expected.ids)
        # A legacy key is resolved in the declared currency only.
        response = self._call(self.REQUESTS, target="a3")
        self.assertEqual(response.status_code, 400, response.text)
        response = self._call(self.DELETE, target="a3", currency=self.other_currency,
                              ids=self.other_contract.ids)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.other_contract.exists())

    def test_full_uri_cannot_bypass_target_authorization(self):
        for endpoint in (self.REQUESTS, self.CONTRACTS, self.DELETE):
            with self.subTest(endpoint=endpoint):
                response = self._call(endpoint, full_uri=True,
                                      ids=self.private_contract.ids if endpoint == self.DELETE else None)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertNotIn("Private b1", response.text)
        self.assertTrue(self.private_contract.exists())

    def test_contract_listing_is_limited_to_created_contracts(self):
        """Taking part in a contract does not list it under the sender wallet."""
        response = self._call(self.CONTRACTS, target="a1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), [])
        response = self._call(self.CONTRACTS, user="bob", caller="b1")
        self.assertEqual(set(r["id"] for r in response.json()),
                         set((self.private_contract | self.shared_contract).ids))
        # Being its sender does not allow Alice to delete Bob's contract.
        response = self._call(self.DELETE, target="a1", ids=self.shared_contract.ids)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(self.shared_contract.exists())

    def test_delete_requires_the_creator_wallet_for_the_same_owner(self):
        """Owning A1 and A2 does not let A1 delete the contracts of A2."""
        response = self._call(self.DELETE, target="a1", ids=self.own_contract.ids)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(self.own_contract.exists())

    def test_delete_keeps_generated_payment_requests(self):
        self.second_request.recurrent_contract_id = self.own_contract
        response = self._call(self.DELETE, target="a2", ids=self.own_contract.ids)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.own_contract.exists())
        self.env.invalidate_all()
        self.assertTrue(self.second_request.exists())
        self.assertFalse(self.second_request.recurrent_contract_id)

    def test_delete_invalid_batches_are_atomic(self):
        for ids in ((self.own_contract | self.private_contract).ids,
                    self.own_contract.ids + [999999999],
                    self.private_contract.ids):
            with self.subTest(ids=ids):
                response = self._call(self.DELETE, target="a2", ids=ids)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(len((self.own_contract | self.private_contract).exists()), 2)

    def test_admin_rights_do_not_grant_private_api_access(self):
        for role in ("admin", "manager"):
            for endpoint in (self.REQUESTS, self.CONTRACTS, self.DELETE):
                with self.subTest(role=role, endpoint=endpoint):
                    response = self._call(endpoint, user=role, caller=role,
                                          ids=self.private_contract.ids if endpoint == self.DELETE else None)
                    self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(self.private_contract.exists())

    def test_caller_authentication_still_required(self):
        for caller in (None, "b1"):
            for endpoint in (self.REQUESTS, self.CONTRACTS, self.DELETE):
                with self.subTest(caller=caller, endpoint=endpoint):
                    response = self._call(endpoint, caller=caller,
                                          ids=self.private_contract.ids if endpoint == self.DELETE else None)
                    self.assertEqual(response.status_code, 401, response.text)
        self.assertTrue(self.private_contract.exists())

    def test_full_uri_must_match_declared_currency(self):
        for endpoint in (self.REQUESTS, self.CONTRACTS, self.DELETE):
            response = self._call(endpoint, target="a2", full_uri=True,
                                  currency=self.other_currency,
                                  ids=self.own_contract.ids if endpoint == self.DELETE else None)
            self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(self.own_contract.exists())

    def test_non_active_owned_target_remains_accessible(self):
        for status in ("pending", "blocked", "disabled"):
            self.wallets["a2"].comchain_status = status
            for endpoint in (self.REQUESTS, self.CONTRACTS):
                response = self._call(endpoint, target="a2", full_uri=True)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json())
        self.wallets["a2"].active = False
        response = self._call(self.REQUESTS, target="a2")
        self.assertEqual(response.status_code, 400, response.text)

    @mute_logger("odoo.addons.base_rest.http")
    def test_batch_cannot_bypass_target_authorization(self):
        self.env.flush_all()
        response = self.opener.post(self.base_url() + "/batch", headers={"API-KEY": self.keys["alice"]}, json={
            "requests": [{
                "path": self.ROOT + endpoint, "method": "GET",
                "params": {"wallet_uri": self.wallets["b1"].name, "currency_uri": self.currency.uri},
                "headers": {"X-Lokapi-Caller-User-Uri": self.wallets["a1"].uri.replace("/wallet/", "/user/")},
            } for endpoint in (self.REQUESTS, self.CONTRACTS)],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r["status"] for r in response.json()["responses"]], [403, 403])

    @mute_logger("odoo.addons.base_rest.http")
    def test_batch_delete_cannot_bypass_target_authorization(self):
        self.env.flush_all()
        response = self.opener.post(self.base_url() + "/batch", headers={"API-KEY": self.keys["alice"]}, json={
            "requests": [{
                "path": self.ROOT + self.DELETE, "method": "DELETE",
                "body": {"wallet_uri": self.wallets[target].name,
                         "currency_uri": self.currency.uri,
                         "payment_request_ids": contract.ids},
                "headers": {"X-Lokapi-Caller-User-Uri": self.wallets["a1"].uri.replace("/wallet/", "/user/")},
            } for target, contract in (("b1", self.private_contract),
                                       ("a1", self.own_contract),
                                       ("a2", self.own_contract))],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r["status"] for r in response.json()["responses"]], [403, 400, 200])
        self.assertTrue(self.private_contract.exists())
        self.assertFalse(self.own_contract.exists())

    def test_contract_orm_read_is_limited_to_participants(self):
        contracts = self.env["payment.request.recurrent.contract"].with_user(self.users["alice"])
        self.assertFalse(contracts.search([("id", "=", self.private_contract.id)]))
        with self.assertRaises(AccessError):
            self.private_contract.with_user(self.users["alice"]).read(["message"])
        self.assertEqual(contracts.search([("id", "=", self.own_contract.id)]).ids, self.own_contract.ids)
        for name in ("bob", "charlie", "manager", "system"):
            self.assertEqual(self.private_contract.with_user(self.users[name]).read(["message"])[0]["message"], "Private b1")
        with self.assertRaises(AccessError):
            self.private_contract.with_user(self.users["admin"]).read(["message"])

    @mute_logger("odoo.addons.base_rest.http", "odoo.addons.auth_api_key.models.ir_http")
    def test_missing_api_key_is_rejected(self):
        headers = self._headers()
        del headers["API-KEY"]
        for endpoint in (self.REQUESTS, self.CONTRACTS, self.DELETE):
            response = self.opener.request(
                "DELETE" if endpoint == self.DELETE else "GET",
                self.base_url() + self.ROOT + endpoint, headers=headers,
                json={"wallet_uri": self.wallets["b1"].name,
                      "currency_uri": self.currency.uri,
                      **({"payment_request_ids": self.private_contract.ids}
                         if endpoint == self.DELETE else {})},
            )
            self.assertEqual(response.status_code, 401, response.text)
        self.assertTrue(self.private_contract.exists())
