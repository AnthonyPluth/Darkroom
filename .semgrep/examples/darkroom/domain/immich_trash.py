def trash_from_anywhere(reader, asset_id):
    # ruleid: darkroom-immich-trash-one-caller
    return reader.transfer_trash(asset_id)


def trash_through_the_client(client, key, asset_id):
    # ruleid: darkroom-immich-trash-one-caller
    return client.trash_asset(key, asset_id)


def trash_with_the_flag(client, key):
    # ruleid: darkroom-immich-trash-one-caller,darkroom-immich-no-other-asset-writes
    return client.call("DELETE", "/api/assets", key=key, trashing=True)


def delete_by_hand(client, key):
    # ruleid: darkroom-immich-no-other-asset-writes
    return client.call("DELETE", "/api/assets", key=key)
