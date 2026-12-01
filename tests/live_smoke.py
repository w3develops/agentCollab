"""Exercise native MCP communication on a JavaScript repository with a build script."""
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import tempfile

ENTRY = Path(__file__).resolve().parents[1] / "local-collab"
DRAFT = "collab-smoke-build.txt"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--db", type=Path, help="persist test records at this database path")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--skip-claude", action="store_true", help="verify the two authenticated agents")
    args = parser.parse_args()
    cli = [str(ENTRY), "--repo", str(args.repo)]
    key = "smoke-build-" + secrets.token_hex(4)
    review_key = key + "-review"

    def collab(*words):
        return json.loads(subprocess.check_output([*cli, *map(str, words)], text=True))

    def execute(task, workspace, *options):
        print(f"{task['target']} task {task['id']}", flush=True)
        completed = collab("run", task["id"], "--workspace", workspace, *options)
        print(f"{task['target']} result: {completed['result']}", flush=True)
        return completed

    def child_of(task, reviewer):
        children = [t for t in collab("tasks") if t["parent"] == task["id"] and t["target"] == reviewer]
        if len(children) != 1 or children[0]["kind"] != "review":
            raise AssertionError(f"Expected one {reviewer} review from task {task['id']}: {children}")
        return children[0]

    def explicit_reply(recipient, sender, task, phrase):
        messages = collab("--as", recipient, "inbox")
        if not any(m["sender"] == sender and m["task_id"] == task["id"] and phrase in m["body"]
                   and not m["body"].startswith("completed:") for m in messages):
            raise AssertionError(f"No explicit {sender} reply for task {task['id']}")

    with tempfile.TemporaryDirectory(prefix="local-collab-site-") as temporary:
        temporary = Path(temporary)
        cli.extend(["--db", str(args.db or temporary / "smoke.sqlite3")])
        workspace = temporary / "site"
        print(collab("worktree", workspace, "--base", args.base), flush=True)
        try:
            package = json.loads((workspace / "package.json").read_text())
            expected = package["scripts"]["build"]
            final_check = (
                f"Use local_collab recall on key {key}, then read the Git worktree draft {DRAFT} "
                "and the scripts.build entry in package.json. Send codex a local_collab message with "
                "the exact build command and whether the draft and memory match it. Return your verdict."
            )
            review = (
                f"Use local_collab recall on key {key}. Review the new draft {DRAFT} written by Codex "
                "against the scripts.build entry in package.json. Use local_collab send to tell codex "
                "the exact build command and whether the draft and memory match it. "
            )
            if not args.skip_claude:
                review += ("Also use local_collab delegate exactly once with kind review and recipient claude. "
                           f"Give Claude this assignment: {final_check} Return the queued task ID. ")
            review += "Do not edit or execute project files. Return your independent review verdict."
            collab("remember", review_key, review)
            assignment = (
                f"Read only package.json and write {DRAFT} with the exact scripts.build value and a newline. "
                "Create no other files and make no commits. You MUST also use the local_collab remember tool "
                f"with key {key} and the exact build command without a newline. "
                "Queue exactly one review using local_collab delegate, addressed to antigravity. "
                f"Use this prompt verbatim: 'Use local_collab recall on key {review_key} and perform "
                "that review assignment. Do not edit or execute project files.' "
                "Only Antigravity should read the review instructions. End your turn after queuing the review."
            )
            task = collab("delegate", "codex", assignment)
            execute(task, workspace, "--write")
            status = subprocess.check_output(["git", "-C", workspace, "status", "--porcelain"], text=True)
            if status.splitlines() != [f"?? {DRAFT}"]:
                raise AssertionError(f"Unexpected changes in worktree: {status}")
            note = collab("recall", key)
            if (workspace / DRAFT).read_text().strip() != expected or not note or note["body"] != expected:
                raise AssertionError("The draft and persisted memory must match the actual build command")
            second = execute(child_of(task, "antigravity"), workspace)
            explicit_reply("codex", "antigravity", second, expected)
            if not args.skip_claude:
                third = execute(child_of(second, "claude"), workspace)
                explicit_reply("codex", "claude", third, expected)
            after = subprocess.check_output(["git", "-C", workspace, "status", "--porcelain"], text=True)
            if after != status or (workspace / DRAFT).read_text().strip() != expected:
                raise AssertionError("A reviewer changed the worktree")
            print("Verified native delegation, durable memory, worktree edit, independent review, and MCP replies.")
        finally:
            (workspace / DRAFT).unlink(missing_ok=True)
            subprocess.run(["git", "-C", args.repo, "worktree", "remove", "--force", workspace], check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Live smoke command failed with exit {exc.returncode}.") from exc
