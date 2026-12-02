"""Parse tham số và gọi use case. Lệnh mới đăng ký thêm ở đây khi task tương ứng làm xong."""
import argparse
import sys
import traceback
from pathlib import Path

from omi_hub.application import audit, doctor, feedback, handoff, items, pipeline, plans, release, setup, views
from omi_hub.application.workspace import load_cfg
from omi_hub.config import load_templates, load_workflow
from omi_hub.domain.errors import RuleError
from omi_hub.domain.templates import fill, skeleton
from omi_hub.infrastructure.github.client import GhError


def _num(s):
    return int(str(s).lstrip("#"))


def _nums(s):
    return [_num(x) for x in s.split(",") if x.strip()]


def build_parser():
    ap = argparse.ArgumentParser(prog="omi")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("--milestone")
    p.add_argument("--from-template", type=int)
    p.add_argument("--template-only", action="store_true")
    p.add_argument("--hub-repo", default="omi-home/omi-hub")
    p.add_argument("--test-cmd")
    p.add_argument("--lint-cmd")
    p.add_argument("--accept-cmd")
    p.add_argument("--repo-dir", default=".", help="repo git, tương đối với workspace (cwd)")
    sub.add_parser("doctor", help="kiểm workspace sau khi cập nhật plugin")
    p = sub.add_parser("handoff", help="cập nhật mục tự động của .omi/HANDOFF.md; `handoff note <text>` thêm ghi chú phiên")
    p.add_argument("action", nargs="?", choices=["note"])
    p.add_argument("text", nargs="?")
    p.add_argument("--wip", action="store_true", help="note: ghi đè ý định hiện tại trong checkpoint")
    p = sub.add_parser("feedback", help="ghi bug/improvement của plugin thành issue ở repo omi-hub")
    p.add_argument("title")
    p.add_argument("--body")
    p.add_argument("--kind", choices=["bug", "improve"], default="improve")
    p.add_argument("--cmd", dest="related_cmd", help="lệnh OMI_CLI liên quan")  # dest "cmd" trùng subparsers
    p = sub.add_parser("release")
    p.add_argument("--merge", action="store_true", help="merge PR release nếu owner org đã approve")
    p = sub.add_parser("new")
    p.add_argument("type")
    p.add_argument("title")
    p.add_argument("--parent", type=_num)
    p.add_argument("--affects", type=_nums, default=[])
    p.add_argument("--milestone")
    p.add_argument("--priority")
    p.add_argument("--estimate", type=float)
    p.add_argument("--body-file")
    p.add_argument("--field", action="append", default=[], help='"Tên mục=nội dung", lặp lại được')
    p.add_argument("--blocked-by", type=_num, action="append", default=[], help="issue chặn, lặp lại được")
    p = sub.add_parser("edit", help="thay mục body theo template và/hoặc title")
    p.add_argument("number", type=_num)
    p.add_argument("--field", action="append", default=[], help='"Tên mục=nội dung", lặp lại được')
    p.add_argument("--title", help="title mới (CLI tự thêm prefix loại)")
    p.add_argument("--cr", type=_num, help="Change Request gây ra thay đổi → comment changelog")
    p = sub.add_parser("move")
    p.add_argument("number", type=_num)
    p.add_argument("status")
    p.add_argument("--reason")
    p = sub.add_parser("split", help="chia Task thành các phần nối blocked-by, Task gốc → Cancelled")
    p.add_argument("number", type=_num)
    p.add_argument("--part", action="append", required=True, help="title một phần, theo thứ tự, lặp lại được")
    p = sub.add_parser("rework")
    p.add_argument("number", type=_num)
    p.add_argument("--reason", required=True)
    p = sub.add_parser("block")
    p.add_argument("number", type=_num)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--reason")
    g.add_argument("--by", type=_num)
    p = sub.add_parser("unblock")
    p.add_argument("number", type=_num)
    p = sub.add_parser("tree")
    p.add_argument("number", type=_num, nargs="?")
    sub.add_parser("next")
    p = sub.add_parser("apply")
    p.add_argument("plan")
    p.add_argument("--approve", action="store_true")
    p = sub.add_parser("audit")
    p.add_argument("--fix", action="store_true")
    p = sub.add_parser("plan-show")
    p.add_argument("plan")
    p = sub.add_parser("carry", help="Task Draft cũ → finding của parent, Task → Cancelled")
    p.add_argument("numbers", type=_num, nargs="+")
    p = sub.add_parser("submit")
    p.add_argument("number", type=_num)
    p.add_argument("--findings", help='mã "<p>.<i>,..." đã làm trong task này (đặt trong ngoặc kép)')
    p = sub.add_parser("finding-reopen", help="mở lại finding bị đánh dấu xong nhầm")
    p.add_argument("codes", help='"<p>.<i>,..."')
    p = sub.add_parser("finding-close", help="đóng finding không qua task (lỗi thời/không làm)")
    p.add_argument("codes", help='"<p>.<i>,..."')
    p.add_argument("--reason", required=True)
    p = sub.add_parser("finding-edit", help="sửa nội dung finding, giữ mã")
    p.add_argument("code", help='"<p>.<i>"')
    p.add_argument("text")
    for name in ("context", "qa", "accept", "pr-lint"):
        sub.add_parser(name).add_argument("number", type=_num)
    p = sub.add_parser("start")
    p.add_argument("number", type=_num, nargs="?")
    sub.add_parser("check")
    p = sub.add_parser("impact")
    p.add_argument("number", type=_num)
    p.add_argument("--post", action="store_true")
    p = sub.add_parser("template")
    p.add_argument("type")
    p = sub.add_parser("status")
    p.add_argument("--milestone")
    sub.add_parser("resume")
    p = sub.add_parser("review-done")
    p.add_argument("number", type=_num)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fail", help="blocker gộp ≤ 3 dòng → rework")
    g.add_argument("--override", help="bác BLOCKER sai (sau khi người dùng xác nhận): PASS kèm lý do, không rework")
    p.add_argument("--improve", action="append", default=[], help="IMPROVE → findings của parent (lặp lại được)")
    return ap


