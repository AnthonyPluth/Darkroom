from darkroom.domain import transfer_engine


def start(opened, source, target, ids, readers, now):
    # ok: darkroom-transfer-plan-one-caller
    return transfer_engine.plan(opened, source, target, ids, readers, now)
