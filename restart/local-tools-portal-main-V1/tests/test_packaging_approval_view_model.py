from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from portal_tools.packaging_approval import view_model
from portal_tools.packaging_approval.view_model import (
    _packaging_approval_deadline_status_view,
    _packaging_approval_pending_people_for_user,
    _packaging_approval_personal_todo_projects,
    _packaging_approval_personal_todo_home_view,
    _packaging_approval_request_project_view,
    _packaging_approval_reviewer_people,
    _packaging_approval_version_views,
)


class PackagingApprovalReviewerPeopleTests(unittest.TestCase):
    def test_version_views_only_load_selected_version_page_metadata(self) -> None:
        raw_versions = [
            {"id": 3, "version_label": "V3"},
            {"id": 2, "version_label": "V2"},
            {"id": 1, "version_label": "V1"},
        ]

        def build_version(version, *, current_version_id=None, include_page_meta=False):
            return {
                **version,
                "is_current": int(version["id"]) == int(current_version_id or 0),
                "page_count": 12 if include_page_meta else 1,
                "page_routes": list(range(1, 13)) if include_page_meta else [],
                "view_route": f"/packaging-approval/projects/9?version_id={version['id']}",
            }

        with patch.object(
            view_model,
            "_packaging_approval_version_view",
            side_effect=build_version,
        ) as build_view:
            versions, selected_version_id = _packaging_approval_version_views(
                raw_versions,
                current_version_id=3,
                requested_version_id=2,
            )

        self.assertEqual(selected_version_id, 2)
        self.assertEqual([item["id"] for item in versions], [3, 2, 1])
        self.assertEqual([call.kwargs["include_page_meta"] for call in build_view.call_args_list], [False, True, False])
        self.assertEqual([item["page_count"] for item in versions], [1, 12, 1])
        self.assertEqual([len(item["page_routes"]) for item in versions], [0, 12, 0])
        self.assertTrue(all(item["view_route"] for item in versions))

    def test_version_views_call_the_real_page_count_helper_once(self) -> None:
        raw_versions = [
            {"id": 3, "project_id": 9, "version_label": "V3", "original_name": "v3.pdf"},
            {"id": 2, "project_id": 9, "version_label": "V2", "original_name": "v2.pdf"},
            {"id": 1, "project_id": 9, "version_label": "V1", "original_name": "v1.pdf"},
        ]

        with (
            patch.object(view_model, "_packaging_approval_version_file_label", return_value="PDF", create=True),
            patch.object(view_model, "_packaging_approval_can_preview_version", return_value=True, create=True),
            patch.object(view_model, "_format_storage_bytes", return_value="1 MB", create=True),
            patch.object(view_model, "_packaging_approval_pdf_page_count", return_value=12, create=True) as page_count,
            patch.object(view_model.shutil, "which", return_value="/usr/bin/pdftoppm"),
            patch.object(
                view_model,
                "url_for",
                side_effect=lambda endpoint, **values: f"/{endpoint}?" + "&".join(
                    f"{key}={value}" for key, value in sorted(values.items())
                ),
            ),
        ):
            versions, selected_version_id = _packaging_approval_version_views(
                raw_versions,
                current_version_id=3,
                requested_version_id=2,
            )

        self.assertEqual(selected_version_id, 2)
        page_count.assert_called_once_with(raw_versions[1])
        self.assertEqual([item["page_count"] for item in versions], [1, 12, 1])
        self.assertEqual([len(item["page_routes"]) for item in versions], [0, 12, 0])
        self.assertTrue(all(item["download_route"] for item in versions))
        self.assertTrue(all(item["preview_route"] for item in versions))
        self.assertTrue(all(item["thumbnail_route"] for item in versions))
        self.assertTrue(all("variant=compact" not in item["thumbnail_route"] for item in versions))
        self.assertTrue(all("variant=compact" in item["compact_thumbnail_route"] for item in versions))
        self.assertTrue(all(item["view_route"] for item in versions))

    def test_version_views_invalid_request_falls_back_to_current_version(self) -> None:
        raw_versions = [{"id": 3}, {"id": 2}, {"id": 1}]

        with patch.object(
            view_model,
            "_packaging_approval_version_view",
            side_effect=lambda version, **kwargs: {**version, **kwargs},
        ) as build_view:
            versions, selected_version_id = _packaging_approval_version_views(
                raw_versions,
                current_version_id=3,
                requested_version_id=999,
            )

        self.assertEqual(selected_version_id, 3)
        self.assertEqual([item["id"] for item in versions], [3, 2, 1])
        self.assertEqual([call.kwargs["include_page_meta"] for call in build_view.call_args_list], [True, False, False])

    def test_version_views_do_not_expose_a_missing_current_version(self) -> None:
        raw_versions = [{"id": 2}, {"id": 1}]

        with patch.object(
            view_model,
            "_packaging_approval_version_view",
            side_effect=lambda version, **kwargs: {**version, **kwargs},
        ) as build_view:
            versions, selected_version_id = _packaging_approval_version_views(
                raw_versions,
                current_version_id=99,
                requested_version_id=999,
            )

        self.assertIsNone(selected_version_id)
        self.assertEqual([item["id"] for item in versions], [2, 1])
        self.assertEqual([call.kwargs["include_page_meta"] for call in build_view.call_args_list], [False, False])

    def test_version_views_allow_a_valid_request_when_current_version_is_missing(self) -> None:
        raw_versions = [{"id": 2}, {"id": 1}]

        with patch.object(
            view_model,
            "_packaging_approval_version_view",
            side_effect=lambda version, **kwargs: {**version, **kwargs},
        ) as build_view:
            versions, selected_version_id = _packaging_approval_version_views(
                raw_versions,
                current_version_id=99,
                requested_version_id=2,
            )

        self.assertEqual(selected_version_id, 2)
        self.assertEqual([item["id"] for item in versions], [2, 1])
        self.assertEqual([call.kwargs["include_page_meta"] for call in build_view.call_args_list], [True, False])

    def test_request_project_view_builds_each_project_once(self) -> None:
        cache: dict[int, dict[str, object]] = {}
        built_view = {"id": 7, "title": "已构建"}

        with patch.object(
            view_model,
            "_packaging_approval_project_view",
            return_value=built_view,
        ) as build_view:
            first = _packaging_approval_request_project_view({"id": 7}, cache)
            second = _packaging_approval_request_project_view({"id": 7}, cache)

        self.assertIs(first, built_view)
        self.assertIs(second, built_view)
        build_view.assert_called_once_with({"id": 7})

    def test_personal_todo_build_populates_cache_before_filtering(self) -> None:
        cache: dict[int, dict[str, object]] = {}
        raw_projects = [{"id": 1}, {"id": 2}]
        built_projects = {
            1: {"id": 1, "title": "我的待办"},
            2: {"id": 2, "title": "其他项目"},
        }

        with (
            patch.object(
                view_model,
                "list_packaging_approval_projects",
                return_value=raw_projects,
                create=True,
            ),
            patch.object(
                view_model,
                "_ensure_packaging_approval_db",
                return_value="approval.db",
                create=True,
            ),
            patch.object(
                view_model,
                "_packaging_approval_project_view",
                side_effect=lambda project: built_projects[int(project["id"])],
            ) as build_view,
            patch.object(
                view_model,
                "_packaging_approval_pending_people_for_user",
                side_effect=lambda project, _user: ([{"role_key": "qa"}] if project["id"] == 1 else []),
            ),
        ):
            projects = _packaging_approval_personal_todo_projects(
                {"id": 9},
                project_view_cache=cache,
            )
            reused = _packaging_approval_request_project_view({"id": 2}, cache)

        self.assertEqual(projects, [built_projects[1]])
        self.assertIs(reused, built_projects[2])
        self.assertEqual(set(cache), {1, 2})
        self.assertEqual(build_view.call_count, 2)

    def test_needs_revision_deadline_stays_visible_as_revision(self) -> None:
        deadline = _packaging_approval_deadline_status_view(
            {
                "status_key": "complete",
                "label": "已完成",
                "card_label": "3/3 人已处理",
                "is_complete": True,
                "is_overdue": False,
                "is_urgent": False,
            },
            "needs_revision",
        )

        self.assertEqual(deadline["status_key"], "revision")
        self.assertEqual(deadline["label"], "需修改")
        self.assertEqual(deadline["card_label"], "需要上传新版")
        self.assertFalse(deadline["is_complete"])
        self.assertTrue(deadline["is_static"])

    def test_needs_revision_keeps_manager_todo_after_all_reviewers_finish(self) -> None:
        project = {
            "effective_status": "needs_revision",
            "can_manage": True,
            "summary": {"pending_reviewer_people": []},
        }
        manager = {"id": 14, "display_name": "设计A"}

        actions = _packaging_approval_pending_people_for_user(project, manager)

        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["role_label"], "设计修改")
        self.assertEqual(actions[0]["status_label"], "需要上传新版")
        self.assertEqual(
            _packaging_approval_pending_people_for_user({**project, "can_manage": False}, {"id": 15}),
            [],
        )

    def test_revision_keeps_only_the_unfinished_reviewers_todos(self) -> None:
        participants = {
            "sales": [{"user_id": 15, "display_name": "营销"}],
            "qa": [{"user_id": 11, "display_name": "质检"}],
        }
        for qa_decision in ("", "approved", "changes_requested"):
            with self.subTest(qa_decision=qa_decision):
                people = _packaging_approval_reviewer_people(
                    {"roles": [
                        {"key": "sales", "label": "营销", "decision": "changes_requested", "decided_by_user_id": 15},
                        {"key": "qa", "label": "质检", "decision": qa_decision, "decided_by_user_id": 11},
                    ]},
                    participants,
                )
                pending = [p for p in people if p["status_key"] not in {"approved", "revision", "commented"}]
                project = {"effective_status": "needs_revision", "can_manage": False,
                           "summary": {"pending_reviewer_people": pending}}
                with patch.object(view_model, "_is_admin", return_value=False, create=True):
                    self.assertEqual(bool(_packaging_approval_pending_people_for_user(project, {"id": 11})), not qa_decision)
                    self.assertEqual(_packaging_approval_pending_people_for_user(project, {"id": 15}), [])
                    self.assertEqual(_packaging_approval_pending_people_for_user(project, {"id": 99}), [])
                    manager_actions = _packaging_approval_pending_people_for_user(
                        {**project, "can_manage": True}, {"id": 14})
                    self.assertEqual([p["role_key"] for p in manager_actions], ["design_revision"])

    def test_manager_with_unfinished_review_keeps_both_actions(self) -> None:
        pending = {"role_key": "qa", "user_id": 11}
        project = {"effective_status": "needs_revision", "can_manage": True,
                   "summary": {"pending_reviewer_people": [pending, {"role_key": "sales", "user_id": 15}]}}
        with patch.object(view_model, "_is_admin", return_value=False, create=True):
            actions = _packaging_approval_pending_people_for_user(project, {"id": 11})
        self.assertEqual([p["role_key"] for p in actions], ["design_revision", "qa"])
        with patch.object(view_model, "_is_admin", return_value=True, create=True):
            actions = _packaging_approval_pending_people_for_user(project, {"id": 1})
        self.assertEqual([p["role_key"] for p in actions], ["design_revision", "qa", "sales"])

    def test_closed_projects_never_restore_review_or_revision_todos(self) -> None:
        for status in ("approved_internal", "sent_to_customer", "archived", "deleted"):
            with self.subTest(status=status):
                project = {"status": "needs_revision", "effective_status": status, "can_manage": True,
                           "summary": {"pending_reviewer_people": [{"role_key": "qa", "user_id": 11}]}}
                self.assertEqual(_packaging_approval_pending_people_for_user(project, {"id": 11}), [])

    def test_revision_review_is_visible_in_personal_list_and_home_with_own_action(self) -> None:
        project = {"id": 40, "title": "待办回归样例", "effective_status": "needs_revision",
                   "can_manage": False, "detail_route": "/packaging-approval/projects/40",
                   "summary": {"pending_reviewer_people": [{"role_key": "qa", "role_label": "质检", "user_id": 11}]},
                   "deadline": {"card_label": "需要上传新版", "is_static": True}}
        user = {"id": 11}
        with (
            patch.object(view_model, "_is_admin", return_value=False, create=True),
            patch.object(view_model, "g", SimpleNamespace(auth_user=user)),
            patch.object(view_model, "list_packaging_approval_projects", return_value=[{"id": 40}], create=True),
            patch.object(view_model, "_ensure_packaging_approval_db", return_value="test.db", create=True),
            patch.object(view_model, "_packaging_approval_project_view", return_value=project),
            patch.object(view_model, "url_for", return_value="/packaging-approval?todo=1"),
        ):
            self.assertEqual([p["id"] for p in _packaging_approval_personal_todo_projects(user)], [40])
            home = _packaging_approval_personal_todo_home_view()
            self.assertEqual(home["count"], 1)
            self.assertEqual(home["items"][0]["role_labels"], "质检")
            self.assertEqual(home["items"][0]["deadline"]["card_label"], "待你审核")
            self.assertEqual(project["deadline"]["card_label"], "需要上传新版")
            project["can_manage"] = True
            self.assertEqual(_packaging_approval_personal_todo_home_view()["items"][0]["deadline"]["card_label"], "待审核 · 需修改")
            project["summary"]["pending_reviewer_people"] = []
            self.assertEqual(_packaging_approval_personal_todo_home_view()["items"][0]["deadline"]["card_label"], "需要上传新版")
            project["can_manage"] = False
            self.assertEqual(_packaging_approval_personal_todo_home_view()["count"], 0)

    def test_role_approval_completes_every_assigned_reviewer(self) -> None:
        people = _packaging_approval_reviewer_people(
            {
                "roles": [
                    {
                        "key": "merchandiser",
                        "label": "跟单",
                        "decision": "approved",
                        "decided_by_user_id": 2,
                        "decided_at": 1234.0,
                    }
                ]
            },
            {
                "merchandiser": [
                    {"user_id": 2, "display_name": "审核人A"},
                    {"user_id": 3, "display_name": "审核人B"},
                ]
            },
        )

        self.assertEqual([person["status_key"] for person in people], ["approved", "approved"])
        self.assertEqual([person["status_label"] for person in people], ["已通过", "角色已通过"])
        self.assertEqual([person["action_at"] for person in people], [1234.0, 1234.0])

    def test_role_revision_completes_every_assigned_reviewer(self) -> None:
        people = _packaging_approval_reviewer_people(
            {
                "roles": [
                    {
                        "key": "qa",
                        "label": "质检",
                        "decision": "changes_requested",
                        "decided_by_user_id": 11,
                        "decided_at": 5678.0,
                    }
                ]
            },
            {
                "qa": [
                    {"user_id": 11, "display_name": "审核人A"},
                    {"user_id": 12, "display_name": "审核人B"},
                ]
            },
        )

        self.assertEqual([person["status_key"] for person in people], ["revision", "revision"])
        self.assertEqual([person["status_label"] for person in people], ["请求修改", "角色需修改"])

    def test_legacy_single_reviewer_keeps_direct_decision_label(self) -> None:
        people = _packaging_approval_reviewer_people(
            {
                "roles": [
                    {
                        "key": "sales",
                        "label": "营销",
                        "decision": "approved",
                        "decided_by_user_id": None,
                        "decided_at": 9012.0,
                    }
                ]
            },
            {"sales": [{"user_id": 15, "display_name": "审核人A"}]},
        )

        self.assertEqual(people[0]["status_key"], "approved")
        self.assertEqual(people[0]["status_label"], "已通过")


if __name__ == "__main__":
    unittest.main()
