from __future__ import annotations

import re
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


class CostingRulesWebTest(WebAppTestBase):
    def test_rules_navigation_and_content_follow_cost_permissions(self):
        from app.modules.admin.factory import get_admin_service

        self.client = self.web.app.test_client()
        anonymous = self.client.get("/costs/rules", headers={"Accept": "application/json"})
        self.assertEqual(anonymous.status_code, 401)
        self.login()
        with self.client.session_transaction() as state:
            actor = state["user_id"]
        levels = ("view_costs", "view_cost_list_full", "view_cost_details", "manage_costs")
        for level in range(5):
            with self.subTest(level=level):
                name = "rules-reader-" + uuid4().hex[:8]
                get_admin_service().save_user(
                    {"username": name, "display_name": name, "password": "rules-reader-test",
                     "role": "viewer", "active": "1", "permission_overrides": dict.fromkeys(levels[:level], "allow")},
                    actor="007", actor_user_id=actor,
                )
                client = self.web.app.test_client()
                self.assertEqual(client.post("/login", data={"username": name, "password": "rules-reader-test"}).status_code, 302)
                response = client.get("/costs/rules", headers={"Accept": "application/json"} if level == 0 else {})
                if level == 0:
                    self.assertEqual(response.status_code, 403)
                    self.assertNotIn('href="/costs/rules"', client.get("/products").get_data(as_text=True))
                    continue
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                nav = re.search(r"<nav\b.*?</nav>", body, re.S).group()
                self.assertIn('href="/costs">成本核算</a>', nav)
                self.assertIn('aria-current="page" href="/costs/rules">核算规则</a>', nav)
                self.assertNotIn("展开成本核算导航", nav)
                self.assertNotIn("<button", nav.split("data-nav-link-menu>", 1)[1].split("</div>", 1)[0])
                self.assertIn('data-page="costing.rules"', body)
                for label in ("最低含税售价", "建议含税单价", "元/件"):
                    self.assertIn(label, body)
                for explanation in ("售价使用说明", "含税售价参考下限", "请有成本明细权限的同事核对"):
                    self.assertEqual(explanation in body, level == 1)
                for detail in ("直接金额", "按件计算", "按重量计算", "按重量运费", "包装分摊", "调整 / 返还",
                               "明细合计 − 实际废料抵减额", "手动建议价不改变成本和最低含税售价", "27.50", "自制冲压件缺净重时，可手填整单实际抵减额", "外购焊接总成",
                               "抵减后成本", "÷ 0.8", "× 1.1", "7.85", "只合计可计算的行", "明确填写的 0 参与计算",
                               "球头仅列 5 元表面处理时"):
                    self.assertEqual(detail in body, level >= 2, detail)
                for detail in ("制造成本", "整行合计金额", "手填的焊接件本体净重", "不参与冲压废料抵减",
                               "装箱数须大于 0", "确认无抵减时填 0", "不再乘用量或除以装箱数",
                               "点击「冲压件取重」确认材料来源", "同码多条时请核对后选择"):
                    self.assertEqual(detail in body, level >= 2, detail)
                for detail in ("每行只选一个类别", "规格单独填写", "修改项目名称不会改变类别",
                               "上一行、项目名称或产品类型", "只有类别决定", "再选外购球座，费用仍归外包装",
                               "请手动拆行，暂估也一样", "外包装 1.20 元、成品运费 1.80 元",
                               "共用装箱费请选择包装公共工费", "单件委外加工费", "12.50 元", "两件计 25.00 元",
                               "包装和运费可以不列，也可以明确填 0", "同码新料不会自动替换", "手填重量不沿用旧废料重量",
                               "手填编码不会建立按件引用", "特殊用途请在选件后输入并确认类别", "只改用量会沿用已存单价",
                               "预览和保存会复核供应商单价", "复制后须重新确认", "详情页只更新当前成本单",
                               "组件取子单已保存的制造成本", "更新全部成本单", 'href="/tubes/costs"'):
                    self.assertEqual(detail in body, level >= 3, detail)
                self.assertNotIn("核定成本", body)
                self.assertNotIn("补齐前不能用于报价", body)
                self.assertNotIn("缺少本体明细", body)
                self.assertNotIn("组合报价", body)
                self.assertNotIn("供货组合", body)
                self.assertNotIn("按焊接件报价", body)
                self.assertNotIn("焊接管只计材料成本", body)
                self.assertNotIn("data-record=", body)
