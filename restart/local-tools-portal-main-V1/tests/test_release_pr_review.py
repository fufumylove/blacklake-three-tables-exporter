import unittest
from unittest.mock import patch

from deploy import merge_release_pr as merge


HEAD = "a" * 40
OWNER = merge.OWNER
PEER = "colleague"


def event(after, before, login, kind):
    return dict(after=after, before=before, actor=dict(login=login), activity_type=kind)


class ReleaseReviewTests(unittest.TestCase):
    def setUp(self):
        self.pr = dict(state="OPEN", isDraft=False, baseRefName="main", headRefOid=HEAD,
                       mergeable="MERGEABLE", isCrossRepository=False, author=dict(login=OWNER),
                       headRefName="feature", reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED",
                       commits=dict(totalCount=1, nodes=[dict(commit=dict(statusCheckRollup=None))]))
        self.creation = event(HEAD, "0" * 40, OWNER, "branch_creation")

    @patch.object(merge, "check_admin_exception")
    @patch.object(merge, "pages")
    def test_owner_update_without_self_review(self, pages, protection):
        pages.side_effect = [[self.creation], [dict(author=dict(login=OWNER), committer=dict(login=OWNER))]]
        self.assertEqual(merge.merge_flags(self.pr, HEAD, 42), ["--admin"])
        protection.assert_called_once()

    def test_colleague_cannot_use_owner_exception(self):
        self.pr["author"]["login"] = PEER
        with self.assertRaises(ValueError):
            merge.merge_flags(self.pr, HEAD, 42)

    @patch.object(merge, "pages")
    def test_colleague_approval_applies_only_to_current_head(self, pages):
        self.pr.update(author=dict(login=PEER), reviewDecision="APPROVED", mergeStateStatus="CLEAN")
        approval = dict(user=dict(login=OWNER), state="APPROVED", commit_id=HEAD)
        pages.return_value = [approval]
        self.assertEqual(merge.merge_flags(self.pr, HEAD, 42), [])
        for change in (dict(commit_id="old"), dict(state="DISMISSED"), dict(user=dict(login=PEER))):
            pages.return_value = [dict(approval, **change)]
            with self.assertRaises(ValueError):
                merge.merge_flags(self.pr, HEAD, 42)

    def test_unverified_or_mixed_authorship(self):
        update = event(HEAD, "older", OWNER, "push")
        for history in ([update], [update, event("older", "0" * 40, PEER, "branch_creation")]):
            self.assertFalse(merge.owner_pushed_branch(history, HEAD))
        self.assertFalse(merge.owner_commits([dict(author=dict(login=PEER), committer=dict(login=OWNER))], 1))
        self.assertFalse(merge.owner_commits([], 1))

    def test_wrong_head_draft_or_checks_block_merge(self):
        for change in (dict(headRefOid="old"), dict(isDraft=True), dict(baseRefName="other"),
                       dict(commits=dict(nodes=[dict(commit=dict(statusCheckRollup=dict(state="FAILURE")))]))):
            with self.assertRaises(ValueError):
                merge.merge_flags(dict(self.pr, **change), HEAD, 42)

    @patch.object(merge, "api")
    def test_unresolved_thread_blocks_merge(self, api):
        api.return_value = dict(data=dict(viewer=dict(login=OWNER), repository=dict(
            pullRequest=dict(reviewThreads=dict(nodes=[dict(isResolved=False)])))))
        with self.assertRaisesRegex(ValueError, "讨论"):
            merge.read_pr(42)

    @patch.object(merge, "api")
    def test_added_branch_gate_blocks_admin_exception(self, api):
        api.return_value = dict(required_pull_request_reviews=dict(
            required_approving_review_count=1, require_code_owner_reviews=True),
            required_status_checks={"contexts": ["build"]})
        with self.assertRaisesRegex(ValueError, "保护条件"):
            merge.check_admin_exception()
