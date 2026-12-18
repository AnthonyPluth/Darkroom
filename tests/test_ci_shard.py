import re
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from tools import ci_shard

ROOT = Path(__file__).resolve().parent.parent
CI = (ROOT / ".github/workflows/ci.yml").read_text()
SHARDED = ("python", "python-postgres")


def job(name):
    start = CI.index(f"\n  {name}:\n")
    following = re.search(r"\n  [a-z-]+:\n", CI[start + 1:])
    return CI[start:start + 1 + following.start()] if following else CI[start:]


def shard_count(name):
    steps = job(name)
    assert steps.count("\n    strategy:\n") == 1, name
    listed = re.search(r"\n    strategy:\n      fail-fast: false\n      matrix:\n        shard: \[([0-9, ]+)\]\n    steps:\n", steps)
    assert listed, name
    shards = [int(shard) for shard in listed.group(1).split(",")]
    assert shards == list(range(1, len(shards) + 1)), shards
    return len(shards)


def discovered_as_unittest_parallel_does():
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    assert not loader.errors, loader.errors
    return suite


def every_case(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from every_case(test)
        else:
            yield test


def class_suites(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            children = list(test)
            if children and all(isinstance(child, unittest.TestCase) for child in children):
                yield type(children[0])
            else:
                yield from class_suites(test)


def selected(occurrences, patterns):
    loader = unittest.TestLoader()
    loader.testNamePatterns = patterns
    return Counter(test.id() for kind in occurrences for test in loader.loadTestsFromTestCase(kind))


def discovered_from_a_to_m_only():
    return unittest.TestLoader().discover(str(ROOT / "tests"), pattern="test_[a-m]*.py", top_level_dir=str(ROOT))


def first_test_module(name):
    return next(part for part in name.split(".") if part.startswith("test_"))


class ShardPartition:
    def __init__(self):
        self.found = ci_shard.classes(ci_shard.discover())
        reference = discovered_as_unittest_parallel_does()
        self.occurrences = list(class_suites(reference))
        self.everything = Counter(test.id() for test in every_case(reference))
        self.loaded_whatever_the_patterns = selected(self.occurrences, ["no test is named this"])
        self.filtered = self.everything - self.loaded_whatever_the_patterns

    def shards(self, count):
        return [(patterns, selected(self.occurrences, patterns)) for patterns in (ci_shard.patterns(self.found, index, count) for index in range(1, count + 1))]

    def mismatch(self, shards):
        union: Counter[str] = Counter()
        for _, shard in shards:
            union += shard - self.loaded_whatever_the_patterns
        return self.filtered - union, union - self.filtered


class ShardSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.partition = ShardPartition()
        cls.found = cls.partition.found
        cls.occurrences = cls.partition.occurrences
        cls.everything = cls.partition.everything
        cls.loaded_whatever_the_patterns = cls.partition.loaded_whatever_the_patterns

    def test_the_workflow_shards_both_suites(self):
        self.assertEqual({name: shard_count(name) > 1 for name in SHARDED}, {name: True for name in SHARDED})

    def test_every_test_is_selected_by_exactly_one_shard_for_each_count_the_workflow_uses(self):
        self.assertEqual(sum(self.everything.values()), sum(Counter(test.id() for kind in self.occurrences for test in unittest.TestLoader().loadTestsFromTestCase(kind)).values()))
        for count in sorted({shard_count(name) for name in SHARDED}):
            with self.subTest(count=count):
                shards = self.partition.shards(count)
                for patterns, shard in shards:
                    self.assertTrue(all("*" in pattern for pattern in patterns))
                    self.assertTrue(shard - self.loaded_whatever_the_patterns)
                    self.assertEqual(shard & self.loaded_whatever_the_patterns, self.loaded_whatever_the_patterns)
                self.assertEqual(self.partition.mismatch(shards), (Counter(), Counter()))

    def test_the_partition_check_finds_the_tests_no_shard_selects_when_the_selector_discovers_fewer(self):
        with mock.patch.object(ci_shard, "discover", discovered_from_a_to_m_only):
            narrowed = ShardPartition()
        selected_by_none, selected_beyond_the_reference = narrowed.mismatch(narrowed.shards(min(shard_count(name) for name in SHARDED)))
        self.assertTrue(selected_by_none)
        self.assertEqual(selected_beyond_the_reference, Counter())
        self.assertEqual({name for name in selected_by_none if re.fullmatch(r"test_[a-m].*", first_test_module(name))}, set())
        self.assertTrue({name for name in self.partition.filtered if not re.fullmatch(r"test_[a-m].*", first_test_module(name))} <= set(selected_by_none))

    def test_only_a_class_without_test_methods_is_loaded_whatever_the_patterns(self):
        for name in self.loaded_whatever_the_patterns:
            with self.subTest(name):
                self.assertTrue(name.endswith(".runTest"))

    def test_a_large_class_is_dealt_test_by_test_and_a_small_one_whole(self):
        large = [name for name, methods in self.found.items() if len(methods) >= ci_shard.SPLIT_FROM]
        self.assertIn("tests.test_migrations.MigrationTests", large)
        for count in sorted({shard_count(name) for name in SHARDED}):
            shards = [ci_shard.patterns(self.found, index, count) for index in range(1, count + 1)]
            for name in large:
                with self.subTest(count=count, name=name):
                    self.assertEqual(sum(f"{name}.*" in shard for shard in shards), 0)
                    self.assertTrue(all(any(pattern.startswith(f"*{name}.") for pattern in shard) for shard in shards))
            small = next(name for name, methods in self.found.items() if len(methods) < ci_shard.SPLIT_FROM)
            self.assertEqual(sum(f"{small}.*" in shard for shard in shards), 1)


class SelectorTests(unittest.TestCase):
    def test_a_module_that_does_not_import_fails_the_selection(self):
        def broken(loader, *args, **kwargs):
            loader.errors.append("Failed to import test module: tests.test_broken")
            return unittest.TestSuite()

        with mock.patch.object(unittest.TestLoader, "discover", broken), redirect_stderr(StringIO()) as err:
            self.assertEqual(ci_shard.main(["1", "4"]), 1)
        self.assertIn("tests.test_broken", err.getvalue())

    def test_a_shard_outside_the_count_or_without_tests_is_refused(self):
        for argv in ([], ["0", "4"], ["5", "4"], ["1"], ["a", "4"]):
            with self.subTest(argv), redirect_stderr(StringIO()):
                self.assertEqual(ci_shard.main(argv), 2)
        with self.assertRaises(ValueError):
            ci_shard.patterns({"tests.test_x.Tests": ["test_a"]}, 2, 2)

    def test_patterns_are_dealt_round_robin_in_sorted_order(self):
        found = {"tests.test_a.A": ["test_x"], "tests.test_b.B": [f"test_{n}" for n in range(ci_shard.SPLIT_FROM)], "tests.test_c.C": ["test_y"]}
        dealt = ["tests.test_a.A.*", *(f"*tests.test_b.B.test_{n}" for n in range(ci_shard.SPLIT_FROM)), "tests.test_c.C.*"]
        self.assertEqual(ci_shard.units(found), dealt)
        self.assertEqual(ci_shard.patterns(found, 2, 3), dealt[1::3])

    def test_prints_one_pattern_a_line(self):
        found = {"tests.test_a.A": ["test_x"], "tests.test_b.B": ["test_y"]}
        with mock.patch.object(ci_shard, "classes", return_value=found), mock.patch.object(ci_shard, "discover"), redirect_stdout(StringIO()) as out:
            self.assertEqual(ci_shard.main(["2", "2"]), 0)
        self.assertEqual(out.getvalue(), "tests.test_b.B.*\n")


class WorkflowTests(unittest.TestCase):
    def test_each_shard_runs_the_suite_with_its_own_patterns(self):
        for name in SHARDED:
            with self.subTest(name):
                steps = job(name)
                self.assertIn("    strategy:\n      fail-fast: false\n      matrix:\n", steps)
                self.assertIn("          SHARD: ${{ matrix.shard }}\n          SHARDS: ${{ strategy.job-total }}\n", steps)
                self.assertIn('patterns=$(poetry run python tools/ci_shard.py "$SHARD" "$SHARDS")', steps)
                self.assertIn('poetry run unittest-parallel -t . -s tests --level class -j 4 ', steps)
                self.assertIn('"${selection[@]}"', steps)

    def test_the_shard_check_also_runs_outside_every_selection(self):
        for name in SHARDED:
            with self.subTest(name):
                steps = job(name)
                unselected = steps.index("        run: poetry run python -m unittest tests.test_ci_shard\n")
                self.assertLess(unselected, steps.index("tools/ci_shard.py"))
                self.assertIn("        if: matrix.shard == 1\n", steps[:unselected].rsplit("      - name: ", 1)[1])

    def test_the_coverage_floor_runs_once_on_every_shards_data_combined(self):
        self.assertEqual(CI.count("tools/fleet coverage-floor"), 1)
        combined = job("python-coverage")
        self.assertIn("tools/fleet coverage-floor coverage.json", combined)
        self.assertLess(combined.index("coverage combine"), combined.index("coverage json"))
        self.assertIn("needs: [changes, python]", combined)
        self.assertIn("pattern: coverage-*", combined)
        self.assertIn("name: coverage-${{ matrix.shard }}", job("python"))
        self.assertIn("include-hidden-files: true", job("python"))
