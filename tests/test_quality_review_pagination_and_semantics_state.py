"""长文档 >100 张表游标分页与整份报告级表格语义确认投影测试（P2-1）。"""

from __future__ import annotations

import io
import json
import unittest
import zipfile

from tests.document_job_list_query_v2_publication_fixtures import (
    PARAMETER_TABLE_WITH_AMBIGUOUS_SPAN,
    V2PublicationFixture,
)

SIMPLE_TABLE_HTML = "<table><tr><th>Item</th><th>Spec</th></tr><tr><td>A</td><td>1</td></tr></table>"


def _package_with_tables(total_tables: int, *, ambiguous_last: bool) -> bytes:
    # 将多张轻量表分布在若干源页中，使前 100 张表干净、仅末尾表携带疑似数值列归属问题。
    pages: list[list[dict]] = []
    per_page = 10
    for start in range(0, total_tables, per_page):
        page_blocks = []
        for idx in range(start, min(total_tables, start + per_page)):
            html = (
                PARAMETER_TABLE_WITH_AMBIGUOUS_SPAN
                if ambiguous_last and idx == total_tables - 1
                else SIMPLE_TABLE_HTML
            )
            row_in_page = idx - start
            y0 = 40 + row_in_page * 90
            page_blocks.append(
                {
                    "type": "table",
                    "bbox": [50, y0, 950, y0 + 70],
                    "content": {"html": html},
                }
            )
        pages.append(page_blocks)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(pages))
    return buf.getvalue()


class QualityReviewPaginationAndSemanticsStateTests(V2PublicationFixture, unittest.TestCase):
    """核验 >100 张表时整份报告级语义确认不丢失，且游标分页能取回第 101+ 张表。"""

    def test_over_100_tables_reports_confirmation_required_on_page_one_and_quality_endpoint(self) -> None:
        package = _package_with_tables(105, ambiguous_last=True)
        with self.runtime(source_package=package) as (
            runtime, execution, _, job, _, client, headers,
        ):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            base_url = f"/api/v1/document-jobs/{job.id}"

            quality_resp = client.get(f"{base_url}/quality", headers=headers)
            self.assertEqual(quality_resp.status_code, 200, quality_resp.text)
            quality_body = quality_resp.json()
            self.assertIs(quality_body["table_semantics_confirmation_required"], True)
            required_sha = quality_body["required_table_semantics_report_sha256"]
            self.assertRegex(required_sha, r"^[0-9a-f]{64}$")

            # 第 1 页仅包含前 100 张干净表，但 report 摘要必须反映整份报告的语义确认状态与总计数。
            page1_resp = client.get(f"{base_url}/quality/tables", params={"limit": 100}, headers=headers)
            self.assertEqual(page1_resp.status_code, 200, page1_resp.text)
            page1 = page1_resp.json()
            self.assertEqual(len(page1["items"]), 100)
            self.assertIsNotNone(page1["next_cursor"])
            self.assertEqual(sum(len(t.get("value_column_findings") or []) for t in page1["items"]), 0)
            self.assertEqual(page1["report"]["report_sha256"], required_sha)
            self.assertIs(page1["report"]["table_semantics_confirmation_required"], True)
            self.assertEqual(page1["report"]["table_semantics_findings_count"], 1)

            # 续拉第 2 页可取回第 101–105 张表与真实疑似发现及核定绑定。
            page2_resp = client.get(
                f"{base_url}/quality/tables",
                params={"limit": 100, "cursor": page1["next_cursor"]},
                headers=headers,
            )
            self.assertEqual(page2_resp.status_code, 200, page2_resp.text)
            page2 = page2_resp.json()
            self.assertEqual(len(page2["items"]), 5)
            self.assertIsNone(page2["next_cursor"])
            last_table = page2["items"][-1]
            self.assertEqual(len(last_table["value_column_findings"]), 1)
            self.assertEqual(len(last_table["value_column_review_bindings"]), 1)

            # 凭 /quality 返回的整份报告摘要直接批准成功，不被前 100 项分页卡住。
            source = dict(quality_body["source"])
            source.pop("ir_file_id", None)
            approve = client.patch(
                f"{base_url}/review",
                headers=headers,
                json={
                    "status": "approved",
                    "expected_source": source,
                    "acknowledged_table_semantics_report_sha256": required_sha,
                },
            )
            self.assertEqual(approve.status_code, 200, approve.text)
            self.assertEqual(approve.json()["review"]["status"], "approved")

    def test_clean_tables_omit_required_hash_and_report_zero_findings(self) -> None:
        package = _package_with_tables(2, ambiguous_last=False)
        with self.runtime(source_package=package) as (
            runtime, execution, _, job, _, client, headers,
        ):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            base_url = f"/api/v1/document-jobs/{job.id}"

            quality_body = client.get(f"{base_url}/quality", headers=headers).json()
            self.assertIs(quality_body["table_semantics_confirmation_required"], False)
            self.assertNotIn("required_table_semantics_report_sha256", quality_body)

            tables_body = client.get(f"{base_url}/quality/tables", params={"limit": 100}, headers=headers).json()
            self.assertIs(tables_body["report"]["table_semantics_confirmation_required"], False)
            self.assertEqual(tables_body["report"]["table_semantics_findings_count"], 0)

    def test_corrupted_table_summary_marks_confirmation_required_without_hash(self) -> None:
        package = _package_with_tables(1, ambiguous_last=True)
        with self.runtime(source_package=package) as (
            runtime, execution, _, job, _, client, headers,
        ):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            record = runtime.document_file_repository.get_document_file(result.result_file_id)
            corrupted = dict(record.metadata)
            corrupted["table_evidence_summary"] = {"issue_codes": "broken"}
            runtime.document_file_repository.update_document_file(record.id, metadata=corrupted)
            stored_job = runtime.document_job_repository.get_document_job(job.id)
            if stored_job.prepared_result is not None:
                broken_file = stored_job.prepared_result.file.model_copy(
                    update={"metadata": corrupted}
                )
                broken_receipt = stored_job.prepared_result.model_copy(
                    update={"file": broken_file}
                )
                runtime.document_job_repository.update_document_job(
                    job.id, prepared_result=broken_receipt
                )

            quality_resp = client.get(f"/api/v1/document-jobs/{job.id}/quality", headers=headers)
            self.assertEqual(quality_resp.status_code, 200, quality_resp.text)
            quality_body = quality_resp.json()
            self.assertIs(quality_body["table_semantics_confirmation_required"], True)
            self.assertNotIn("required_table_semantics_report_sha256", quality_body)


if __name__ == "__main__":
    unittest.main()
