import contextlib
import io
import unittest
from unittest import mock

from support import WF
from omi_hub.application import items, views
from omi_hub.cli.main import main
from omi_hub.domain.errors import RuleError
CFG = {}
FIELD_KEY = {"Status": "status", "Rework Count": "rework_count", "Blocked Reason": "blocked_reason"}


class FakeGh:
    """GitHub trong bộ nhớ, đủ cho các lệnh move/rework/block."""

    def __init__(self):
        self.issues, self.notes, self.assigned, self.blockers = {}, {}, [], {}

    def add(self, n, type_, status, parent=None, state="OPEN", prs=(), body="", labels=()):
        self.issues[n] = {"number": n, "id": f"N{n}", "title": f"#{n}", "type": type_, "status": status,
                          "parent": parent, "state": state, "state_reason": None, "prs": list(prs),
                          "body": body, "rework_count": 0, "blocked_reason": None,
                          "open_blockers": 0, "milestone": "v1", "labels": list(labels)}

    def issue_snapshot(self, cfg, n):
        s = dict(self.issues[n], item_id=f"I{n}" if self.issues[n].get("in_project", True) else None)
        s["open_blockers"] += sum(self.issues[b]["state"] == "OPEN" for b in self.blockers.get(n, []))
        p = self.issues.get(s["parent"])
        s["parent"] = {"number": p["number"], "type": p["type"], "status": p["status"]} if p else None
        s["children"] = [{"number": c["number"], "title": c["title"], "type": c["type"], "status": c["status"], "state": c["state"]}
                         for c in self.issues.values() if c["parent"] == n]
        return s

    def set_field(self, cfg, item_id, field, value):
        self.issues[int(item_id[1:])][FIELD_KEY[field]] = value

    def clear_field(self, cfg, item_id, field):
        self.set_field(cfg, item_id, field, None)

    def comment(self, cfg, n, body):
        self.notes.setdefault(n, []).append(body)

    def comments(self, cfg, n):
        return self.notes.get(n, [])

    def close(self, cfg, n, reason):
        self.issues[n]["state"] = "CLOSED"

    def assign_self(self, cfg, n):
        self.assigned.append(n)

    def milestone_open_issues(self, cfg, title):
        return sum(1 for i in self.issues.values() if i["milestone"] == title and i["state"] == "OPEN")

    def issue_db_id(self, cfg, n):
        return n

    def add_blocked_by(self, cfg, n, db_id):
        self.blockers.setdefault(n, []).append(db_id)

    def marked_comment(self, cfg, n, name):
        for i, c in reversed(list(enumerate(self.notes.get(n, [])))):
            if f"<!-- omi:{name} -->" in c:
                return i, c
        return None, None

    def upsert_comment(self, cfg, n, cid, body):
        if cid is None:
            self.comment(cfg, n, body)
        else:
            self.notes[n][cid] = body

    def blocker_numbers(self, cfg, n):
        return list(self.blockers.get(n, []))

    def update_body(self, cfg, n, body, title=None):
        self.issues[n]["body"] = body
        if title:
            self.issues[n]["title"] = title

    def open_issue_by_title(self, cfg, title):
        return next((n for n, i in self.issues.items() if i["title"] == title and i["state"] == "OPEN"), None)

    def add_sub_issue(self, cfg, parent, db_id):
        self.issues[db_id]["parent"] = parent

    def add_to_project(self, cfg, node_id):
        n = int(node_id[1:])
        self.issues[n]["in_project"] = True
        return f"I{n}"

    def open_dependents(self, cfg, n):
        return [d for d, bs in self.blockers.items() if n in bs and self.issues[d]["state"] == "OPEN"]


MERGED = [{"number": 99, "state": "MERGED", "merged": True}]


