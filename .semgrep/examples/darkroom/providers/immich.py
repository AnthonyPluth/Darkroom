# ok: darkroom-immich-no-delete-verb
TRASH_ROUTE = ("DELETE", "/api/assets")


class Client:
    def open(self, method: str, path: str, key: str, body: object | None = None, *, importing: bool = False,
             enriching: bool = False, upload: MultipartUpload | None = None) -> contextlib.AbstractContextManager[Any]:
        # ok: darkroom-immich-import-routes-behind-check-access,darkroom-immich-update-behind-check-access
        require_allowed_request(method, path, importing=importing, enriching=enriching)

    def call(self, method: str, path: str, keyed: bool = True, key: str | None = None, body: object | None = None, *,
             importing: bool = False, enriching: bool = False) -> object:
        # ok: darkroom-immich-import-routes-behind-check-access,darkroom-immich-update-behind-check-access
        with self.open(method, path, key, body, importing=importing, enriching=enriching) as response:
            return response

    def update_asset(self, key: str, asset_id: str, body: dict[str, EnrichValue]) -> None:
        # ok: darkroom-immich-update-behind-check-access
        self.call("PUT", asset_id, key=key, body=body, enriching=True)

    def trash_asset(self, key: str, asset_id: str) -> None:
        # ok: darkroom-immich-trash-behind-check-access
        self.call(TRASH_ROUTE[0], TRASH_ROUTE[1], key=key, body={"ids": [asset_id], "force": False}, trashing=True)

    def trash_by_hand(self, key, asset_id):
        # ruleid: darkroom-immich-trash-behind-check-access
        return self.call("POST", "/api/assets", key=key, trashing=True)

    def update_by_a_manager(self, key, asset_id, body):
        self.check_access()
        # ruleid: darkroom-immich-update-behind-check-access
        self.client.update_asset(key, asset_id, body)

    def forward_the_update_flag(self, key, enriching):
        # ruleid: darkroom-immich-update-behind-check-access
        return self.call("PUT", "/api/assets/x", key=key, enriching=enriching)

    def delete_verb(self, path, key):
        # ruleid: darkroom-immich-no-delete-verb
        return self.call("DELETE", path, key=key)

    def patch_verb(self, path, key):
        # ruleid: darkroom-immich-no-delete-verb
        return self.call("PATCH", path, key=key)

    def read_verb(self, path, key):
        # ok: darkroom-immich-no-delete-verb
        return self.call("GET", path, key=key)

    def forward_a_flag(self, key, importing):
        # ruleid: darkroom-immich-import-routes-behind-check-access
        return self.call("POST", "/api/assets", key=key, importing=importing)

    def upload(self, key: str, body: MultipartUpload) -> UploadResult:
        # ok: darkroom-immich-import-routes-behind-check-access
        with self.open("POST", "/api/assets", key, importing=True, upload=body) as response:
            return response

    def bulk_check(self, key: str, sha1: str) -> BulkMatch | None:
        # ok: darkroom-immich-import-routes-behind-check-access
        return self.call("POST", "/api/assets/bulk-upload-check", key=key, importing=True, body={})

    def upload_for_anyone(self, key, body):
        # ruleid: darkroom-immich-import-routes-behind-check-access
        return self.upload(key, body)

    def import_by_hand(self, key):
        # ruleid: darkroom-immich-import-routes-behind-check-access
        return self.call("POST", "/api/assets", key=key, importing=True)


class ManagedReader:
    def upload(self, body, sending):
        self.check_access()
        sending()
        # ok: darkroom-immich-import-routes-behind-check-access
        return self.client.upload(self.key, body)

    def upload_without_checking(self, body):
        # ruleid: darkroom-immich-import-routes-behind-check-access
        return self.client.upload(self.key, body)

    def check_after_sending(self, sha1):
        # ruleid: darkroom-immich-import-routes-behind-check-access
        found = self.client.bulk_check(self.key, sha1)
        self.check_access()
        return found


def upload_without_check_access(client, key, body):
    # ruleid: darkroom-immich-import-routes-behind-check-access
    return client.upload(key, body)


class TrashingReader:
    def transfer_trash(self, asset_id: str) -> None:
        self.check_access()
        if not self.can_trash():
            raise NotPermitted("no")
        # ok: darkroom-immich-trash-behind-check-access
        self.client.trash_asset(self.key, asset_id)

    def trash_without_the_administrator_check(self, asset_id):
        self.check_access()
        # ruleid: darkroom-immich-trash-behind-check-access
        self.client.trash_asset(self.key, asset_id)

    def trash_by_another_method(self, asset_id):
        self.check_access()
        if not self.can_trash():
            raise NotPermitted("no")
        # ruleid: darkroom-immich-trash-behind-check-access
        self.client.trash_asset(self.key, asset_id)


class EnrichReader:
    def fill_after_check(self, key, asset_id, body):
        self.check_access()
        # ok: darkroom-immich-update-behind-check-access
        self.client.update_asset(key, asset_id, body)

    def fill_without_check(self, key, asset_id, body):
        # ruleid: darkroom-immich-update-behind-check-access
        self.client.update_asset(key, asset_id, body)
