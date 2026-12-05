"""列表仅判断发布状态，详情、发布前检查及提交仍认证真实证据。"""

import hashlib
import io
import json
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import yaml
from docx import Document

from app.domains.document_jobs.publication import observed_publication_source
from app.domains.document_jobs.publication_evidence import prepare_publication_evidence
from app.domains.files.service import FileContentMeasurement
from app.domains.document_jobs.publication_provenance import capture_render_publication_provenance
from app.domains.document_jobs.review import observed_review_source
from app.domains.resources.models import utc_now
from app.services.tables.models import VALUE_COLUMN_SPAN_AMBIGUOUS
from app.domains.jobs.resource_snapshots import JobResourceSnapshotError
from tests.document_job_list_query_v2_publication_fixtures import (
    PARAMETER_TABLE_WITH_AMBIGUOUS_SPAN,
    V2PublicationFixture,
    natural_package,
)
from tests import test_fastapi_jobs_backend as support
from tests import test_document_job_list_query_v2_service as service_fixtures
from tests.document_job_use_case_support import patch_use_case_clock, patch_publication_evidence


class DocumentJobListPublishLightCheckTests(V2PublicationFixture, TestCase):
    def test_table_semantics_confirmation_is_bound_to_an_available_report(self):
        source = natural_package(table_html=PARAMETER_TABLE_WITH_AMBIGUOUS_SPAN)
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), self.publication_runtime(
                kind=kind, approved=False, source_package=source,
            ) as (runtime, job, _, _, client, headers, _):
                repository = runtime.document_job_repository
                file = runtime.document_file_repository.get_document_file(job.result_file_id)
                admin_headers = support.build_auth_header(client, "admin", "admin-pass")
                base_url = f"/api/v1/document-jobs/{job.id}"
                tables = client.get(f"{base_url}/quality/tables", headers=headers)
                self.assertEqual(tables.status_code, 200, tables.text)
                report = tables.json()["report"]
                finding, = tables.json()["items"][0]["value_column_findings"]
                self.assertEqual(
                    {key: finding[key] for key in ("code", "source_page_index", "source_row_index", "value", "column", "end_column")},
                    {"code": VALUE_COLUMN_SPAN_AMBIGUOUS, "source_page_index": 0, "source_row_index": 1,
                     "value": "±5", "column": 1, "end_column": 3},
                )
                self.assertEqual(finding["columns"], [
                    {"column": 1, "label": "MIN", "group_start_column": 1},
                    {"column": 2, "label": "TYP", "group_start_column": 1},
                ])
                self.assertIn(VALUE_COLUMN_SPAN_AMBIGUOUS,
                    file.metadata["table_evidence_summary"]["issue_codes"])
                review_payload = {"status": "approved", "expected_source": observed_review_source(job, file).model_dump(mode="json")}
                preflight = client.get(f"{base_url}/publications", headers=admin_headers)
                self.assertEqual(preflight.status_code, 200, preflight.text)
                self.assertFalse(preflight.json()["available_actions"]["publish"]["eligible"])
                publish = {"request_id": str(uuid4()), "note": "正式交付",
                    "expected_source": observed_publication_source(job, file).model_dump(mode="json")}
                rejected = client.post(f"{base_url}/publish", headers=admin_headers, json=publish)
                self.assertEqual(rejected.status_code, 409, rejected.text)
                self.assertEqual(rejected.json()["error"]["reason_code"], "publication_review_invalid")
                self.assertEqual(repository.list_document_job_publications(job.id), [])

                signed = client.get(f"{base_url}/download-url", headers=headers)
                self.assertEqual(signed.status_code, 200, signed.text)
                downloaded = client.get(signed.json()["download_url"])
                self.assertEqual(downloaded.status_code, 200, downloaded.text)
                native_cell = Document(io.BytesIO(downloaded.content)).tables[0].rows[1].cells[1]
                self.assertEqual((native_cell.text, native_cell._tc.grid_span), ("±5", 2))

                for fields, reason in (
                    ({}, "table_semantics_confirmation_required"),
                    ({"acknowledged_table_semantics_report_sha256": "0" * 64}, "table_semantics_confirmation_stale"),
                ):
                    rejected = client.patch(f"{base_url}/review", headers=headers, json={**review_payload, **fields})
                    self.assertEqual(rejected.status_code, 409, rejected.text)
                    self.assertEqual(rejected.json()["error"]["reason_code"], reason)
                with patch("app.domains.document_jobs.use_cases.review_writer.table_semantics_approval_conflict", return_value=None):
                    locked_rejection = client.patch(f"{base_url}/review", headers=headers, json=review_payload)
                self.assertEqual(locked_rejection.status_code, 409, locked_rejection.text)
                self.assertEqual(locked_rejection.json()["error"]["reason_code"], "table_semantics_confirmation_required")
                confirmed = {**review_payload, "acknowledged_table_semantics_report_sha256": report["report_sha256"]}
                self.assertEqual(repository.list_document_job_reviews(job.id), [])
                read_content = runtime.file_upload_service.read_file_content

                def missing_report(observed):
                    if observed.id == report["report_file_id"]:
                        raise FileNotFoundError("测试中的报告实物不可用。")
                    return read_content(observed)

                with patch.object(runtime.file_upload_service, "read_file_content", side_effect=missing_report):
                    rejected = client.patch(f"{base_url}/review", headers=headers, json=confirmed)
                self.assertEqual(rejected.status_code, 409, rejected.text)
                self.assertEqual(rejected.json()["error"]["reason_code"], "table_semantics_evidence_invalid")
                self.assertEqual(repository.list_document_job_reviews(job.id), [])

                accepted = client.patch(f"{base_url}/review", headers=headers, json=confirmed)
                self.assertEqual(accepted.status_code, 200, accepted.text)
                self.assertEqual(accepted.json()["review"]["status"], "approved")
                history = client.get(f"{base_url}/review/history", headers=headers)
                self.assertEqual(history.status_code, 200, history.text)
                self.assertEqual(history.json()["items"][0]["binding"]["acknowledged_table_semantics_report_sha256"],
                    report["report_sha256"])
                preflight = client.get(f"{base_url}/publications", headers=admin_headers)
                self.assertEqual(preflight.status_code, 200, preflight.text)
                self.assertTrue(preflight.json()["available_actions"]["publish"]["enabled"], preflight.text)
                publish["expected_source"] = preflight.json()["expected_source"]
                response = client.post(f"{base_url}/publish", headers=admin_headers, json=publish)
                self.assertEqual(response.status_code, 201, response.text)
                stored, = repository.list_document_job_publications(job.id)
                self.assertEqual(stored.quality["table_report"]["report_sha256"], report["report_sha256"])

    def test_table_semantics_publish_rechecks_registered_report_at_commit(self):
        source = natural_package(table_html=PARAMETER_TABLE_WITH_AMBIGUOUS_SPAN)
        with self.publication_runtime(approved=False, source_package=source) as (
            runtime, job, _, _, client, headers, _,
        ):
            repository = runtime.document_job_repository
            files = runtime.document_file_repository
            file = files.get_document_file(job.result_file_id)
            metadata = file.metadata["table_evidence_summary"]
            base_url = f"/api/v1/document-jobs/{job.id}"
            admin_headers = support.build_auth_header(client, "admin", "admin-pass")
            approved = client.patch(f"{base_url}/review", headers=headers, json={
                "status": "approved", "expected_source": observed_review_source(job, file).model_dump(mode="json"),
                "acknowledged_table_semantics_report_sha256": metadata["report_sha256"],
            })
            self.assertEqual(approved.status_code, 200, approved.text)
            current = repository.get_document_job(job.id)
            commit = repository.publish_document_job

            def expire_report_at_commit(job_id, *, submission):
                files.update_document_file(metadata["report_file_id"], expires_at=utc_now() - timedelta(seconds=1))
                return commit(job_id, submission=submission)

            with patch.object(repository, "publish_document_job", side_effect=expire_report_at_commit):
                rejected = client.post(f"{base_url}/publish", headers=admin_headers, json={
                    "request_id": str(uuid4()), "note": "报告在提交前过期",
                    "expected_source": observed_publication_source(current, file).model_dump(mode="json"),
                })
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(rejected.json()["error"]["reason_code"], "publication_result_unavailable")
            self.assertEqual(repository.list_document_job_publications(job.id), [])
            preflight = client.get(f"{base_url}/publications", headers=admin_headers)
            self.assertEqual(preflight.status_code, 200, preflight.text)
            self.assertFalse(preflight.json()["available_actions"]["publish"]["enabled"])

    def test_legacy_complete_provenance_rejects_external_logo_without_consumed_logo_bytes(self):
        def configure_layout(path):
            config = yaml.safe_load(path.read_bytes())
            config.setdefault("language_overrides", {})["ru"] = {
                "header": {"enabled": True, "logo_path": "old-logo.png"},
            }
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")

        def capture_old_provenance(*args, **kwargs):
            return capture_render_publication_provenance(
                *args, file_service=kwargs["file_service"], resources_publishable=True,
            )

        with patch(
            "app.domains.document_jobs.render_execution.capture_render_publication_provenance",
            side_effect=capture_old_provenance,
        ), self.publication_runtime(configure_layout=configure_layout) as (runtime, job, _, _, client, _, _):
            files = runtime.document_file_repository
            result = files.get_document_file(job.result_file_id)
            report = files.get_document_file(result.metadata["publication_provenance_file_id"])
            proof = json.loads(runtime.file_upload_service.read_file_content(report))
            self.assertEqual(proof["status"], "complete")
            self.assertIsNone(proof["resources"]["logo"])
            self.assertIsNone(proof["resource_identity"]["logo_sha256"])

            admin_headers = support.build_auth_header(client, "admin", "admin-pass")
            base_url = f"/api/v1/document-jobs/{job.id}"
            detail = client.get(base_url, headers=admin_headers)
            self.assertEqual(detail.status_code, 200, detail.text)
            actions = detail.json()["available_actions"]
            self.assertEqual(actions["publish"]["disabled_reason_code"], "legacy_internal_only")
            self.assertEqual(actions["new_generation"]["disabled_reason_code"], "legacy_internal_only")
            generation = client.post(f"{base_url}/new-generation", headers=admin_headers, json={
                "request_id": str(uuid4()), "note": "申请对旧模板生成新代",
                "expected_source": observed_review_source(job, result).model_dump(mode="json"),
            })
            self.assertEqual(generation.status_code, 409, generation.text)
            self.assertEqual(generation.json()["error"]["reason_code"], "legacy_internal_only")

            # 即使登记实物已读不到，认证的旧来源报告仍足以确定外部 Logo 限制。
            snapshots = runtime.document_job_use_cases.read_model.job_resource_snapshot_service
            with patch.object(snapshots, "template_binding_is_legacy_internal_only",
                side_effect=JobResourceSnapshotError("测试原版式文件不可用。")):
                preflight = client.get(f"{base_url}/publications", headers=admin_headers)
                self.assertEqual(preflight.status_code, 200, preflight.text)
                self.assertEqual(
                    preflight.json()["available_actions"]["publish"]["disabled_reason_code"],
                    "legacy_internal_only",
                )
                rejected = client.post(f"{base_url}/publish", headers=admin_headers, json={
                    "request_id": str(uuid4()), "note": "申请发布已生成的旧结果",
                    "expected_source": observed_publication_source(job, result).model_dump(mode="json"),
                })
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(rejected.json()["error"]["reason_code"], "legacy_internal_only")
            self.assertEqual(runtime.document_job_repository.list_document_job_publications(job.id), [])

    def test_publication_replay_preserves_one_protected_final_file(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), self.publication_runtime(kind=kind) as (
                runtime, job, _, _, client, headers, _,
            ):
                repository = runtime.document_job_repository
                files = runtime.document_file_repository
                file = files.get_document_file(job.result_file_id)
                original = runtime.file_upload_service.read_file_content(file)
                checksum = "sha256:" + hashlib.sha256(original).hexdigest()
                admin_headers = support.build_auth_header(client, "admin", "admin-pass")
                base_url = f"/api/v1/document-jobs/{job.id}"
                payload = {
                    "request_id": str(uuid4()),
                    "note": "首次批准交付",
                    "expected_source": observed_publication_source(job, file).model_dump(mode="json"),
                }
                draft_delete = client.post(f"{base_url}/delete-preview", headers=admin_headers)
                self.assertEqual(draft_delete.status_code, 200, draft_delete.text)
                created = client.post(f"{base_url}/publish", headers=admin_headers, json=payload)
                self.assertEqual(created.status_code, 201, created.text)
                publication = created.json()["publication"]
                publication_id = publication["publication_id"]
                self.assertEqual((publication["result_file_id"], publication["result_sha256"]), (file.id, checksum))

                replay = client.post(f"{base_url}/publish", headers=admin_headers, json=payload)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json()["publication"], publication)
                for changed, reason in (
                    ({"note": "更改同一请求的交付备注"}, "publication_request_conflict"),
                    ({"request_id": str(uuid4())}, "publication_already_exists"),
                ):
                    rejected = client.post(f"{base_url}/publish", headers=admin_headers, json={**payload, **changed})
                    self.assertEqual(rejected.status_code, 409, rejected.text)
                    self.assertEqual(rejected.json()["error"]["reason_code"], reason)

                record, = repository.list_document_job_publications(job.id)
                self.assertEqual((record.id, record.result_sha256), (publication_id, checksum))
                current = repository.get_document_job(job.id)
                self.assertEqual((current.current_publication_id, current.delivery_status), (record.id, "published"))
                rejected_delete = client.post(f"{base_url}/delete", headers=admin_headers,
                    json={"preview_hash": draft_delete.json()["preview_hash"]})
                self.assertEqual(rejected_delete.status_code, 409, rejected_delete.text)
                self.assertTrue(files.is_document_file_protected(file.id))
                with self.assertRaisesRegex(ValueError, "不可变发布记录"):
                    files.update_document_file(file.id, checksum_sha256="sha256:" + "0" * 64)
                self.assertEqual(files.get_document_file(file.id), file)

                archive = client.delete(base_url, headers=admin_headers)
                self.assertEqual(archive.status_code, 200, archive.text)
                self.assertEqual(archive.json()["job"]["delivery_status"], "published")
                issued = client.get(f"{base_url}/publications/{publication_id}/download-url", headers=headers)
                self.assertEqual(issued.status_code, 200, issued.text)
                delivery = issued.json()
                self.assertEqual(
                    (delivery["publication_id"], delivery["result_file_id"], delivery["result_sha256"],
                     delivery["classification"]),
                    (publication_id, file.id, checksum, "final_delivery"),
                )
                download = client.get(delivery["download_url"])
                self.assertEqual(download.status_code, 200, download.text[:300] if download.is_error else "")
                self.assertEqual(download.content, original)

    def test_admin_list_skips_evidence_but_default_read_views_verify(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), self.publication_runtime(kind=kind) as (
                runtime, job, admin, user, client, headers, provider,
            ):
                service = runtime.document_job_use_cases
                admin_headers = support.build_auth_header(client, "admin", "admin-pass")
                observations = []
                observe = service.read_model.build_job_read_observation

                def capture_observation(*args, **kwargs):
                    observation = observe(*args, **kwargs)
                    observations.append(observation)
                    return observation

                with patch_publication_evidence(wraps=prepare_publication_evidence) as prepare, patch.object(
                    runtime.file_upload_service, "read_file_content",
                    wraps=runtime.file_upload_service.read_file_content) as read, patch.object(service.read_model, "build_job_read_observation", side_effect=capture_observation):
                    response = client.get("/api/v1/document-jobs", headers=admin_headers)
                self.assertEqual(response.status_code, 200, response.text)
                item = response.json()["items"][0]
                self.assertTrue(item["available_actions"]["publish"]["enabled"])
                self.assertEqual(item["delivery_status"], "ready_to_publish")
                prepare.assert_not_called()
                read.assert_not_called()
                self.assertEqual(len(observations), 1)
                evidence = next(check for check in observations[0][2] if check["code"] == "publication_evidence")
                self.assertEqual(evidence, {
                    "code": "publication_evidence", "status": "not_checked", "reason_code": None,
                    "message": "尚未核验预览、实物完整性、执行快照及保留能力；提交时由后端完整核验。",
                })

                # observed_result 只固定主件观察，不能隐式关闭默认深度核验。
                file = runtime.document_file_repository.get_document_file(job.result_file_id)
                with patch_publication_evidence(wraps=prepare_publication_evidence) as prepare:
                    _, actions = service.read_model.build_job_read_view(job, user=admin, observed_result=file)
                    self.assertTrue(actions["publish"].enabled)
                    self.assertTrue(service.read_model.build_available_actions(job, user=admin)["publish"].enabled)
                    preflight = client.get(f"/api/v1/document-jobs/{job.id}/publications", headers=admin_headers)
                self.assertEqual(prepare.call_count, 3)
                self.assertEqual(preflight.status_code, 200, preflight.text)
                evidence = next(check for check in preflight.json()["preflight_checks"]
                    if check["code"] == "publication_evidence")
                self.assertEqual(evidence["status"], "passed")
                self.assertEqual(len(provider.inputs), 1)
                self.publish(runtime, job, admin)
                published_list = client.get("/api/v1/document-jobs", headers=admin_headers)
                self.assertEqual(published_list.status_code, 200, published_list.text)
                action = published_list.json()["items"][0]["available_actions"]["publish"]
                self.assertFalse(action["enabled"])
                self.assertEqual(action["disabled_reason_code"], "already_published")

    def test_list_can_enable_while_detail_preflight_and_post_reject_bad_evidence(self):
        with self.publication_runtime() as (runtime, job, admin, user, client, headers, provider):
            admin_headers = support.build_auth_header(client, "admin", "admin-pass")
            file = runtime.document_file_repository.get_document_file(job.result_file_id)
            source = observed_publication_source(job, file).model_dump(mode="json")
            for failure, reason, status_code in (
                (FileNotFoundError("测试对象缺失"), "publication_result_unavailable", 409),
                (OSError("测试存储不可用"), "publication_storage_unavailable", 503),
                (None, "publication_hash_mismatch", 409),
            ):
                measure_return = FileContentMeasurement(
                    size_bytes=len(b"invalid-publication-content"),
                    checksum_sha256="sha256:" + "0" * 64,
                    prefix=b"",
                )
                with self.subTest(reason=reason), patch.object(
                    runtime.file_upload_service, "measure_file_content", side_effect=failure,
                    return_value=measure_return,
                ) as measure, patch.object(
                    runtime.file_upload_service, "read_file_content", side_effect=failure,
                    return_value=b"invalid-publication-content",
                ) as read, patch_publication_evidence(wraps=prepare_publication_evidence) as prepare:
                    listed = client.get("/api/v1/document-jobs", headers=admin_headers)
                    self.assertEqual(listed.status_code, 200, listed.text)
                    list_actions = listed.json()["items"][0]["available_actions"]
                    self.assertTrue(list_actions["publish"]["enabled"])
                    self.assertEqual(listed.json()["items"][0]["delivery_status"], "ready_to_publish")
                    read.assert_not_called()
                    measure.assert_not_called()
                    prepare.assert_not_called()
                    # Batch 4B D2：详情接口默认走轻检查，不触发发布证据重读；/publications 与 POST /publish 强验完整证据。
                    detail = client.get(f"/api/v1/document-jobs/{job.id}", headers=admin_headers)
                    self.assertEqual(detail.status_code, 200, detail.text)
                    self.assertEqual(detail.json()["delivery_status"], "ready_to_publish")
                    self.assertTrue(detail.json()["available_actions"]["publish"]["enabled"])
                    prepare.assert_not_called()
                    read.assert_not_called()
                    measure.assert_not_called()
                    preflight = client.get(f"/api/v1/document-jobs/{job.id}/publications", headers=admin_headers)
                    self.assertEqual(preflight.status_code, 200, preflight.text)
                    actions = preflight.json()["available_actions"]
                    self.assertFalse(actions["publish"]["enabled"])
                    self.assertEqual(actions["publish"]["disabled_reason_code"], reason)
                    self.assertEqual({key: value for key, value in actions.items() if key != "publish"},
                        {key: value for key, value in list_actions.items() if key != "publish"})
                    evidence = next(check for check in preflight.json()["preflight_checks"]
                        if check["code"] == "publication_evidence")
                    self.assertEqual((evidence["status"], evidence["reason_code"]), ("blocked", reason))
                    published = client.post(f"/api/v1/document-jobs/{job.id}/publish", headers=admin_headers,
                        json={"request_id": str(uuid4()), "note": "验证证据拒绝", "expected_source": source})
                    self.assertEqual(published.status_code, status_code, published.text)
                    self.assertEqual(published.json()["error_code"], "conflict" if status_code == 409 else "service_unavailable")
                    self.assertEqual(published.json()["error"]["reason_code"], reason)
                    self.assertEqual(prepare.call_count, 2)
                    self.assertEqual(measure.call_count, 2)
                    read.assert_not_called()
                self.assertEqual(runtime.document_job_repository.get_document_job(job.id), job)
                self.assertEqual(runtime.document_job_repository.list_document_job_publications(job.id), [])

            with patch_publication_evidence() as prepare, patch.object(
                runtime.file_upload_service, "read_file_content", side_effect=AssertionError("非管理员不得读取正文"),
            ) as read:
                listed = client.get("/api/v1/document-jobs", headers=headers)
                detail = client.get(f"/api/v1/document-jobs/{job.id}", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(detail.status_code, 200, detail.text)
            actions = listed.json()["items"][0]["available_actions"]
            self.assertEqual(actions, detail.json()["available_actions"])
            self.assertEqual(actions["publish"]["disabled_reason_code"], "admin_required")
            prepare.assert_not_called()
            read.assert_not_called()


class DocumentJobListPublishStateTests(TestCase):
    environment = service_fixtures.DocumentJobListV2ServiceTests.environment
    verified = service_fixtures.DocumentJobListV2ServiceTests.verified

    def test_existing_state_reasons_and_order_are_preserved(self):
        cases = (
            ({}, "approved", "admin", True, None),
            ({"quality_status": "warning"}, "approved", "admin", True, None),
            ({}, "approved", "operator", True, "admin_required"),
            ({"quality_status": "pending"}, "approved", "admin", True, "quality_status_pending"),
            ({"quality_status": "blocked"}, "approved", "admin", True, "quality_status_blocked"),
            ({}, "unreviewed", "admin", True, "review_status_unreviewed"),
            ({}, "needs_fix", "admin", True, "review_status_needs_fix"),
            ({}, "blocked", "admin", True, "review_status_blocked"),
            ({}, "approved", "admin", False, "publication_disabled"),
            ({"archived_at": service_fixtures.NOW}, "approved", "admin", True, "publication_state_conflict"),
            ({"result_file_id": None}, "approved", "admin", True, "result_file_missing"),
            ({"status": "running", "stage": "uploading"}, "unreviewed", "admin", True, "job_not_completed"),
        )
        for changes, review, role, enabled, reason in cases:
            with self.subTest(changes=changes, review=review, role=role, enabled=enabled), self.environment("sqlite") as (
                jobs, files, service,
            ):
                job, file = self.verified(jobs, files, review=review)
                if changes:
                    job = jobs.update_document_job(job.id, **changes)
                service.read_model.settings.document_publication_enabled = enabled
                user = service_fixtures.ADMIN if role == "admin" else service_fixtures.USER
                with patch_use_case_clock(return_value=service_fixtures.NOW), patch_publication_evidence(side_effect=AssertionError("列表不得核验发布证据"),
                ) as prepare:
                    listed = service.queries.list_jobs(user=user, page=1, page_size=20, status_filter=None,
                        include_archived=True)
                    view, actions = listed.items[0]
                    action = actions["publish"]
                    self.assertEqual(action.enabled, reason is None)
                    self.assertEqual(action.disabled_reason_code, reason)
                    if reason is not None:
                        baseline, expected = service.read_model.build_job_read_view(job, user=user)
                        self.assertEqual(actions, expected)
                        self.assertEqual(view, baseline)
                        self.assertEqual(action.disabled_reason, action.disabled_reasons[0].message)
                prepare.assert_not_called()
