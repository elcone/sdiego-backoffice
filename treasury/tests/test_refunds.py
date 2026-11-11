from datetime import UTC, datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from treasury.bank_import import BankImportError, import_bank_zip, read_bank_zip
from treasury.models import BankTransaction, House
from treasury.tests.test_bank_import import bank_row, bank_zip, seed_bank


class RefundImportTests(TestCase):
    def setUp(self):
        seed_bank()
        self.house = House.objects.create(number=6101)
        self.concept = "Devolución de SPEI: CASA 6101 transferencia rechazada"

    def test_new_refund_skips_house_enrichment_and_is_idempotent(self):
        with patch("treasury.bank_import.assign_house") as assign:
            result = import_bank_zip(bank_zip([bank_row(concept=self.concept)]))
        assign.assert_not_called()
        self.assertEqual(result["inserted_count"], 1)
        refund = BankTransaction.objects.get(bank_receipt="100")
        self.assertTrue(refund.is_refund)
        self.assertIsNone(refund.house_id)
        self.assertIsNone(refund.related_bank_transaction_id)
        snapshot = list(BankTransaction.objects.order_by("pk").values())
        self.assertEqual(
            import_bank_zip(bank_zip([bank_row(concept=self.concept)])),
            {
                "found_count": 1,
                "inserted_count": 0,
                "updated_count": 0,
                "skipped_count": 1,
            },
        )
        self.assertEqual(
            list(BankTransaction.objects.order_by("pk").values()), snapshot
        )

    def test_reimport_removes_house_with_same_or_updated_bank_concept(self):
        for initial_concept in [self.concept, "SPEI Recibido: CASA 6101"]:
            with self.subTest(initial_concept=initial_concept):
                bank = BankTransaction.objects.create(
                    bank_account="000000000001",
                    bank_receipt="100",
                    line_type="CREDIT",
                    transaction_timestamp=datetime(2026, 10, 29, 5, 59, 59, tzinfo=UTC),
                    amount="10.00",
                    balance="100.00",
                    concept=initial_concept,
                    house=self.house,
                    description="Nota manual",
                    metadata={"manual": True},
                    is_reviewed=True,
                )
                result = import_bank_zip(bank_zip([bank_row(concept=self.concept)]))
                self.assertEqual(result["updated_count"], 1)
                bank.refresh_from_db()
                self.assertTrue(bank.is_refund)
                self.assertIsNone(bank.house_id)
                self.assertEqual(bank.concept, self.concept)
                self.assertEqual(bank.description, "Nota manual")
                self.assertEqual(bank.metadata, {"manual": True})
                self.assertTrue(bank.is_reviewed)
                self.assertEqual(
                    import_bank_zip(bank_zip([bank_row(concept=self.concept)]))[
                        "skipped_count"
                    ],
                    1,
                )
                bank.delete()

    def test_refund_reclassification_rolls_back_with_other_bank_conflicts(self):
        import_bank_zip(bank_zip())
        bank = BankTransaction.objects.get(bank_receipt="100")
        bank.house = self.house
        bank.save()
        before = list(BankTransaction.objects.order_by("pk").values())
        with self.assertRaises(BankImportError):
            import_bank_zip(
                bank_zip(
                    [
                        bank_row(concept=self.concept),
                        bank_row("101"),
                        bank_row("seed", credit="99.00"),
                    ]
                )
            )
        self.assertEqual(list(BankTransaction.objects.order_by("pk").values()), before)
        with (
            patch("treasury.bank_import.assign_house", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            import_bank_zip(bank_zip([bank_row(concept=self.concept), bank_row("101")]))
        self.assertEqual(list(BankTransaction.objects.order_by("pk").values()), before)

    def test_detection_requires_credit_and_prefix_without_requiring_colon(self):
        for concept, debit, credit, expected in [
            ("Devolución de SPEI parcial", "", "10.00", True),
            ("Devolución de SPEI: prueba", "10.00", "", False),
            ("Otra Devolución de SPEI", "", "10.00", False),
        ]:
            with self.subTest(concept=concept, debit=debit):
                bank = read_bank_zip(
                    bank_zip([bank_row(concept=concept, debit=debit, credit=credit)]),
                    "test",
                )[0]
                self.assertIs(bank.is_refund, expected)


class RefundAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = get_user_model().objects.create_user(username="refund-editor")
        cls.editor.user_permissions.add(
            Permission.objects.get(
                codename="change_banktransaction", content_type__app_label="treasury"
            )
        )
        cls.reader = get_user_model().objects.create_user(username="refund-reader")
        cls.house = House.objects.create(number=6101)
        cls.debit = cls.bank("DEBIT", "100.00")
        cls.other_debit = cls.bank("DEBIT", "-200.00")
        cls.refund = cls.bank("CREDIT", "40.00", is_refund=True)
        cls.other_refund = cls.bank("CREDIT", "60.00", is_refund=True)

    @classmethod
    def bank(cls, line_type, amount, **values):
        return BankTransaction.objects.create(
            bank_account="001",
            bank_receipt=str(BankTransaction.objects.count() + 1),
            line_type=line_type,
            amount=amount,
            balance="100.00",
            transaction_timestamp=datetime(2026, 11, 1, tzinfo=UTC),
            concept="Concepto bancario completo",
            **values,
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.editor)

    def url(self, bank):
        return f"/api/bank-transaction/{bank.pk}/"

    def test_multiple_partial_refunds_detail_change_and_removal(self):
        for bank in [self.refund, self.other_refund]:
            response = self.client.patch(
                self.url(bank),
                {"related_bank_transaction": self.debit.pk},
                format="json",
            )
            self.assertEqual(response.status_code, 200)
        detail = self.client.get(self.url(self.refund)).json()
        self.assertEqual(detail["related_bank_transaction"], self.debit.pk)
        self.assertEqual(
            detail["related_bank_transaction_detail"]["concept"], self.debit.concept
        )
        self.assertEqual(detail["related_bank_transaction_detail"]["amount"], "100.00")
        self.assertEqual(
            {
                row["id"]
                for row in self.client.get(self.url(self.debit)).json()["refunds"]
            },
            {self.refund.pk, self.other_refund.pk},
        )
        for target in [self.other_debit.pk, None]:
            response = self.client.patch(
                self.url(self.refund),
                {"related_bank_transaction": target},
                format="json",
            )
            self.assertEqual(response.status_code, 200)
            self.refund.refresh_from_db()
            self.assertEqual(self.refund.related_bank_transaction_id, target)
        self.assertEqual(
            self.client.get(self.url(self.other_debit)).json()["refunds"], []
        )
        self.assertEqual(
            [
                row["id"]
                for row in self.client.get(self.url(self.debit)).json()["refunds"]
            ],
            [self.other_refund.pk],
        )

    def test_invalid_targets_sources_house_and_flag_are_rejected(self):
        invalid_targets = [
            self.refund,
            self.bank("CREDIT", "10.00"),
            self.bank("COMMISSION", "10.00"),
            self.bank("COMMISSION_VAT", "10.00"),
        ]
        for target in [bank.pk for bank in invalid_targets] + [999999]:
            response = self.client.patch(
                self.url(self.refund),
                {"related_bank_transaction": target},
                format="json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("related_bank_transaction", response.json())
        for source in [self.debit, *invalid_targets[1:]]:
            response = self.client.patch(
                self.url(source),
                {"related_bank_transaction": self.debit.pk},
                format="json",
            )
            self.assertEqual(response.status_code, 400)
        for payload in [{"house": self.house.pk}, {"is_refund": False}]:
            response = self.client.patch(self.url(self.refund), payload, format="json")
            self.assertEqual(response.status_code, 400)
        self.refund.refresh_from_db()
        self.assertTrue(self.refund.is_refund)
        self.assertIsNone(self.refund.house_id)
        self.assertIsNone(self.refund.related_bank_transaction_id)
        response = self.client.patch(
            self.url(self.refund),
            {"house": None, "description": "Revisada"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_readers_can_view_relationships_but_cannot_edit(self):
        self.client.force_authenticate(self.reader)
        self.assertEqual(self.client.get(self.url(self.debit)).status_code, 200)
        self.assertEqual(
            self.client.patch(
                self.url(self.refund),
                {"related_bank_transaction": self.debit.pk},
                format="json",
            ).status_code,
            403,
        )


class RefundMigrationTests(TransactionTestCase):
    def test_migration_defaults_do_not_reclassify_historical_transactions(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = [("treasury", "0004_chargetype_is_active")]
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        house = apps.get_model("treasury", "House").objects.create(number=6101)
        bank = apps.get_model("treasury", "BankTransaction").objects.create(
            bank_account="001",
            bank_receipt="historical",
            line_type="CREDIT",
            transaction_timestamp=datetime(2026, 11, 1, tzinfo=UTC),
            amount="10.00",
            balance="100.00",
            concept="Devolución de SPEI: histórica",
            house_id=house.pk,
        )
        original = (
            apps.get_model("treasury", "BankTransaction")
            .objects.values()
            .get(pk=bank.pk)
        )
        after = [("treasury", "0005_banktransaction_refunds")]
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        migrated = (
            apps.get_model("treasury", "BankTransaction")
            .objects.values()
            .get(pk=bank.pk)
        )
        self.assertEqual(
            migrated,
            {**original, "is_refund": False, "related_bank_transaction_id": None},
        )
