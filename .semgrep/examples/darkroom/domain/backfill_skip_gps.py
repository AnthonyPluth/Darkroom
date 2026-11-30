from sqlalchemy import update

from darkroom.storage.models import Person


def read_the_option(person):
    # ruleid: darkroom-retired-backfill-skip-gps-unused
    return person.managed_backfill_skip_gps is True


def write_the_option(person):
    # ruleid: darkroom-retired-backfill-skip-gps-unused
    person.managed_backfill_skip_gps = True


def write_it_in_a_statement(opened, person_id):
    # ruleid: darkroom-retired-backfill-skip-gps-unused
    opened.execute(update(Person).where(Person.id == person_id).values(managed_backfill_skip_gps=True))


def build_a_person_with_it():
    # ruleid: darkroom-retired-backfill-skip-gps-unused
    return Person(slug="jo", managed_backfill_skip_gps=True)


def write_something_else(opened, person_id):
    # ok: darkroom-retired-backfill-skip-gps-unused
    opened.execute(update(Person).where(Person.id == person_id).values(managed_backfill="on"))
