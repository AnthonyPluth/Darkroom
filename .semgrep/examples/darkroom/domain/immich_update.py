from darkroom.domain import managed_enrich
from darkroom.providers import immich


def fill_from_anywhere(reader, asset_id, body, sending):
    # ruleid: darkroom-immich-update-one-caller
    return reader.fill(asset_id, body, sending)


def fill_a_fallback_from_anywhere(reader, asset_id, body, sending):
    # ruleid: darkroom-immich-update-one-caller
    return reader.fill(asset_id, body, sending, no_capture_tag=True)


def update_by_hand(client, key, asset_id):
    # ruleid: darkroom-immich-update-asset-provider-only
    return client.update_asset(key, asset_id, {"description": "x"})


def ask_for_the_all_form(client, key, owner):
    # ruleid: darkroom-immich-update-one-caller
    return immich.ManagedReader(client, key, owner, access="read", form="all")


def ask_for_the_scoped_reader(client, key, owner):
    # ok: darkroom-immich-update-one-caller
    return immich.ManagedReader(client, key, owner, access="read")


def build_the_writer(client, key, owner):
    # ruleid: darkroom-immich-update-one-caller
    return immich.EnrichReader(client, key, owner)


def send_the_route_by_hand(client, key, asset_id):
    # ruleid: darkroom-immich-update-asset-provider-only,darkroom-immich-no-other-asset-writes
    return client.call("PUT", f"/api/assets/{asset_id}", key=key, body={}, enriching=True)


def put_without_the_flag(client, key, asset_id):
    # ruleid: darkroom-immich-no-other-asset-writes
    return client.call("PUT", f"/api/assets/{asset_id}", key=key, body={})


def delete_an_asset(client, key, asset_id):
    # ruleid: darkroom-immich-no-other-asset-writes
    return client.call("DELETE", f"/api/assets/{asset_id}", key=key)


def patch_an_asset(client, key, asset_id):
    # ruleid: darkroom-immich-no-other-asset-writes
    return client.open("PATCH", f"/api/assets/{asset_id}", key)


def read_an_asset(client, key, asset_id):
    # ok: darkroom-immich-update-one-caller,darkroom-immich-no-other-asset-writes
    return client.call("GET", f"/api/assets/{asset_id}", key=key)


def enrich_through_the_module(opened, reader, receipt_id, now):
    # ok: darkroom-immich-update-one-caller,darkroom-immich-update-asset-provider-only
    return managed_enrich.send(opened, reader, receipt_id, now)
