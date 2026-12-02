# ruleid: darkroom-transfer-engine-not-from-routes
from darkroom.domain import transfer_engine


def start_from_a_route(opened, source, target, ids, readers, now):
    # ruleid: darkroom-transfer-engine-not-from-routes
    return transfer_engine.run_all(opened, None, now)


def start_through_the_view(transfer_view, opened, settings, person, recipient, ids, now):
    # ok: darkroom-transfer-engine-not-from-routes
    return transfer_view.start(opened, settings, person, recipient, ids, now)
