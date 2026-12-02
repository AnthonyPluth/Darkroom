class Engine:
    def trash_half(self, asset_id):
        # ok: darkroom-immich-trash-one-caller,darkroom-immich-trash-engine-only-transfer-trash
        self.readers.source.transfer_trash(asset_id)

    def trash_through_the_client(self, key, asset_id):
        # ruleid: darkroom-immich-trash-engine-only-transfer-trash
        self.readers.source.client.trash_asset(key, asset_id)

    def delete_by_hand(self, client, key):
        # ruleid: darkroom-immich-trash-engine-only-transfer-trash,darkroom-immich-no-other-asset-writes
        client.call("DELETE", "/api/assets", key=key)

    def flag_by_hand(self, client, key):
        # ruleid: darkroom-immich-trash-engine-only-transfer-trash,darkroom-immich-no-other-asset-writes
        client.call("GET", "/api/assets", key=key, trashing=True)