class TestFlow(unittest.TestCase):
    def test_bug194_cancel_survives_project_close_workflow(self):
        self.g.add(2, "Functional Requirement", "Approved")
        self.g.add(450, "Task", "Draft", parent=2)
        set_field, close = self.g.set_field, self.g.close
        late = []
        self.g.close = lambda cfg, n, r: (close(cfg, n, r), late.append(n))
        def snap(cfg, n, orig=self.g.issue_snapshot):  # workflow "Item closed" chạy trễ: set Done sau lần set của ta
            while late:
                set_field(cfg, f"I{late.pop()}", "Status", "Done")
            return orig(cfg, n)
        self.g.issue_snapshot = snap
        with mock.patch.object(items, "STATUS_WAIT", (2,)), mock.patch.object(items.time, "sleep"),                 mock.patch("builtins.print"):
            items.move(CFG, WF, 450, "Cancelled", "không cần")
        self.assertEqual((self.g.issues[450]["status"], self.g.issues[450]["state"]), ("Cancelled", "CLOSED"))

    def test_bug194_block_by_on_draft_only_links(self):
        self.g.add(2, "Functional Requirement", "Approved")
        self.g.add(450, "Task", "Draft", parent=2)
        self.g.add(454, "Task", "Ready", parent=2)
        with mock.patch("builtins.print"):
            self.assertEqual(items.block(CFG, WF, 450, by=454), "Draft")
        self.assertEqual((self.g.issues[450]["status"], self.g.blockers[450]), ("Draft", [454]))
        with mock.patch("builtins.print"):
            self.assertEqual(items.move(CFG, WF, 450, "Ready"), "Waiting")

    def setUp(self):
        self.real, self.g = items.gh, FakeGh()
        items.gh = self.g

    def tearDown(self):
        items.gh = self.real

    def st(self, n):
        return self.g.issues[n]["status"]

    def test_first_task_start_rolls_up_chain(self):
        self.g.add(1, "Epic", "Approved")
        self.g.add(2, "User Story", "Approved", parent=1)
        self.g.add(3, "Task", "Ready", parent=2)
        items.move(CFG, WF, 3, "In Progress")
        self.assertEqual((self.st(3), self.st(2), self.st(1)), ("In Progress", "In Progress", "In Progress"))
        self.assertEqual(self.g.assigned, [3])

    def test_last_task_done_moves_story_to_qa(self):
        self.g.add(1, "Epic", "In Progress")
        self.g.add(2, "User Story", "In Progress", parent=1)
        self.g.add(3, "Task", "In QA", parent=2, prs=MERGED)
        self.g.add(4, "Task", "Done", parent=2, state="CLOSED")
        items.move(CFG, WF, 3, "Done")
        self.assertEqual((self.st(3), self.g.issues[3]["state"]), ("Done", "CLOSED"))
        self.assertEqual(self.st(2), "In QA")
        self.assertEqual(self.st(1), "In Progress")

    def test_move_idempotent_still_rolls_up(self):
        self.g.add(2, "User Story", "In Progress")
        self.g.add(3, "Task", "Done", parent=2, state="CLOSED")  # PR merge + built-in workflow đã set Done
        items.move(CFG, WF, 3, "Done")
        self.assertEqual(self.st(2), "In QA")

    def test_story_done_closes_epic(self):
        self.g.add(1, "Epic", "In Progress")
        self.g.add(2, "User Story", "In QA", parent=1)
        items.move(CFG, WF, 2, "Done")
        self.assertEqual(self.st(1), "Done")

    def test_guard_blocks_done_without_merged_pr(self):
        self.g.add(2, "User Story", "In Progress")
        self.g.add(3, "Task", "In QA", parent=2)
        with self.assertRaisesRegex(RuleError, "chưa merge"):
            items.move(CFG, WF, 3, "Done")
        self.assertEqual(self.st(3), "In QA")

    def test_story_done_blocked_by_child_added_during_qa(self):
        self.g.add(2, "User Story", "In QA")
        self.g.add(3, "Task", "Draft", parent=2)  # con thêm sau khi story vào QA
        with self.assertRaisesRegex(RuleError, "con chưa Done"):
            items.move(CFG, WF, 2, "Done")
        self.assertEqual(self.st(2), "In QA")

    def test_rework_counts_and_comments(self):
        self.g.add(2, "User Story", "In Progress")
        self.g.add(3, "Task", "In Review", parent=2)
        self.assertEqual(items.rework(CFG, WF, 3, "thiếu test"), "In Progress")
        self.assertEqual((self.st(3), self.g.issues[3]["rework_count"]), ("In Progress", 1))
        self.assertIn("omi:rework n=1 stage=review", self.g.notes[3][0])

    def test_rework_limit_blocks_then_unblock_returns_in_progress(self):
        self.g.add(2, "User Story", "In Progress")
        self.g.add(3, "Task", "In QA", parent=2)
        self.g.issues[3]["rework_count"] = 3
        self.assertEqual(items.rework(CFG, WF, 3, "vẫn fail"), "Blocked")
        self.assertEqual(self.st(3), "Blocked")
        self.assertTrue(self.g.issues[3]["blocked_reason"])
        items.unblock(CFG, WF, 3)
        self.assertEqual((self.st(3), self.g.issues[3]["blocked_reason"]), ("In Progress", None))

    def test_block_requires_reason(self):
        self.g.add(3, "Task", "Ready", parent=None)
        with self.assertRaisesRegex(RuleError, "--reason"):
            items.block(CFG, WF, 3)

    def test_block_by_goes_waiting_then_ready_when_blocker_done(self):  # Bug #119
        self.g.add(2, "User Story", "Approved")
        self.g.add(3, "Task", "In QA", parent=2, prs=MERGED)
        self.g.add(4, "Task", "Ready", parent=2)
        self.assertEqual(items.block(CFG, WF, 4, by=3), "Waiting")
        self.assertEqual(self.st(4), "Waiting")
        items.move(CFG, WF, 3, "Done")
        self.assertEqual(self.st(4), "Ready")

    def test_unblock_with_open_blocker_goes_waiting(self):  # Bug #119
        self.g.add(3, "Task", "Ready")
        self.g.add(4, "Task", "Ready")
        items.block(CFG, WF, 4, reason="chờ API", by=3)  # có --reason → Blocked
        self.assertEqual(self.st(4), "Blocked")
        self.assertEqual(items.unblock(CFG, WF, 4), "Waiting")

    def test_ac129_1_new_reuses_open_issue_and_fills_missing(self):
        self.g.add(1, "Functional Requirement", "Approved")
        self.g.add(7, "Task", None, body="x")
        self.g.issues[7].update(title="[Task] Thêm API", in_project=False)
        self.g.create_issue = mock.Mock(side_effect=AssertionError("không được tạo trùng"))
        with mock.patch.object(items, "load_templates", return_value={"Task": {"title": {}, "sections": []}}), \
                mock.patch.object(items, "check_template", return_value=[]), mock.patch("builtins.print"):
            n = items.new_item(CFG, WF, "Task", "Thêm API", parent=1)
        self.assertEqual(n, 7)
        self.assertEqual((self.g.issues[7]["parent"], self.st(7), self.g.issues[7]["in_project"]), (1, "Draft", True))

    def test_new_same_title_other_parent_creates(self):  # Bug #215
        self.g.add(1, "Functional Requirement", "Done")
        self.g.add(2, "Functional Requirement", "Approved")
        self.g.add(7, "Task", "Draft", parent=1)
        self.g.issues[7]["title"] = "[Task] Thêm API"
        with mock.patch.object(items, "load_templates", return_value={"Task": {"title": {}, "sections": []}}),                 mock.patch.object(items, "check_template", return_value=[]), mock.patch("builtins.print"):
            self.g.create_issue = mock.Mock(side_effect=RuntimeError("tạo mới"))
            with self.assertRaisesRegex(RuntimeError, "tạo mới"):  # không gộp vào #7 của parent khác
                items.new_item(CFG, WF, "Task", "Thêm API", parent=2)

    def test_new_cr_reopens_done_epic(self):  # Bug #217
        self.g.add(1, "Epic", "Done")
        self.g.issues[1]["state"] = "CLOSED"
        self.g.add(7, "Change Request", "Triage", parent=1)
        self.g.issues[7]["title"] = "[Change Request] Đổi stack"
        self.g.reopen = lambda cfg, n: self.g.issues[n].update(state="OPEN")
        with mock.patch.object(items, "load_templates", return_value={"Change Request": {"title": {}, "sections": []}}),                 mock.patch.object(items, "check_template", return_value=[]), mock.patch("builtins.print"):
            self.assertEqual(items.new_item(CFG, WF, "Change Request", "Đổi stack", parent=1, affects=[1],
                                            milestone="v1"), 7)
        self.assertEqual((self.st(1), self.g.issues[1]["state"]), ("In Progress", "OPEN"))

    def test_split_task_chains_parts_and_cancels(self):  # Bug #220
        self.g.add(1, "Functional Requirement", "In Progress")
        self.g.add(5, "Task", "Ready")
        self.g.add(7, "Task", "Ready", parent=1, body="### Việc cần làm\nlớn\n\n<!-- omi:key=T1 -->")
        self.g.add(9, "Task", "Waiting", parent=1)
        self.g.blockers = {7: [5], 9: [7]}

        def create(cfg, title, body, type_, milestone):
            n = max(self.g.issues) + 1
            self.g.add(n, type_, None, body=body)
            self.g.issues[n].update(title=title, in_project=False)
            return {"number": n, "id": n, "node_id": f"N{n}"}
        self.g.create_issue = create
        with mock.patch.object(items, "load_templates", return_value={"Task": {"title": {}, "sections": []}}), \
                mock.patch.object(items, "check_template", return_value=[]), mock.patch("builtins.print"):
            a, b = items.split(CFG, WF, 7, ["Phần 1", "Phần 2"])
        self.assertEqual((self.g.blockers[a], self.g.blockers[b], self.g.blockers[9]), ([5], [a], [7, b]))
        self.assertEqual((self.st(a), self.st(b), self.st(7), self.st(9)), ("Waiting", "Waiting", "Cancelled", "Waiting"))
        self.assertEqual((self.g.issues[a]["parent"], self.g.issues[a]["body"]), (1, "### Việc cần làm\nlớn"))
        self.assertIn(f"Chia thành #{a}, #{b}", self.g.notes[7][-1])

    def test_ac129_2_move_from_no_status_only_to_initial(self):
        self.g.add(7, "Task", None)
        with self.assertRaisesRegex(RuleError, "chỉ chuyển được về 'Draft'"):
            items.move(CFG, WF, 7, "Ready")
        with mock.patch("builtins.print"):
            items.move(CFG, WF, 7, "Draft")
        self.assertEqual(self.st(7), "Draft")

    def test_ac129_3_new_blocked_by_links_and_waits_on_approve(self):
        self.g.add(1, "Functional Requirement", "Approved")
        self.g.add(4, "Task", "Ready", parent=1)
        self.g.add(7, "Task", "Draft", parent=1)
        self.g.issues[7]["title"] = "[Task] Thêm API"
        with mock.patch.object(items, "load_templates", return_value={"Task": {"title": {}, "sections": []}}), \
                mock.patch.object(items, "check_template", return_value=[]), mock.patch("builtins.print"):
            n = items.new_item(CFG, WF, "Task", "Thêm API", parent=1, blocked_by=[4, 4])
            items.move(CFG, WF, n, "Ready")
        self.assertEqual((self.g.blockers[7], self.st(7)), ([4], "Waiting"))

    def test_ac129_4_edit_replaces_section_and_logs_cr(self):
        tpl = {"Task": {"sections": [{"heading": "Việc cần làm"}, {"heading": "Definition of done"}]}}
        self.g.add(5, "Change Request", "Approved")
        self.g.add(2, "Task", "Ready", body="### Việc cần làm\ncũ\n- a\n\n### Definition of done\n- [ ] x\n\n"
                                              "<!-- omi:key=E1.F1.T1 -->")
        with mock.patch.object(items, "load_templates", return_value=tpl), \
                mock.patch.object(items, "check_template", return_value=[]) as chk, mock.patch("builtins.print"):
            items.edit_item(CFG, 2, {"Việc cần làm": "mới"}, cr=5)
            b = self.g.issues[2]["body"]
            self.assertEqual(b, "### Việc cần làm\nmới\n\n### Definition of done\n- [ ] x\n\n<!-- omi:key=E1.F1.T1 -->\n")
            self.assertEqual(chk.call_args[0][3], b)  # kiểm template trên body mới
            self.assertIn("Change Request #5", self.g.notes[2][-1])
            with self.assertRaisesRegex(RuleError, "không có mục"):
                items.edit_item(CFG, 2, {"Không có": "x"})
            with self.assertRaisesRegex(RuleError, "không phải Change Request"):
                items.edit_item(CFG, 2, {"Việc cần làm": "x"}, cr=2)
            chk.return_value = ["Mục sai"]
            with self.assertRaisesRegex(RuleError, "Mục sai"):
                items.edit_item(CFG, 2, {"Việc cần làm": "y"})
        self.assertEqual(self.g.issues[2]["body"], b)  # template sai → không ghi

    def test_edit_title_adds_prefix(self):  # Bug #216
        self.g.add(2, "Task", "Ready", body="x")
        with mock.patch.object(items, "load_templates", return_value={"Task": {"sections": []}}),                 mock.patch.object(items, "check_template", return_value=[]) as chk, mock.patch("builtins.print"):
            items.edit_item(CFG, 2, {}, title="Phạm vi mới")
            with self.assertRaisesRegex(RuleError, "--field hoặc --title"):
                items.edit_item(CFG, 2, {})
        self.assertEqual((self.g.issues[2]["title"], chk.call_args[0][2]), ("[Task] Phạm vi mới", "[Task] Phạm vi mới"))

    def test_new_user_story_rejected(self):
        with self.assertRaisesRegex(RuleError, "không còn tạo mới"):
            items.new_item(CFG, WF, "User Story", "Khách có thể đặt hàng", parent=1)

    def test_cancel_requires_reason(self):
        self.g.add(3, "Task", "Ready")
        with self.assertRaisesRegex(RuleError, "--reason"):
            items.move(CFG, WF, 3, "Cancelled")

    def test_cr_done_writes_changelog_on_affected(self):
        self.g.add(1, "Epic", "In Progress")
        self.g.add(2, "User Story", "Done", parent=1, state="CLOSED")
        self.g.add(5, "Change Request", "In Progress", parent=1, body="x\n\n### Affects\n#2")
        self.g.add(6, "Task", "In QA", parent=5, prs=MERGED)
        items.move(CFG, WF, 6, "Done")
        self.assertEqual(self.st(5), "Done")
        self.assertIn("Change Request #5", self.g.notes[2][-1])
        self.assertEqual(self.st(1), "Done")

    def test_ready_with_open_blocker_goes_waiting_then_auto_ready(self):
        self.g.add(2, "User Story", "Approved")
        self.g.add(3, "Task", "In QA", parent=2, prs=MERGED)
        self.g.add(4, "Task", "Draft", parent=2)
        self.g.add(5, "Task", "Draft", parent=2)
        self.g.blockers = {4: [3], 5: [3, 6]}
        self.g.add(6, "Task", "Ready", parent=2)
        items.move(CFG, WF, 4, "Ready")
        items.move(CFG, WF, 5, "Ready")
        self.assertEqual((self.st(4), self.st(5)), ("Waiting", "Waiting"))
        items.move(CFG, WF, 3, "Done")
        self.assertEqual((self.st(4), self.st(5)), ("Ready", "Waiting"))  # #5 còn chờ #6
        self.assertIn("hết blocker (#3", self.g.notes[4][-1])
        with self.assertRaisesRegex(RuleError, "blocked-by đang mở"):
            items.move(CFG, WF, 5, "Ready")

    def test_milestone_ready_printed_once_when_last_issue_closes(self):
        self.g.add(1, "Epic", "In Progress")
        self.g.add(2, "Change Request", "In Progress", parent=1)
        self.g.add(3, "Task", "In QA", parent=2, prs=MERGED)
        self.g.add(4, "Task", "In QA", parent=2, prs=MERGED)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            items.move(CFG, WF, 3, "Done")
        self.assertNotIn("MILESTONE", out.getvalue())
        with contextlib.redirect_stdout(out):
            items.move(CFG, WF, 4, "Done")  # rollup đóng CR rồi Epic → milestone hết issue mở
        self.assertEqual(out.getvalue().count("MILESTONE v1 sẵn sàng release"), 1)


