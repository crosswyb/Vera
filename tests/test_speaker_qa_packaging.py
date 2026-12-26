"""Expose the standalone QA tool's offline tests to discovery and the Darwin shard."""

from tools import test_build_speaker_qa_app


def load_tests(loader, tests, pattern):
    return loader.loadTestsFromModule(test_build_speaker_qa_app)
