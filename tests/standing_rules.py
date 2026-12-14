from unittest import mock

from darkroom.domain import backfill


def asking():
    return mock.patch.multiple(backfill.Backfill, named_safely=mock.Mock(return_value=None), account_chosen=mock.Mock(return_value=False),
                               without_description=mock.Mock(return_value=False))
