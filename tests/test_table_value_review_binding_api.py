"""GET /quality/tables 人工核定来源身份绑定（value_column_review_bindings）定向合同测试（P1-2）。"""

from __future__ import annotations

import hashlib
import io
import json
import unittest
import zipfile

from tests.document_job_list_query_v2_publication_fixtures import V2PublicationFixture
from tests.test_table_value_column_span import _GS008_ROWS
from tests.test_table_value_column_span_delivery import _gs008_package


TABLE_A_HTML = (
    "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
    '<tr><td>Input Offset A</td><td colspan="2">10</td><td>20</td><td>uV</td></tr></table>'
)
TABLE_B_HTML = (
    "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
    '<tr><td>Input Offset B</td><td colspan="2">20</td><td>40</td><td>uV</td></tr></table>'
)


def _same_page_two_tables_package() -> bytes:
    content_v2 = [
        [
            {
                "type": "table",
                "bbox": [50, 100, 950, 300],
                "content": {"html": TABLE_A_HTML},
            },
            {
                "type": "table",
                "bbox": [50, 350, 950, 550],
                "content": {"html": TABLE_B_HTML},
            },
        ]
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(content_v2))
    return buf.getvalue()


def _cross_page_multifragment_and_single_table_package() -> bytes:
    """构造同时包含 1 张跨页 2 片段逻辑表（第 2 页存在数值跨列歧义）与 1 张单片段表的 MinerU v2 包。"""
    page1_part = (
        "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
        "<tr><td>Input Offset P1</td><td>1</td><td>2</td><td>3</td><td>uV</td></tr></table>"
    )
    page2_part = (
        "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
        '<tr><td>Input Offset P2</td><td colspan="2">15</td><td>30</td><td>uV</td></tr></table>'
    )
    content_v2 = [
        [
            {
                "type": "table",
                "bbox": [40, 650, 960, 960],
                "content": {
                    "table_caption": [{"type": "text", "content": "Table 1. Electrical Characteristics"}],
                    "html": page1_part,
                },
            },
        ],
        [
            {
                "type": "table",
                "bbox": [40, 40, 960, 340],
                "content": {
                    "table_caption": [{"type": "text", "content": "Table 1. Electrical Characteristics (continued)"}],
                    "html": page2_part,
                },
            },
            {
                "type": "table",
                "bbox": [40, 500, 960, 760],
                "content": {
                    "table_caption": [{"type": "text", "content": "Table 2. Standalone Limits"}],
                    "html": TABLE_B_HTML,
                },
            },
        ],
    ]
    layout = {"pdf_info": [{"page_idx": idx, "page_size": [1000, 1000]} for idx in range(2)]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(content_v2))
        archive.writestr("layout.json", json.dumps(layout))
    return buf.getvalue()


