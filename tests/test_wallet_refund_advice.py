import unittest
from types import SimpleNamespace

from app.services.wallet_refund_advice import project_refund_sources


class WalletRefundAdviceTests(unittest.TestCase):
    def project(self, events, *, opening=0, debt=0, balance=None, review=False):
        rows, paid = [], {}
        current = opening
        for index, event in enumerate(events, 1):
            kind, amount, *reference = event
            ref = str(reference[0]) if reference else None
            source = "epay_recharge" if kind == "recharge" else "agent_order" if kind in {"purchase", "refund"} else None
            row = SimpleNamespace(id=index, ledger_type=kind, amount=amount, balance_before=current,
                balance_after=current + amount, reference_type=source, reference_id=ref,
                idempotency_key=f"epay:{ref}" if kind == "recharge" else f"test:{index}")
            current += amount
            rows.append(row)
            if kind == "recharge":
                paid[ref] = {"amount": amount}
        return project_refund_sources(rows, paid, balance=current if balance is None else balance,
                                      debt=debt, review_required=review)

    def test_spend_uses_principal_first_not_lifetime_earnings_subtraction(self):
        result = self.project([("recharge", 10000, 1), ("commission", 5000),
                               ("purchase", -12000, 10), ("recharge", 10000, 2)])
        self.assertEqual((result["principal_minor"], result["earnings_minor"], result["suggested_minor"]),
                         (10000, 3000, 10000))

    def test_partial_and_full_refunds_do_not_launder_commissions(self):
        events = [("recharge", 10000, 1), ("referral_reward", 5000), ("purchase", -12000, 10)]
        result = self.project(events + [("refund", 1500, 10)])
        self.assertEqual((result["principal_minor"], result["earnings_minor"]), (0, 4500))
        result = self.project(events + [("refund", 1500, 10), ("refund", 10500, 10)])
        self.assertEqual((result["principal_minor"], result["earnings_minor"]), (10000, 5000))

    def test_gifts_opening_cdks_and_unmatched_refunds_are_not_cash(self):
        result = self.project([("admin_adjust", 5000), ("cdk_redeem", 2000),
                               ("refund", 1000, 42)], opening=9000)
        self.assertEqual(result["suggested_minor"], 0)
        self.assertEqual(result["unverified_minor"], 17000)
        self.assertEqual(result["status"], "partial")

    def test_unverified_balance_explains_each_non_cash_source(self):
        result = self.project([
            ("admin_adjust", 5000),
            ("cdk_redeem", 2000),
            ("external_cdk_credit", 3000),
        ])
        self.assertEqual(
            {
                row["key"]: (row["label"], row["amount_minor"], row["included"])
                for row in result["unverified_breakdown"]
            },
            {
                "manual": ("人工调账", 5000, False),
                "cdk": ("CDK / 卡密入账", 2000, False),
                "imported": ("导入余额", 3000, False),
            },
        )

    def test_debt_subtracted_but_frozen_cdk_is_not_exposed_as_cash(self):
        result = self.project([("recharge", 10000, 1), ("cdk_issue", -3000)], debt=2500)
        self.assertEqual(result["suggested_minor"], 4500)
        result = self.project([("recharge", 10000, 1), ("commission_debt_repayment", -2000)])
        self.assertEqual(result["suggested_minor"], 8000)

    def test_inconsistent_wallet_or_review_blocks_suggestion(self):
        for values in ({"balance": 20000}, {"review": True}):
            with self.subTest(values=values):
                result = self.project([("recharge", 10000, 1)], **values)
                self.assertIsNone(result["suggested_minor"])
                self.assertEqual(result["status"], "review_required")

    def test_duplicate_topup_reference_is_not_credited_twice(self):
        result = self.project([("recharge", 10000, 1), ("recharge", 10000, 1)])
        self.assertEqual(result["suggested_minor"], 10000)
        self.assertEqual(result["unverified_minor"], 10000)

    def test_zero_wallet_and_unexplained_opening(self):
        self.assertEqual(self.project([])["suggested_minor"], 0)
        self.assertIsNone(self.project([], opening=5000)["suggested_minor"])
