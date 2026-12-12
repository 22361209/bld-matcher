from __future__ import annotations

import re

from tests.web_app_test_base import WebAppTestBase


class AssemblyConflictTests(WebAppTestBase):
    def setUp(self):
        self.login()

    def editor(self, code):
        response = self.client.get("/materials/items", query_string={"mode": "assembly", "selected": code})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def versions(self, code):
        versions = dict(re.findall(r'name="(revision|structure_revision)" value="([^"]+)"', self.editor(code)))
        self.assertEqual(set(versions), {"revision", "structure_revision"})
        return versions

    def removal_version(self, code):
        return self.edit_revision(f"/materials/items?mode=detail&selected={code}")

    def link_version(self, parent, code):
        return self.edit_revision(f"/materials/items?mode=usage&parent={parent}&selected={code}")

    def save(self, code, name, **fields):
        response = self.client.post("/materials/bom/save", data={
            "action": "assembly_save", "mode": "assembly", "code": code, "name": name, **fields,
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_duplicate_new_form_does_not_overwrite_existing_assembly_or_remove_links(self):
        code = "W-RACE"
        self.assertNotIn('name="revision"', self.editor(""))
        self.assertIn("母件及子件清单已保存", self.save(
            code, "先保存", child_code=["KA-RACE"], child_qty=["2"], new_name=["主板"],
            new_kind=["冲压件"], new_spec=["3.5×416×126"], new_pieces=["4"],
        ))
        original = self.versions(code)
        for submitted in (code, code.lower()):
            self.assertIn("母件编码已存在", self.save(submitted, "后保存"))
        self.assertEqual(self.versions(code), original)
        page = self.editor(code)
        self.assertIn('name="name" required value="先保存"', page)
        self.assertIn('name="child_code" value="KA-RACE"', page)
        self.assertIn('value="2" aria-label="KA-RACE 装配用量"', page)

    def test_edit_requires_both_current_versions_and_allows_a_fresh_save(self):
        code = "W-EDIT-RACE"
        self.save(code, "原始")
        original = self.versions(code)
        for key in original:
            self.assertIn("重新打开", self.save(code, "不完整", **{key: original[key]}))
            self.assertIn("重新打开", self.save(code, "空值", **{**original, key: ""}))
        self.assertIn("母件及子件清单已保存", self.save(code, "更新后", **original))
        self.assertIn("重新打开", self.save(code, "旧窗口", **original))
        self.assertIn('name="name" required value="更新后"', self.editor(code))

    def test_old_edit_does_not_recreate_deleted_assembly(self):
        code = "W-DELETE-RACE"
        self.save(code, "待删除")
        versions = self.versions(code)
        self.client.post("/materials/bom/save", data={
            "action": "delete", "code": code, "revision": self.removal_version(code),
        })
        self.assertIn("母件已删除", self.save(code, "旧窗口", **versions))
        self.assertNotIn('name="revision"', self.editor(code))

    def test_removing_earlier_child_invalidates_the_whole_open_list(self):
        code = "W-LINK-RACE"
        self.save(code, "两个子件", child_code=["W-OLDER", "W-NEWER"], child_qty=["2", "3"],
                  new_name=["早", "晚"], new_kind=["焊接件", "焊接件"])
        versions = self.versions(code)
        self.client.post("/materials/bom/save", data={
            "action": "remove", "parent": code, "code": "W-OLDER", "revision": self.link_version(code, "W-OLDER")
        })
        self.assertIn("重新打开", self.save(code, "旧清单", **versions))
        current = self.versions(code)
        self.assertEqual(current["revision"], versions["revision"])
        self.assertNotEqual(current["structure_revision"], versions["structure_revision"])
        self.assertIn('name="child_code" value="W-NEWER"', self.editor(code))
        self.assertIn("母件及子件清单已保存", self.save(
            code, "新清单", child_code=["W-NEWER"], child_qty=["4"], **current,
        ))
        self.assertIn('value="4" aria-label="W-NEWER 装配用量"', self.editor(code))

    def test_quantity_change_outside_editor_prevents_stale_save(self):
        code = "W-QTY-RACE"
        self.save(code, "母件", child_code=["W-QTY-CHILD"], child_qty=["2"],
                  new_name=["子件"], new_kind=["焊接件"])
        versions = self.versions(code)
        self.client.post("/materials/bom/save", data={
            "action": "usage", "parent": code, "code": "W-QTY-CHILD", "qty": "7", "active": "1",
            "revision": self.link_version(code, "W-QTY-CHILD"),
        })
        self.assertIn("重新打开", self.save(
            code, "旧用量", child_code=["W-QTY-CHILD"], child_qty=["2"], **versions,
        ))
        self.assertIn('value="7" aria-label="W-QTY-CHILD 装配用量"', self.editor(code))

    def test_unversioned_actions_and_stale_cascade_delete_do_not_remove_new_usage(self):
        code, child = "W-CASCADE", "KA-CASCADE"
        self.save(code, "母件", child_code=[child], child_qty=["2"], new_name=["主板"],
                  new_kind=["冲压件"], new_spec=["3.5×416×126"], new_pieces=["4"])
        versions = {key: self.removal_version(key) for key in (code, child)}
        usage = {"parent": code, "code": child, "qty": "7", "active": "1"}
        for action in ("edit", "usage", "remove", "restore", "delete"):
            response = self.client.post("/materials/bom/save", data={**usage, "action": action}, follow_redirects=True)
            self.assertIn("页面缺少版本", response.text)
        self.client.post("/materials/bom/save", data={
            "action": "usage", **usage, "revision": self.link_version(code, child),
        })
        for key, old in versions.items():
            response = self.client.post("/materials/bom/save", data={
                "action": "delete", "code": key, "revision": old,
            }, follow_redirects=True)
            self.assertIn("物料或关联清单已变化", response.text)
        self.assertIn('value="7" aria-label="KA-CASCADE 装配用量"', self.editor(code))
