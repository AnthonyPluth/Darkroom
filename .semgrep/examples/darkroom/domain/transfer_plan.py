from darkroom.domain import transfer_engine


def plan_from_anywhere(opened, source, target, ids, readers, now):
    # ruleid: darkroom-transfer-plan-one-caller
    return transfer_engine.plan(opened, source, target, ids, readers, now)


def plan_through_an_alias(engine, opened, source, target, ids, readers, now):
    # ruleid: darkroom-transfer-plan-one-caller
    return engine.plan(opened, source, target, ids, readers, now)


def plan_something_else(schedule):
    # ok: darkroom-transfer-plan-one-caller
    return schedule.plan("monday")
