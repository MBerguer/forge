#!/usr/bin/env python3
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import local_forge as lf


class TestLocalForge(unittest.TestCase):
    def test_extract_json_block_fenced_and_prose(self):
        raw = 'Here is the plan:\n```json\n{"tasks": [{"id": "T1"}]}\n```\nDone!'
        self.assertEqual(lf.extract_json_block(raw), {"tasks": [{"id": "T1"}]})

    def test_extract_json_block_raw_array(self):
        raw = 'Sure: [{"id": "T1.1"}, {"id": "T1.2"}]'
        self.assertEqual(lf.extract_json_block(raw), [{"id": "T1.1"}, {"id": "T1.2"}])

    def test_next_ready_task_and_rewire(self):
        tasks = [
            {"id": "T1", "status": "done", "depends_on": []},
            {"id": "T2", "status": "pending", "depends_on": ["T1"]},
            {"id": "T3", "status": "pending", "depends_on": ["T2"]},
        ]
        self.assertEqual(lf.next_ready_task(tasks)["id"], "T2")

        # Simulate splitting T2 -> T2.1, T2.2
        tasks[1]["status"] = "split"
        children = [
            {"id": "T2.1", "status": "pending", "depends_on": ["T1"]},
            {"id": "T2.2", "status": "pending", "depends_on": ["T2.1"]},
        ]
        tasks[2:2] = children
        lf.rewire_dependencies(tasks, "T2", "T2.2")

        self.assertEqual(tasks[-1]["depends_on"], ["T2.2"])
        self.assertEqual(lf.next_ready_task(tasks)["id"], "T2.1")

        # Complete T2.1 -> T2.2 becomes ready, T3 still waits
        tasks[2]["status"] = "done"
        self.assertEqual(lf.next_ready_task(tasks)["id"], "T2.2")
        tasks[3]["status"] = "done"
        self.assertEqual(lf.next_ready_task(tasks)["id"], "T3")

    def test_safe_path_blocks_escape(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self.assertTrue(str(lf.safe_path(root, "src/app.js")).startswith(str(root.resolve())))
            with self.assertRaises(ValueError):
                lf.safe_path(root, "../outside.txt")

    def test_git_rollback_preserves_forge_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lf.ensure_git(root)
            (root / "good.txt").write_text("v1", encoding="utf-8")
            lf.git_commit_all(root, "add good.txt")
            lf.save_tasks(root, {"milestone": 1, "tasks": [{"id": "T1", "status": "pending"}]})

            # Simulate broken failed task edits
            (root / "good.txt").write_text("BROKEN", encoding="utf-8")
            (root / "junk.tmp").write_text("trash", encoding="utf-8")
            lf.git_rollback_working_tree(root)

            self.assertEqual((root / "good.txt").read_text(encoding="utf-8"), "v1")
            self.assertFalse((root / "junk.tmp").exists())
            self.assertEqual(lf.load_tasks(root)["tasks"][0]["id"], "T1")

    def test_model_sampling_defaults(self):
        self.assertEqual(lf.model_sampling_defaults("qwen3.8-35b-a3b-distill")["temperature"], 0.6)
        self.assertEqual(lf.model_sampling_defaults("inkling-2-mini-mlx")["temperature"], 1.0)
        self.assertEqual(lf.model_sampling_defaults("flint")["top_k"], 20)


if __name__ == "__main__":
    unittest.main()