class TestViews(unittest.TestCase):
    ITEMS = [{"number": 1, "title": "[Epic] E", "status": "In Progress", "parent": None, "type": "Epic",
              "state": "OPEN", "open_blockers": 0, "priority": None, "milestone_due": None},
             {"number": 2, "title": "[Task] T", "status": "Ready", "parent": 1, "type": "Task",
              "state": "OPEN", "open_blockers": 0, "priority": "P1", "milestone_due": None},
             {"number": 9, "title": "OMI Audit", "status": None, "parent": None, "type": None,
              "state": "OPEN", "open_blockers": 0, "priority": None, "milestone_due": None}]

    def setUp(self):
        self.real = views.gh
        views.gh = mock.Mock(project_items=mock.Mock(return_value=self.ITEMS), AUDIT_TITLE="OMI Audit")

    def tearDown(self):
        views.gh = self.real

    def test_tree(self):
        self.assertEqual(views.tree(CFG), ["#1 [Epic] E — In Progress", "  #2 [Task] T — Ready"])
        with self.assertRaises(RuleError):
            views.tree(CFG, 5)

    def test_ac105_1_tree_shows_open_blockers(self):
        items = [dict(self.ITEMS[0]), dict(self.ITEMS[1], status="Waiting", blockers=[7, 8], open_blockers=2)]
        views.gh.project_items.return_value = items
        self.assertEqual(views.tree(CFG), ["#1 [Epic] E — In Progress", "  #2 [Task] T — Waiting ⛔ #7, #8"])

    def test_next(self):
        self.assertEqual(views.next_item(CFG, WF)["number"], 2)


class TestCli(unittest.TestCase):
    def test_template(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["template", "Task"]), 0)
        self.assertIn("### Việc cần làm", out.getvalue())


if __name__ == "__main__":
    unittest.main()
