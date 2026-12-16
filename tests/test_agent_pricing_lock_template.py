"""Render real pricing template with synthetic products, without any backend."""
from pathlib import Path
from html.parser import HTMLParser
import unittest

from jinja2 import Environment, FileSystemLoader, select_autoescape


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class AgentPricingLockTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        paths = [root / "app/templates"]
        # The patch bundle can be tested before overlaying into the full release.
        if not (paths[0] / "agent/agent_base.html").exists():
            paths.append(root.parent / "release/app/templates")
        cls.env = Environment(loader=FileSystemLoader(paths), autoescape=select_autoescape(("html", "xml")))

    def render(self, **values):
        return self.env.get_template("agent/pricing.html").render(
            direct_count=3, pricing=[{
                "product_id": 7, "product_name": "标准席位", "agent_price_minor": 1200,
                "outbound_price_yuan": "99.00", "outbound_rule": "历史成交价 ¥99.00",
                "has_product_override": True,
            }], **values,
        )

    def test_locked_prices_cannot_submit_or_reset_even_if_old_override_is_present(self):
        html = self.render(markup_disabled=True)
        tags = Elements(html).tags
        self.assertIn("平台已禁止会员加价；您的采购价仍按会员等级优惠计算", html)
        self.assertIn("历史定价规则已保留，当前不参与下级定价", html)
        self.assertNotIn("加价不设上限", html)
        self.assertNotIn("历史成交价 ¥99.00", html)
        self.assertNotIn('value="99.00"', html)
        self.assertIn("12.00 积分", html)
        self.assertFalse(any(tag == "form" and attrs.get("action") == "/agent/pricing" for tag, attrs in tags))
        self.assertFalse(any(attrs.get("name") == "fixed_price_yuan" for _, attrs in tags))
        self.assertFalse(any(attrs.get("data-url", "").endswith("/inherit") for _, attrs in tags))
        self.assertTrue(any(tag == "button" and attrs.get("title") == "平台已禁止会员加价" and "disabled" in attrs for tag, attrs in tags))

    def test_unlocked_page_keeps_edit_and_reset_workflow(self):
        html = self.render(markup_disabled=False)
        self.assertIn('action="/agent/pricing"', html)
        self.assertIn('name="fixed_price_yuan"', html)
        self.assertIn('data-url="/agent/pricing/7/inherit"', html)
        self.assertIn('value="99.00"', html)
        self.assertNotIn("已启用平台统一定价", html)

    def test_missing_flag_remains_compatible_with_previous_context(self):
        self.assertIn('action="/agent/pricing"', self.render())


if __name__ == "__main__":
    unittest.main()
