from collections.abc import Mapping

from rest_framework import serializers

from treasury.models import BankTransaction, Charge, ChargeType, ExpenseType, House


class HouseSerializer(serializers.ModelSerializer):
    total_charges = serializers.DecimalField(
        max_digits=24, decimal_places=2, read_only=True
    )
    total_payments = serializers.DecimalField(
        max_digits=24, decimal_places=2, read_only=True
    )
    balance = serializers.DecimalField(max_digits=24, decimal_places=2, read_only=True)

    class Meta:
        model = House
        fields = ("id", "number", "total_charges", "total_payments", "balance")


class ChargeTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChargeType
        fields = ("id", "name", "is_active")


class ExpenseTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseType
        fields = ("id", "name")


class ChargeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Charge
        fields = (
            "id",
            "house",
            "charge_type",
            "period",
            "due_date",
            "amount",
            "description",
        )

    def validate_charge_type(self, value):
        if not value.is_active:
            raise serializers.ValidationError("Selecciona un tipo de cargo activo.")
        return value


class BulkChargeSerializer(ChargeSerializer):
    due_date = serializers.DateField()

    class Meta(ChargeSerializer.Meta):
        fields = ("charge_type", "period", "due_date", "amount", "description")

    def validate_period(self, value):
        if value.day != 1:
            raise serializers.ValidationError(
                "El periodo debe ser el primer día del mes."
            )
        return value

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            forbidden = set(data) - set(self.fields)
            if forbidden:
                raise serializers.ValidationError(
                    {
                        key: "Este campo no se admite en la generación masiva."
                        for key in sorted(forbidden)
                    }
                )
        return super().to_internal_value(data)


class BankTransactionSerializer(serializers.ModelSerializer):
    house_label = serializers.CharField(
        source="house.number", read_only=True, default=None
    )
    expense_type_label = serializers.CharField(
        source="expense_type.name", read_only=True, default=None
    )
    account_balance = serializers.DecimalField(
        source="balance", max_digits=18, decimal_places=2, read_only=True
    )

    class Meta:
        model = BankTransaction
        fields = (
            "id",
            "bank_account",
            "bank_receipt",
            "line_type",
            "transaction_timestamp",
            "amount",
            "balance",
            "account_balance",
            "concept",
            "house",
            "house_label",
            "expense_type",
            "expense_type_label",
            "description",
            "metadata",
            "is_reviewed",
            "is_refund",
            "related_bank_transaction",
        )
        read_only_fields = (
            "id",
            "bank_account",
            "bank_receipt",
            "line_type",
            "transaction_timestamp",
            "amount",
            "balance",
            "account_balance",
            "concept",
            "metadata",
            "is_refund",
        )

    def validate_house(self, value):
        if self.instance.is_refund and value is not None:
            raise serializers.ValidationError(
                "No se puede asignar una casa a una devolución SPEI."
            )
        return value

    def validate_related_bank_transaction(self, value):
        if (
            not self.instance.is_refund
            or self.instance.line_type != BankTransaction.LineType.CREDIT
        ):
            raise serializers.ValidationError(
                "El vínculo solo se puede asignar desde una devolución SPEI."
            )
        if value is not None and value.line_type != BankTransaction.LineType.DEBIT:
            raise serializers.ValidationError("Selecciona un movimiento de tipo DEBIT.")
        return value

    def to_internal_value(self, data):
        if isinstance(data, Mapping) and self.instance is not None:
            allowed = {"description", "is_reviewed"}
            if self.instance.line_type == BankTransaction.LineType.CREDIT:
                allowed.add("house")
                if self.instance.is_refund:
                    allowed.add("related_bank_transaction")
            else:
                allowed.add("expense_type")
            forbidden = set(data) - allowed
            if forbidden:
                raise serializers.ValidationError(
                    {
                        key: "Este campo no se puede modificar para este movimiento."
                        for key in sorted(forbidden)
                    }
                )
        return super().to_internal_value(data)


class BankTransactionReferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankTransaction
        fields = ("id", "line_type", "transaction_timestamp", "amount", "concept")


class BankTransactionDetailSerializer(BankTransactionSerializer):
    related_bank_transaction_detail = BankTransactionReferenceSerializer(
        source="related_bank_transaction", read_only=True
    )
    refunds = BankTransactionReferenceSerializer(many=True, read_only=True)

    class Meta(BankTransactionSerializer.Meta):
        fields = (
            *BankTransactionSerializer.Meta.fields,
            "related_bank_transaction_detail",
            "refunds",
        )