class TableValueReviewBindingApiTests(V2PublicationFixture, unittest.TestCase):
    """核验同页多表核定绑定投影、字段完整性、无原文泄露以及全核定后自动省略。"""

    def test_same_page_two_tables_expose_distinct_bound_provenance_and_cell_hashes(self) -> None:
        package_bytes = _same_page_two_tables_package()
        with zipfile.ZipFile(io.BytesIO(package_bytes)) as archive:
            expected_content_list_sha256 = hashlib.sha256(
                archive.read("sample_content_list_v2.json")
            ).hexdigest()
        expected_hash_a = hashlib.sha256(TABLE_A_HTML.encode("utf-8")).hexdigest()
        expected_hash_b = hashlib.sha256(TABLE_B_HTML.encode("utf-8")).hexdigest()

        with self.runtime(source_package=package_bytes) as (
            runtime, execution, _, job, _, client, headers,
        ):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            source_file = runtime.document_file_repository.get_document_file(result.source_file_id)
            expected_pdf_sha256 = source_file.checksum_sha256.removeprefix("sha256:")

            response = client.get(f"/api/v1/document-jobs/{job.id}/quality/tables", headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("Input Offset A", response.text)
            self.assertNotIn("<table>", response.text)

            body = response.json()
            report_sha256 = body["report"]["report_sha256"]
            self.assertEqual(len(body["items"]), 2)

            bindings_by_pointer = {}
            for table in body["items"]:
                finding, = table["value_column_findings"]
                binding, = table["value_column_review_bindings"]
                self.assertEqual(binding["schema_version"], "table-value-column-review/v1")
                self.assertEqual(binding["report_sha256"], report_sha256)
                self.assertEqual(binding["generation"], result.retry_count)
                self.assertEqual(binding["table_id"], table["table_id"])
                self.assertEqual(binding["fragment_id"], finding["fragment_id"])
                self.assertEqual(binding["page_index"], 0)
                self.assertEqual(binding["content_list_sha256"], expected_content_list_sha256)
                self.assertEqual(binding["source_pdf_sha256"], expected_pdf_sha256)
                self.assertEqual(binding["normalizer_version"], "table-html/v1")

                cell, = binding["cells"]
                self.assertEqual(cell["finding_id"], finding["finding_id"])
                self.assertEqual(cell["cell_id"], finding["cell_id"])
                self.assertEqual(cell["source_row_index"], finding["source_row_index"])
                self.assertEqual(cell["source_cell_index"], 1)
                self.assertEqual(cell["original_column_range"], [finding["column"], finding["end_column"]])
                self.assertRegex(cell["content_sha256"], r"^[0-9a-f]{64}$")
                bindings_by_pointer[binding["json_pointer"]] = (finding["value"], binding, cell)

            self.assertEqual(set(bindings_by_pointer), {"/0/0", "/0/1"})
            val_a, bind_a, cell_a = bindings_by_pointer["/0/0"]
            val_b, bind_b, cell_b = bindings_by_pointer["/0/1"]
            self.assertEqual((val_a, bind_a["raw_html_sha256"]), ("10", expected_hash_a))
            self.assertEqual((val_b, bind_b["raw_html_sha256"]), ("20", expected_hash_b))
            self.assertNotEqual(bind_a["fragment_id"], bind_b["fragment_id"])
            self.assertNotEqual(cell_a["content_sha256"], cell_b["content_sha256"])

    def test_resolved_table_omits_value_column_review_bindings(self) -> None:
        from tests.test_online_table_value_quality import OnlineTableValueQualityTests

        helper = OnlineTableValueQualityTests()
        with self.runtime(source_package=_gs008_package(_GS008_ROWS)) as (
            runtime, execution, _, job, _, client, headers,
        ):
            helper._install_review(runtime, execution, job, repair_count=2)
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            response = client.get(f"/api/v1/document-jobs/{job.id}/quality/tables", headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            table, = response.json()["items"]
            self.assertEqual(table["value_column_findings"], [])
            self.assertNotIn("unresolved_value_columns", table)
            self.assertNotIn("value_column_review_bindings", table)

    def test_cross_page_multifragment_table_omits_bindings_while_single_fragment_keeps_binding(self) -> None:
        package_bytes = _cross_page_multifragment_and_single_table_package()
        with self.runtime(source_package=package_bytes) as (
            _runtime, execution, _, job, _, client, headers,
        ):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            response = client.get(f"/api/v1/document-jobs/{job.id}/quality/tables", headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertTrue(body["report"]["table_semantics_confirmation_required"])
            self.assertEqual(body["report"]["table_semantics_findings_count"], 2)
            self.assertEqual(len(body["items"]), 2)

            multifragment = next(item for item in body["items"] if len(item["source_spans"]) == 2)
            singlefragment = next(item for item in body["items"] if len(item["source_spans"]) == 1)

            # 跨页多片段表保留待确认发现与双片段 source_spans，但短期收敛不投影可操作 binding。
            self.assertEqual(multifragment["render_state"], "native")
            self.assertEqual(len(multifragment["value_column_findings"]), 1)
            self.assertEqual(multifragment["value_column_findings"][0]["value"], "15")
            self.assertNotIn("value_column_review_bindings", multifragment)

            # 同报告内的单片段原生表仍正常返回完整 binding。
            self.assertEqual(singlefragment["render_state"], "native")
            self.assertEqual(len(singlefragment["value_column_findings"]), 1)
            self.assertEqual(len(singlefragment["value_column_review_bindings"]), 1)
            self.assertEqual(singlefragment["value_column_review_bindings"][0]["json_pointer"], "/1/1")

            # P2-08：报告与 /quality 准确分离统计可操作（单片段）与只读（跨页多片段）问题数。
            self.assertEqual(body["report"]["table_semantics_actionable_findings_count"], 1)
            self.assertEqual(body["report"]["table_semantics_readonly_findings_count"], 1)
            quality = client.get(f"/api/v1/document-jobs/{job.id}/quality", headers=headers).json()
            self.assertEqual(quality["table_semantics_findings_count"], 2)
            self.assertEqual(quality["table_semantics_actionable_findings_count"], 1)
            self.assertEqual(quality["table_semantics_readonly_findings_count"], 1)

            # P2-07：actionable=true 仅返回可核定单片段表。
            actionable_only = client.get(
                f"/api/v1/document-jobs/{job.id}/quality/tables",
                params={"actionable": "true"},
                headers=headers,
            ).json()
            self.assertEqual(len(actionable_only["items"]), 1)
            self.assertEqual(actionable_only["items"][0]["table_id"], singlefragment["table_id"])

    def test_readonly_only_multifragment_table_reports_zero_actionable_and_positive_readonly(self) -> None:
        page1_part = (
            "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
            "<tr><td>Input Offset P1</td><td>1</td><td>2</td><td>3</td><td>uV</td></tr></table>"
        )
        page2_part = (
            "<table><tr><th>Parameter</th><th>MIN</th><th>TYP</th><th>MAX</th><th>UNIT</th></tr>"
            '<tr><td>Input Offset P2</td><td colspan="2">15</td><td>30</td><td>uV</td></tr></table>'
        )
        content_v2 = [
            [{"type": "table", "bbox": [40, 650, 960, 960], "content": {"table_caption": [{"type": "text", "content": "Table 1. Electrical"}], "html": page1_part}}],
            [{"type": "table", "bbox": [40, 40, 960, 340], "content": {"table_caption": [{"type": "text", "content": "Table 1. Electrical (continued)"}], "html": page2_part}}],
        ]
        layout = {"pdf_info": [{"page_idx": idx, "page_size": [1000, 1000]} for idx in range(2)]}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("sample_content_list_v2.json", json.dumps(content_v2))
            archive.writestr("layout.json", json.dumps(layout))
        with self.runtime(source_package=buf.getvalue()) as (_runtime, execution, _, job, _, client, headers):
            result = execution.execute_job(job.id)
            self.assertEqual(result.status, "succeeded", result.error_message)
            tables = client.get(f"/api/v1/document-jobs/{job.id}/quality/tables", headers=headers).json()
            self.assertEqual(tables["report"]["table_semantics_findings_count"], 1)
            self.assertEqual(tables["report"]["table_semantics_actionable_findings_count"], 0)
            self.assertEqual(tables["report"]["table_semantics_readonly_findings_count"], 1)
            quality = client.get(f"/api/v1/document-jobs/{job.id}/quality", headers=headers).json()
            self.assertEqual(quality["table_semantics_findings_count"], 1)
            self.assertEqual(quality["table_semantics_actionable_findings_count"], 0)
            self.assertEqual(quality["table_semantics_readonly_findings_count"], 1)
            actionable_only = client.get(
                f"/api/v1/document-jobs/{job.id}/quality/tables",
                params={"actionable": "true"},
                headers=headers,
            ).json()
            self.assertEqual(actionable_only["items"], [])


if __name__ == "__main__":
    unittest.main()
