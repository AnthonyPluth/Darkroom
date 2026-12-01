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


from darkroom.domain.transfer_engine import plan as plan_directly


def plan_through_a_direct_import(opened, source, target, ids, readers, now):
    # ruleid: darkroom-transfer-plan-one-caller
    return plan_directly(opened, source, target, ids, readers, now)


def plan_by_the_full_path(opened, source, target, ids, readers, now):
    # ruleid: darkroom-transfer-plan-one-caller
    return darkroom.domain.transfer_engine.plan(opened, source, target, ids, readers, now)


def plan_the_transport(transport, opened, photos, held, problem):
    # ok: darkroom-transfer-plan-one-caller
    return transport.plan(opened, photos, held, problem)