def run(a, wf):
    if a.cmd == "init":
        setup.init(wf, a.milestone, a.from_template, a.template_only, a.hub_repo,
                   a.test_cmd, a.lint_cmd, a.accept_cmd, a.repo_dir)
        return 0
    if a.cmd == "template":
        print(skeleton(load_templates(), a.type))
        return 0
    if a.cmd == "plan-show":
        return pipeline.plan_show(wf, a.plan)
    cfg = load_cfg()
    if a.cmd in ("check", "qa", "accept", "pr-lint"):
        return {"check": lambda: pipeline.check(cfg), "qa": lambda: pipeline.qa(cfg, wf, a.number),
                "accept": lambda: pipeline.accept(cfg, wf, a.number),
                "pr-lint": lambda: pipeline.pr_lint(cfg, a.number)}[a.cmd]()
    if a.cmd == "doctor":
        feedback.flush(cfg)
        return doctor.doctor(cfg)
    if a.cmd == "handoff":
        if a.action == "note":
            if not (a.text or "").strip():
                raise RuleError("Cần nội dung: `handoff note \"<text>\"`")
            handoff.note(cfg, a.text, wip=a.wip)
            return 0
        return handoff.handoff(cfg, wf)
    if a.cmd == "feedback":
        feedback.feedback(cfg, a.title, a.body, a.kind, a.related_cmd)
        return 0
    if a.cmd == "release":
        return release.release(cfg, a.merge)
    if a.cmd == "context":
        pipeline.context(cfg, a.number)
    elif a.cmd == "start":
        pipeline.start(cfg, wf, a.number)
    elif a.cmd == "carry":
        pipeline.carry(cfg, wf, a.numbers)
    elif a.cmd == "submit":
        pipeline.submit(cfg, wf, a.number, a.findings)
    elif a.cmd == "finding-reopen":
        pipeline.reopen_findings(cfg, a.codes)
    elif a.cmd == "finding-close":
        pipeline.close_findings(cfg, a.codes, a.reason)
    elif a.cmd == "finding-edit":
        pipeline.edit_finding(cfg, a.code, a.text)
    elif a.cmd == "impact":
        pipeline.impact(cfg, a.number, a.post)
    elif a.cmd == "status":
        print(views.status(cfg, wf, a.milestone))
    elif a.cmd == "resume":
        pipeline.resume(cfg, wf)
    elif a.cmd == "review-done":
        pipeline.review_done(cfg, wf, a.number, a.fail, a.improve, a.override)
    elif a.cmd == "new":
        body = (Path(a.body_file).read_text(encoding="utf-8") if a.body_file else
                fill(load_templates(), a.type, dict(f.split("=", 1) for f in a.field)))
        items.new_item(cfg, wf, a.type, a.title, a.parent, a.affects, a.milestone, a.priority, a.estimate, body,
                       blocked_by=a.blocked_by)
    elif a.cmd == "edit":
        items.edit_item(cfg, a.number, dict(f.split("=", 1) for f in a.field), a.cr, a.title)
    elif a.cmd == "move":
        if items.move(cfg, wf, a.number, a.status, a.reason) == "Cancelled":
            pipeline.auto_handoff(cfg, wf)
    elif a.cmd == "split":
        items.split(cfg, wf, a.number, a.part)
        pipeline.auto_handoff(cfg, wf)
    elif a.cmd == "rework":
        items.rework(cfg, wf, a.number, a.reason)
    elif a.cmd == "block":
        items.block(cfg, wf, a.number, a.reason, a.by)
    elif a.cmd == "unblock":
        items.unblock(cfg, wf, a.number)
    elif a.cmd == "apply":
        plans.apply(cfg, wf, a.plan, a.approve)
    elif a.cmd == "audit":
        return audit.audit(cfg, wf, a.fix)
    elif a.cmd == "tree":
        print("\n".join(views.tree(cfg, a.number)))
    elif a.cmd == "next":
        it = views.next_item(cfg, wf)
        print(f"#{it['number']} {it['title']}" if it else "Không có Task/Bug nào Ready.")
    return 0


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        # line_buffering: bị kill giữa chừng (timeout) vẫn giữ các dòng đã in, vd REVIEW của submit
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8")
    a = build_parser().parse_args(argv)
    try:
        return run(a, load_workflow())
    except (RuleError, OSError, ValueError) as e:  # lỗi theo dữ liệu/quy tắc của người dùng; ValueError gồm plan hỏng
        print(f"❌ {e}", file=sys.stderr)
        return 2
    except Exception as e:  # GhError hoặc lỗi nội bộ: có thể là lỗi plugin → gợi ý feedback
        if not isinstance(e, GhError):
            traceback.print_exc()
        print(f"❌ {e}\n{feedback_hint(a.cmd, e)}", file=sys.stderr)
        return 2


def feedback_hint(cmd, err):
    first = (str(err).splitlines() or [type(err).__name__])[0][:80].replace('"', "'")
    return (f'→ Nếu là lỗi plugin: OMI_CLI feedback "{cmd}: {first}" --kind bug --cmd {cmd}'
            if cmd != "feedback" else "→ ghi lại lỗi này cho người dùng (feedback không gửi được)")
