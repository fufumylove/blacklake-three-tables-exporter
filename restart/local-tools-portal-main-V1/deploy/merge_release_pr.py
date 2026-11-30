"""Merge a tested portal PR using Jack's own-update or colleague-review path."""
import argparse
import json
import subprocess
import sys

OWNER = "yingjiechen0510-ship-it"
REPO = f"{OWNER}/local-tools-portal"
QUERY = """
query($number: Int!, $cursor: String) {
  viewer { login }
  repository(owner: "yingjiechen0510-ship-it", name: "local-tools-portal") {
    pullRequest(number: $number) {
      state isDraft baseRefName headRefName headRefOid isCrossRepository
      author { login } mergeable mergeStateStatus reviewDecision
      commits(last: 1) { totalCount nodes { commit { statusCheckRollup { state } } } }
      reviewThreads(first: 100, after: $cursor) {
        nodes { isResolved }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def api(*args):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True))


def pages(path, *params):
    return [item for page in api("--method", "GET", "--paginate", "--slurp",
                                 f"repos/{REPO}/{path}", "-F", "per_page=100", *params)
            for item in page]


def read_pr(number):
    cursor = []
    while True:
        data = api("graphql", "-f", f"query={QUERY}", "-F", f"number={number}", *cursor)["data"]
        if data["viewer"]["login"] != OWNER:
            raise ValueError("请使用 Jack 的 GitHub 账号执行发布合并。")
        pr = data["repository"]["pullRequest"]
        if not pr:
            raise ValueError("找不到这个 PR。")
        threads = pr["reviewThreads"]
        if any(not thread["isResolved"] for thread in threads["nodes"]):
            raise ValueError("请先解决 PR 中尚未结束的讨论。")
        page = threads["pageInfo"]
        if not page["hasNextPage"]:
            return pr
        cursor = ["-f", f"cursor={page['endCursor']}"]


def owner_pushed_branch(history, head):
    # Walk the current incarnation of the ref, using authenticated GitHub actors.
    for event in history:
        if event["after"] != head:
            continue
        if (event.get("actor") or {}).get("login") != OWNER:
            return False
        head = event["before"]
        if event["activity_type"] == "branch_creation":
            return head == "0" * 40
        if event["activity_type"] not in {"push", "force_push"}:
            return False
    return False


def owner_approved(reviews, head):
    for review in reversed(reviews):
        if (review.get("user") or {}).get("login") == OWNER and review["state"] in {
            "APPROVED", "DISMISSED", "CHANGES_REQUESTED"
        }:
            return review["state"] == "APPROVED" and review["commit_id"] == head
    return False


def owner_commits(commits, count):
    return len(commits) == count and all(
        (commit.get("author") or {}).get("login") == OWNER
        and (commit.get("committer") or {}).get("login") in {OWNER, "web-flow"}
        for commit in commits
    )


def check_admin_exception():
    # --admin can also override requirements unrelated to reviews. Only use it
    # with the known branch policy for which we check discussions and CI.
    policy = api(f"repos/{REPO}/branches/main/protection")
    reviews = policy["required_pull_request_reviews"]
    if (reviews["required_approving_review_count"] != 1 or not reviews["require_code_owner_reviews"]
            or reviews.get("require_last_push_approval") or policy.get("required_status_checks")
            or policy.get("restrictions") or any(policy.get(key, {}).get("enabled") for key in (
                "enforce_admins", "required_signatures", "required_linear_history", "lock_branch"))
            or api(f"repos/{REPO}/rules/branches/main")):
        raise ValueError("main 的保护条件已变更，请先核对负责人免审是否仍适用。")


def merge_flags(pr, expected, number):
    if (pr["state"] != "OPEN" or pr["isDraft"] or pr["baseRefName"] != "main"
            or pr["headRefOid"] != expected or pr["mergeable"] != "MERGEABLE"):
        raise ValueError("PR 必须可合并，且须与已验证的 main 目标和提交版本一致。")
    rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    if rollup and rollup["state"] != "SUCCESS":
        raise ValueError("请等待提交检查通过。")
    if pr["reviewDecision"] == "APPROVED" and owner_approved(
            pages(f"pulls/{number}/reviews"), expected):
        if pr["mergeStateStatus"] != "CLEAN":
            raise ValueError("GitHub 仍有未满足的合并条件。")
        return []
    if (pr["reviewDecision"] != "REVIEW_REQUIRED" or pr["isCrossRepository"]
            or (pr["author"] or {}).get("login") != OWNER):
        raise ValueError("需要 Jack 批准此 PR 的当前版本。")
    history = pages("activity", "-f", f"ref=refs/heads/{pr['headRefName']}",
                    "-f", "direction=desc")
    if not owner_pushed_branch(history, expected):
        raise ValueError("无法确认分支完全由 Jack 推送，不能使用负责人免审。")
    if not owner_commits(pages(f"pulls/{number}/commits"), pr["commits"]["totalCount"]):
        raise ValueError("PR 包含其他作者或无法核实的提交，不能使用负责人免审。")
    if pr["mergeStateStatus"] not in {"BLOCKED", "CLEAN"}:
        raise ValueError("请先处理 PR 的其他合并条件。")
    check_admin_exception()
    return ["--admin"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int)
    parser.add_argument("--head", required=True, help="Full SHA of the tested PR head")
    args = parser.parse_args()
    flags = merge_flags(read_pr(args.number), args.head, args.number)
    subprocess.run(["gh", "pr", "merge", str(args.number), "--repo", REPO, "--merge",
                    "--match-head-commit", args.head, *flags], check=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
