"""Lane-file registration (jjbp-j02.678 PLAN-678-r7 section 2). Skeleton: every behaviour raises."""

class RegistrationRefused(Exception):
    def __init__(self, field, reason):
        super().__init__("%s: %s" % (field, reason))
        self.field = field
        self.reason = reason


ACTOR_PATTERN = None
KINDS = None


def validate_registration(doc, *, lane_map, roots_entries, membership):
    raise NotImplementedError("validate_registration")


def names_may_overlap(a, b):
    raise NotImplementedError("names_may_overlap")


def registrations_overlap(a, b):
    raise NotImplementedError("registrations_overlap")


def overlap_decision(a, b):
    raise NotImplementedError("overlap_decision")


def resolve_event_matches(matches):
    raise NotImplementedError("resolve_event_matches")


def write_generation(directory, doc):
    raise NotImplementedError("write_generation")


def next_generation(previous, *, status=None, coordinator=None, coordinator_identity=None):
    raise NotImplementedError("next_generation")
