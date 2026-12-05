"""渲染器实现指纹稳定性与确定性回归测试。"""
from __future__ import annotations

import gc
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import CodeType

from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage
from app.services.renderer.render_plan import document_ir_hash
from app.services.renderer.resource_identity import (
    _code_object_sha256,
    renderer_implementation_identity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _compile_function_code(source: str, *, filename: str = "sample.py", func_name: str = "fn") -> CodeType:
    """编译给定函数源码并返回对应的 CodeType。"""
    namespace: dict[str, object] = {}
    exec(compile(source, filename, "exec"), namespace)
    return namespace[func_name].__code__


def _sample_document_ir(*, include_nonfinite: bool = False) -> DocumentIR:
    """构造最小有效 DocumentIR，用于触发包含嵌套函数的 document_ir_hash 执行路径。"""
    block_metadata = {"probe": float("nan")} if include_nonfinite else {}
    return DocumentIR(
        metadata=DocumentIRMetadata(
            job_id="job-identity-test",
            source_file_id="file-identity-test",
            document_language="zh",
        ),
        pages=[DocumentIRPage(index=0, width=595.0, height=842.0)],
        blocks=[
            DocumentIRBlock(
                id="b1",
                type="paragraph",
                order=0,
                page_index=0,
                text="sample",
                metadata=block_metadata,
            )
        ],
    )


class RendererResourceIdentityTests(unittest.TestCase):
    """验证 renderer_implementation_identity 在运行期和跨进程条件下保持确定性。"""

    def test_renderer_implementation_identity_stable_after_nested_code_execution_and_extra_refs(self):
        """执行含嵌套函数的 document_ir_hash 并增持常量引用后，指纹必须保持完全一致。"""
        before = renderer_implementation_identity()

        self.assertEqual(before["schema_version"], "renderer-python-code/v1")
        self.assertRegex(before["implementation_sha256"], r"^[0-9a-f]{64}$")
        # 首次调用即应覆盖原本在渲染期才惰性导入的子模块，避免冷/热进程集合不一致。
        self.assertIn("app.services.renderer.table_content_evidence", before["modules"])
        self.assertIn("app.services.renderer.table_placeholder_evidence", before["modules"])

        # 刻意增持 co_consts 引用并执行有限/非有限两条路径，复现旧 marshal v4 FLAG_REF 漂移触发条件。
        extra_refs = list(document_ir_hash.__code__.co_consts)
        document_ir_hash(_sample_document_ir())
        document_ir_hash(_sample_document_ir(include_nonfinite=True))
        after_exec = renderer_implementation_identity()
        self.assertEqual(after_exec, before)

        # 释放额外引用并触发 GC 后再次校验。
        extra_refs.clear()
        gc.collect()
        after_gc = renderer_implementation_identity()
        self.assertEqual(after_gc, before)

    def test_code_object_sha256_detects_semantic_changes_and_ignores_filename_and_frozenset_order(self):
        """代码对象指纹应忽略宿主路径与 frozenset 顺序，同时对真实语义与常量类型变化敏感。"""
        source_v1 = (
            "def fn(x):\n"
            "    def inner(v):\n"
            "        return v + 1\n"
            "    return inner(x)\n"
        )
        source_v2 = (
            "def fn(x):\n"
            "    def inner(v):\n"
            "        return v + 2\n"
            "    return inner(x)\n"
        )
        code_host_a = _compile_function_code(source_v1, filename="/srv/worker-a/render.py")
        code_host_b = _compile_function_code(source_v1, filename="/opt/worker-b/render.py")
        code_nested_changed = _compile_function_code(source_v2, filename="/srv/worker-a/render.py")

        self.assertEqual(_code_object_sha256(code_host_a), _code_object_sha256(code_host_b))
        self.assertNotEqual(_code_object_sha256(code_host_a), _code_object_sha256(code_nested_changed))

        # 异常表（try/except 覆盖范围）变化必须反映到指纹中。
        exc_v1 = _compile_function_code(
            "def fn(x):\n"
            "    try:\n"
            "        return x + 1\n"
            "    except ValueError:\n"
            "        return 0\n"
        )
        exc_v2 = _compile_function_code(
            "def fn(x):\n"
            "    try:\n"
            "        y = x + 1\n"
            "    except ValueError:\n"
            "        return 0\n"
            "    return y\n"
        )
        self.assertNotEqual(_code_object_sha256(exc_v1), _code_object_sha256(exc_v2))

        # 异构 frozenset 常量内容一致但顺序不同应产出相同指纹；元素不同则必须不同。
        base_code = _compile_function_code("def fn():\n    return None\n")
        fs_a = base_code.replace(co_consts=(None, frozenset({1, "a", (2, 3)})))
        fs_b = base_code.replace(co_consts=(None, frozenset({(2, 3), "a", 1})))
        fs_c = base_code.replace(co_consts=(None, frozenset({1, "b", (2, 3)})))
        self.assertEqual(_code_object_sha256(fs_a), _code_object_sha256(fs_b))
        self.assertNotEqual(_code_object_sha256(fs_a), _code_object_sha256(fs_c))

        # 不同类型但 Python 相等的常量不可碰撞（True vs 1、-0.0 vs +0.0、bytes vs str、tuple vs frozenset）。
        self.assertNotEqual(
            _code_object_sha256(base_code.replace(co_consts=(None, True))),
            _code_object_sha256(base_code.replace(co_consts=(None, 1))),
        )
        self.assertNotEqual(
            _code_object_sha256(base_code.replace(co_consts=(None, -0.0))),
            _code_object_sha256(base_code.replace(co_consts=(None, 0.0))),
        )
        self.assertNotEqual(
            _code_object_sha256(base_code.replace(co_consts=(None, b"abc"))),
            _code_object_sha256(base_code.replace(co_consts=(None, "abc"))),
        )
        self.assertNotEqual(
            _code_object_sha256(base_code.replace(co_consts=(None, ("a", "b")))),
            _code_object_sha256(base_code.replace(co_consts=(None, frozenset({"a", "b"})))),
        )

        # 特殊常量（Ellipsis、complex、inf、nan、bytearray）应可确定性哈希。
        special_code = base_code.replace(
            co_consts=(None, ..., 1 + 2j, float("inf"), float("-inf"), float("nan"), bytearray(b"xy")),
        )
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", _code_object_sha256(special_code)))

        # 不支持的常量类型必须显式抛错，禁止静默退化为 repr。
        unsupported_code = base_code.replace(co_consts=(None, object()))
        with self.assertRaises(TypeError):
            _code_object_sha256(unsupported_code)

    def test_renderer_implementation_identity_consistent_across_cold_warm_and_hashseed_subprocesses(self):
        """冷启动最小导入进程与热执行进程在不同 PYTHONHASHSEED 下必须得到完全相同的实现指纹。"""
        cold_script = (
            "import json\n"
            "from app.services.renderer.resource_identity import renderer_implementation_identity\n"
            "print(json.dumps(renderer_implementation_identity(), sort_keys=True))\n"
        )
        warm_script = (
            "import json\n"
            "import app.domains.document_jobs.render_execution\n"
            "import app.services.renderer.table_content_evidence\n"
            "import app.services.renderer.table_placeholder_evidence\n"
            "from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage\n"
            "from app.services.renderer.render_plan import document_ir_hash\n"
            "from app.services.renderer.resource_identity import renderer_implementation_identity\n"
            "ir = DocumentIR(\n"
            "    metadata=DocumentIRMetadata(job_id='job-warm', source_file_id='file-warm', document_language='zh'),\n"
            "    pages=[DocumentIRPage(index=0, width=595.0, height=842.0)],\n"
            "    blocks=[DocumentIRBlock(id='b1', type='paragraph', order=0, page_index=0, text='warm')],\n"
            ")\n"
            "document_ir_hash(ir)\n"
            "print(json.dumps(renderer_implementation_identity(), sort_keys=True))\n"
        )

        def _run(script: str, *, hash_seed: str) -> dict:
            env = {
                **os.environ,
                "PYTHONHASHSEED": hash_seed,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)

        cold_identity = _run(cold_script, hash_seed="1")
        warm_identity = _run(warm_script, hash_seed="42")

        self.assertEqual(cold_identity, warm_identity)
        self.assertEqual(cold_identity["schema_version"], "renderer-python-code/v1")
        self.assertIn("app.services.renderer.table_content_evidence", cold_identity["modules"])
        self.assertIn("app.services.renderer.table_placeholder_evidence", cold_identity["modules"])


if __name__ == "__main__":
    unittest.main()
