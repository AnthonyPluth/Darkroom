import os
import shutil


def remove_cache_file(folder, name):
    # ok: darkroom-thumb-cache-unlink-in-one-function
    os.unlink(name, dir_fd=folder)


def forget_by_path(path):
    # ruleid: darkroom-thumb-cache-unlink-in-one-function
    path.unlink()


def forget_by_name(folder, name):
    # ruleid: darkroom-thumb-cache-unlink-in-one-function
    os.unlink(name, dir_fd=folder)


def forget_the_folder(path):
    # ruleid: darkroom-thumb-cache-unlink-in-one-function
    shutil.rmtree(path)


def store(folder, temp, name):
    # ok: darkroom-thumb-cache-unlink-in-one-function
    os.rename(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
