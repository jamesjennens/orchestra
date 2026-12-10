"""Trusted writer: intent, then comment, then commit (jjbp-j02.678 PLAN-678-r7 section 5). Skeleton: raises."""


class JournalUnreadable(Exception):
    pass


PREFIX = "Kind: lane-file-event-v1\n"


def build_payload(**fields):
    raise NotImplementedError("build_payload")


def event_id(payload):
    raise NotImplementedError("event_id")


class Journal:
    def __init__(self, directory):
        raise NotImplementedError("Journal")


def lane_file_open(journal, task, port, writer_actor):
    raise NotImplementedError("lane_file_open")
