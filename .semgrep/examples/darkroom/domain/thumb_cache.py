import os
import shutil

from darkroom.storage import thumb_cache
from darkroom.storage.thumb_cache import remove_cache_file


def unlink_a_cached_picture(cache, person, asset, sha1):
    found = cache.path_of(person, asset, sha1)
    # ruleid: darkroom-thumb-cache-one-remover
    found.unlink()


def remove_the_folder(data_dir):
    folder = os.path.join(data_dir, *thumb_cache.FOLDER)
    # ruleid: darkroom-thumb-cache-one-remover
    shutil.rmtree(folder)


def remove_by_the_literal_name(data_dir, name):
    target = os.path.join(data_dir, "cache", "transfer-thumbs", name)
    # ruleid: darkroom-thumb-cache-one-remover
    os.remove(target)


def delete_through_the_remover(folder, name):
    # ruleid: darkroom-thumb-cache-one-caller
    thumb_cache.remove_cache_file(folder, name)


def delete_through_the_imported_remover(folder, name):
    # ruleid: darkroom-thumb-cache-one-caller
    remove_cache_file(folder, name)


def read_a_cached_picture(cache, person, asset, sha1):
    # ok: darkroom-thumb-cache-one-remover
    return cache.path_of(person, asset, sha1).stat().st_size


def store_a_picture(cache, person, asset, sha1, data):
    # ok: darkroom-thumb-cache-one-caller
    return cache.write(person, asset, sha1, data)


def remove_an_unrelated_file(path):
    # ok: darkroom-thumb-cache-one-remover
    os.remove(path)
